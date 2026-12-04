"""Login do Painel de Licenças e Acessos: um usuário e senha, sessão por cookie.

Como protege: o nginx (frontend/nginx.conf) chama GET /auth/check antes de toda
chamada a /api/ (auth_request). Sem sessão válida → 401 e a tela mostra o login.
Chamadas internas (daily_sync.sh, por dentro do contêiner) não passam pelo nginx
e não são afetadas.

- Senha: PBKDF2-SHA256 (600 mil iterações) guardada em app_settings, nunca em texto.
  Definir/trocar pelo terminal:  docker exec -it accessguard-api python auth.py definir-senha
  ou pela tela (Trocar senha).
- Sessão: token aleatório no cookie (HttpOnly, SameSite=Strict); no banco fica só o
  hash. Expira com 8h sem uso ou 12h desde o login.
- Bloqueio: 5 senhas erradas em 15 min → login travado por 15 min (no banco: vale
  para os 2 workers do uvicorn).
"""
import hashlib
import hmac
import os
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

COOKIE = "painel_sessao"
OCIOSA = timedelta(hours=8)
MAXIMA = timedelta(hours=12)
MAX_FALHAS, JANELA = 5, timedelta(minutes=15)
ITER = 600_000
SENHA_MIN = 10

router = APIRouter()
_get_db = None   # injetado por main.py (init(get_db))


def init(get_db):
    global _get_db
    _get_db = get_db
    conn = get_db()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS painel_sessoes (
            token_hash TEXT PRIMARY KEY, usuario TEXT, criada TEXT, ultimo_uso TEXT, ip TEXT)""")
        conn.execute("CREATE TABLE IF NOT EXISTS painel_login_falhas (quando TEXT, ip TEXT)")
        conn.execute("""CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT,
            updated_by TEXT, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
        conn.commit()
    finally:
        conn.close()


def usuario_configurado() -> str:
    return os.getenv("PAINEL_USUARIO", "admin").strip().lower()


def _agora():
    return datetime.utcnow()


def _iso(d):
    return d.strftime("%Y-%m-%d %H:%M:%S")


def gerar_hash(senha: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), bytes.fromhex(salt), ITER).hex()
    return f"pbkdf2_sha256${ITER}${salt}${h}"


def confere_hash(senha: str, guardado: str) -> bool:
    try:
        alg, it, salt, h = guardado.split("$")
        if alg != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", senha.encode("utf-8"), bytes.fromhex(salt), int(it)).hex()
        return hmac.compare_digest(calc, h)
    except (ValueError, AttributeError):
        return False


def _hash_guardado(conn):
    r = conn.execute("SELECT value FROM app_settings WHERE key='painel_senha_hash'").fetchone()
    return r[0] if r else None


def salvar_senha(conn, senha: str, quem: str):
    conn.execute("""INSERT INTO app_settings (key, value, updated_by) VALUES ('painel_senha_hash', ?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
                 (gerar_hash(senha), quem))
    conn.execute("DELETE FROM painel_sessoes")   # trocou a senha: derruba todas as sessões
    conn.commit()


def _tk(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "")


def sessao_valida(conn, token: str):
    """Usuário da sessão ou None. Renova o 'último uso' (expiração por ociosidade)."""
    if not token:
        return None
    r = conn.execute("SELECT usuario, criada, ultimo_uso FROM painel_sessoes WHERE token_hash=?", (_tk(token),)).fetchone()
    if not r:
        return None
    agora = _agora()
    criada, uso = datetime.fromisoformat(r[1]), datetime.fromisoformat(r[2])
    if agora - uso > OCIOSA or agora - criada > MAXIMA or r[0] != usuario_configurado():
        conn.execute("DELETE FROM painel_sessoes WHERE token_hash=?", (_tk(token),))
        conn.commit()
        return None
    if agora - uso > timedelta(minutes=1):   # não grava a cada requisição
        conn.execute("UPDATE painel_sessoes SET ultimo_uso=? WHERE token_hash=?", (_iso(agora), _tk(token)))
        conn.commit()
    return r[0]


class LoginReq(BaseModel):
    usuario: str
    senha: str


class SenhaReq(BaseModel):
    atual: str
    nova: str


@router.post("/auth/login")
def login(req: LoginReq, request: Request, response: Response):
    conn = _get_db()
    try:
        agora = _agora()
        conn.execute("DELETE FROM painel_login_falhas WHERE quando < ?", (_iso(agora - JANELA),))
        falhas = conn.execute("SELECT COUNT(*) FROM painel_login_falhas").fetchone()[0]
        if falhas >= MAX_FALHAS:
            raise HTTPException(status_code=429, detail="Muitas tentativas erradas. Aguarde 15 minutos e tente de novo.")
        guardado = _hash_guardado(conn)
        if not guardado:
            raise HTTPException(status_code=503, detail="Senha ainda não definida no servidor (python auth.py definir-senha).")
        ok_user = hmac.compare_digest(req.usuario.strip().lower(), usuario_configurado())
        ok_senha = confere_hash(req.senha, guardado)   # sempre calcula: mesmo tempo com usuário errado
        if not (ok_user and ok_senha):
            conn.execute("INSERT INTO painel_login_falhas (quando, ip) VALUES (?, ?)", (_iso(agora), _ip(request)))
            conn.commit()
            raise HTTPException(status_code=401, detail="Usuário ou senha incorretos.")
        conn.execute("DELETE FROM painel_login_falhas")
        conn.execute("DELETE FROM painel_sessoes WHERE ultimo_uso < ?", (_iso(agora - OCIOSA),))
        token = secrets.token_urlsafe(32)
        conn.execute("INSERT INTO painel_sessoes (token_hash, usuario, criada, ultimo_uso, ip) VALUES (?,?,?,?,?)",
                     (_tk(token), usuario_configurado(), _iso(agora), _iso(agora), _ip(request)))
        conn.commit()
    finally:
        conn.close()
    # Secure fica desligado enquanto o painel roda em http:// (sem domínio). Ligar com HTTPS.
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", path="/",
                        max_age=int(MAXIMA.total_seconds()), secure=os.getenv("PAINEL_COOKIE_SECURE", "false") == "true")
    return {"usuario": usuario_configurado()}


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        conn = _get_db()
        try:
            conn.execute("DELETE FROM painel_sessoes WHERE token_hash=?", (_tk(token),))
            conn.commit()
        finally:
            conn.close()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/check")
def check(request: Request, response: Response):
    """Usado pelo nginx (auth_request) em toda chamada a /api/. 200 + X-Auth-User ou 401."""
    conn = _get_db()
    try:
        u = sessao_valida(conn, request.cookies.get(COOKIE))
    finally:
        conn.close()
    if not u:
        raise HTTPException(status_code=401, detail="Não autenticado")
    response.headers["X-Auth-User"] = u
    return {"usuario": u}


@router.get("/auth/me")
def me(request: Request):
    return check(request, Response())


@router.post("/auth/senha")
def trocar_senha(req: SenhaReq, request: Request, response: Response):
    conn = _get_db()
    try:
        u = sessao_valida(conn, request.cookies.get(COOKIE))
        if not u:
            raise HTTPException(status_code=401, detail="Não autenticado")
        if not confere_hash(req.atual, _hash_guardado(conn) or ""):
            raise HTTPException(status_code=400, detail="Senha atual incorreta.")
        if len(req.nova) < SENHA_MIN:
            raise HTTPException(status_code=400, detail=f"A nova senha precisa ter pelo menos {SENHA_MIN} caracteres.")
        salvar_senha(conn, req.nova, u)
    finally:
        conn.close()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True, "message": "Senha trocada. Entre de novo com a senha nova."}


if __name__ == "__main__":
    # docker exec -it accessguard-api python auth.py definir-senha   (pede a senha, não ecoa)
    # docker exec accessguard-api python auth.py gerar-senha        (gera uma aleatória e mostra 1 vez)
    import getpass
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    db = os.getenv("PAINEL_DB", "/data/accessguard.db")

    def _conn():
        c = sqlite3.connect(db)
        return c
    init(_conn)
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "definir-senha":
        s1 = getpass.getpass("Nova senha: ")
        if len(s1) < SENHA_MIN or s1 != getpass.getpass("Repita: "):
            sys.exit(f"Senhas diferentes ou com menos de {SENHA_MIN} caracteres.")
        senha = s1
    elif cmd == "gerar-senha":
        senha = secrets.token_urlsafe(12)
    else:
        sys.exit("uso: python auth.py definir-senha | gerar-senha")
    c = _conn()
    salvar_senha(c, senha, "terminal")
    c.close()
    print(f"Senha definida para o usuário '{usuario_configurado()}'." + (f" Senha: {senha}" if cmd == "gerar-senha" else ""))
