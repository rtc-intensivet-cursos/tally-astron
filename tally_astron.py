"""Ponte Tally -> Astron Members (club Intensivet 9656).

Para cada inscrição nova nos formulários do Tally listados em config.json:
  1. cria o aluno na Astron pelo e-mail (se já existir, a Astron devolve o
     cadastro existente, sem duplicar);
  2. libera o plano configurado (ex.: MOVE 2026 - Sala de Comando).

As inscrições já tratadas ficam em processados.json (só o id da inscrição,
sem dados pessoais). Se algo falhar, a inscrição fica para a próxima rodada.

Chaves (variáveis de ambiente, nunca no código):
  TALLY_API_KEY, ASTRON_AM_KEY, ASTRON_AM_SECRET

Uso:
  python tally_astron.py              # roda de verdade
  python tally_astron.py --simular    # só mostra o que faria
  python tally_astron.py --so-email x@y.com   # trata só essa inscrição (teste)
  python tally_astron.py --config teste.json  # usa outra lista de formulários
"""
import base64
import json
import os
import re
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PASTA = os.path.dirname(os.path.abspath(__file__))
ARQ_CONFIG = os.path.join(PASTA, "config.json")
# PONTE_FEITOS: usado pela reserva do PC (na_hora.py) quando o GitHub Actions trava
ARQ_FEITOS = os.environ.get("PONTE_FEITOS") or os.path.join(PASTA, "processados.json")
TALLY = "https://api.tally.so"
ASTRON = "https://api.astronmembers.com.br/v1.0/"


def env(nome):
    v = os.environ.get(nome, "").strip()
    if not v:
        # uso local: lê do arquivo .env ao lado do script
        # (a chave da Astron já existe no PC, em C:\astron-mcp\astron.env)
        for caminho in (os.path.join(PASTA, ".env"), r"C:\astron-mcp\astron.env"):
            if v or not os.path.exists(caminho):
                continue
            for linha in open(caminho, encoding="utf-8-sig"):
                if linha.strip().startswith(nome + "="):
                    v = linha.split("=", 1)[1].strip().strip('"').strip("'")
    if not v or "COLE_AQUI" in v:
        sys.exit(f"Falta a chave {nome}.")
    return v


def pedir(req, tentativas=5):
    for t in range(tentativas):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and t < tentativas - 1:
                time.sleep(20 * (t + 1))
                continue
            corpo = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"HTTP {e.code}: {corpo}")


# ---------- Tally ----------
def inscricoes(form_id, chave):
    pagina, todas = 1, []
    while True:
        url = f"{TALLY}/forms/{form_id}/submissions?filter=completed&limit=500&page={pagina}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {chave}", "User-Agent": "tally-astron/1.0"})
        r = pedir(req)
        titulos = {q["id"]: (q.get("title") or "").strip().lower() for q in r.get("questions", [])}
        for s in r.get("submissions", []):
            dados = {}
            for resp in s.get("responses", []):
                t = titulos.get(resp.get("questionId"), "")
                dados[t] = resp.get("answer")
            todas.append({"id": s["id"], "quando": s.get("submittedAt"), "dados": dados})
        if not r.get("hasMore"):
            return todas
        pagina += 1


def campo(dados, *nomes):
    for n in nomes:
        v = dados.get(n)
        if isinstance(v, list):
            v = v[0] if v else ""
        if v:
            return str(v).strip()
    return ""


# ---------- Astron ----------
def astron(metodo, params, cab):
    corpo = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(ASTRON + metodo, data=corpo, method="POST", headers={
        "Authorization": cab, "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "tally-astron/1.0"})
    r = pedir(req)
    if not r.get("success", False):
        raise RuntimeError(f"{metodo}: {r.get('error_message') or r}")
    return r.get("return")


def ja_tem_plano(club, email, plano, cab):
    """A Astron responde "Failed to Add User Plan" (423) quando a pessoa JÁ tem o plano.
    Confere na própria Astron se o plano está ativo na conta (12/11/2026)."""
    req = urllib.request.Request(
        ASTRON + "listClubUserPlans?" + urllib.parse.urlencode({"club_id": club, "user_id": email}),
        method="GET", headers={"Authorization": cab, "User-Agent": "tally-astron/1.0"})
    try:
        r = pedir(req)
    except Exception:
        return False
    planos = r.get("return") if isinstance(r, dict) else r
    return any(str(x.get("id")) == str(plano) for x in (planos or []) if isinstance(x, dict))


def sem_dados(texto):
    """Tira e-mails e números longos (CPF/telefone) de qualquer mensagem:
    o histórico do GitHub é público."""
    texto = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<e-mail>", str(texto))
    return re.sub(r"\d{8,}", "<número>", texto)


def conta_existe(club, email, cab):
    """Só leitura: o e-mail já tem cadastro neste club? (16/12/2026, boas-vindas nossa do LATAM)"""
    req = urllib.request.Request(
        ASTRON + "getClubUser?" + urllib.parse.urlencode({"club_id": club, "user_id": email}),
        method="GET", headers={"Authorization": cab, "User-Agent": "tally-astron/1.0"})
    try:
        r = pedir(req)
    except RuntimeError:
        return False
    return bool(isinstance(r, dict) and r.get("success") and r.get("return"))


def senha_nossa(email):
    """Senha do cadastro novo quando o e-mail de boas-vindas é NOSSO (formulário com "boas_vindas_nossa").
    Derivada do e-mail com a chave secreta LATAM_SENHA_CHAVE (segredo do GitHub e C:\\tally-astron\\.env):
    o programa do PC que manda o e-mail em espanhol calcula a mesma senha, sem ela passar pelo repositório público."""
    import hashlib, hmac
    d = hmac.new(env("LATAM_SENHA_CHAVE").encode(), email.encode(), hashlib.sha256).digest()
    letras = string.ascii_letters + string.digits
    return "".join(letras[b % len(letras)] for b in d[:10])


def senha_aleatoria():
    letras = string.ascii_letters + string.digits
    return "".join(secrets.choice(letras) for _ in range(10))


def main():
    simular = "--simular" in sys.argv
    so_email = None
    if "--so-email" in sys.argv:
        so_email = sys.argv[sys.argv.index("--so-email") + 1].strip().lower()

    arq_config = ARQ_CONFIG
    if "--config" in sys.argv:
        arq_config = os.path.join(PASTA, sys.argv[sys.argv.index("--config") + 1])
    config = json.load(open(arq_config, encoding="utf-8"))
    feitos = json.load(open(ARQ_FEITOS, encoding="utf-8")) if os.path.exists(ARQ_FEITOS) else {}
    chave_tally = env("TALLY_API_KEY")
    cab = "Basic " + base64.b64encode(
        f"{env('ASTRON_AM_KEY')}:{env('ASTRON_AM_SECRET')}".encode()).decode()
    club_padrao, plano_padrao = config["club_id"], config.get("plan_id")
    hoje = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    novos = erros = 0
    for form in config["formularios"]:
        # cada formulário pode ter o seu plano e a sua data final ("ate", AAAA-MM-DD)
        plano = form.get("plan_id", plano_padrao)
        # cada formulário pode ter o seu club (ex.: Intensivet LATAM 9657, 25/11/2026)
        club = form.get("club_id", club_padrao)
        if not plano:
            print(f"[aguardando] {form['nome']}: ainda sem plano na Astron, pulei")
            continue
        if form.get("ate") and hoje > form["ate"]:
            continue
        for s in inscricoes(form["id"], chave_tally):
            if s["id"] in feitos:
                continue
            d = s["dados"]
            email = campo(d, "e-mail", "email", "correo electrónico", "correo").lower()
            nome = campo(d, "nome completo", "nome", "nombre completo", "nombre")[:40]
            # a Astron conta BYTES (letra acentuada = 2): corta até caber em 40 (16/11/2026)
            while len(nome.encode("utf-8")) > 40:
                nome = nome[:-1]
            nome = nome.strip()
            fone = re.sub(r"\D", "", campo(d, "whatsapp", "telefone"))
            if so_email and email != so_email:
                continue
            if not email or "@" not in email or len(nome) < 3:
                print(f"[pulei] {form['nome']}: inscrição {s['id']} sem e-mail/nome válido")
                continue
            if simular:
                print(f"[simulação] {form['nome']}: inscrição {s['id']} -> plano {plano}")
                continue
            try:
                # formulário com e-mail de boas-vindas NOSSO (ex.: Clase abierta LATAM, em espanhol, decisão do
                # Tiago 16/12/2026): a Astron não manda o dela (sai em português) e a senha é a calculável
                nossa = bool(form.get("boas_vindas_nossa"))
                ja_tinha = conta_existe(club, email, cab) if nossa else None
                p = {"club_id": club, "name": nome, "email": email,
                     "password": senha_nossa(email) if nossa else senha_aleatoria(),
                     "send_welcome": 0 if nossa else 1}
                if 10 <= len(fone) <= 19:
                    p["phone"] = fone
                astron("createClubUser", p, cab)
                try:
                    astron("addClubUserPlan", {"club_id": club, "user_id": email,
                                               "plan_id": plano, "update_if_exists": 0}, cab)
                except RuntimeError as e:
                    # quem já tem o plano não é erro (ex.: inscreveu-se de novo por outro patrocinador)
                    msg = str(e).lower()
                    if "exist" not in msg and "já" not in msg and not ja_tem_plano(club, email, plano, cab):
                        raise
                    print(f"[já tinha] {form['nome']}: inscrição {s['id']} já tinha o plano")
                feitos[s["id"]] = {"form": form["nome"], "status": "ok",
                                   "em": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")}
                if nossa:
                    # o programa do PC manda o e-mail em espanhol; sem dados pessoais aqui (repositório público)
                    feitos[s["id"]]["boas_vindas"] = "existente" if ja_tinha else "nova"
                if form.get("campo_ofertas"):
                    # aceitou receber ofertas? (caixa opcional, parecer da Joana 13/11/2026);
                    # guarda só sim/não pelo id da inscrição, sem e-mail (repositório público)
                    feitos[s["id"]]["ofertas"] = bool(d.get(form["campo_ofertas"]))
                novos += 1
                print(f"[ok] {form['nome']}: inscrição {s['id']} liberada")
            except Exception as e:
                erros += 1
                print(f"[erro] {form['nome']}: inscrição {s['id']}: {sem_dados(e)}")
            time.sleep(1)

    if not simular:
        json.dump(feitos, open(ARQ_FEITOS, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    print(f"Fim: {novos} liberados agora, {erros} com erro, {len(feitos)} no total.")
    if erros:
        sys.exit(1)


if __name__ == "__main__":
    main()
