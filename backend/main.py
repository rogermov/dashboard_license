from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
import sqlite3, pandas as pd, requests, io, re, os, unicodedata, json, secrets
from typing import Optional
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

def to_brt(utc_str):
    if not utc_str: return utc_str
    try:
        dt = datetime.strptime(utc_str[:19], "%Y-%m-%d %H:%M:%S") - timedelta(hours=3)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return utc_str

from docusign_integration import get_config, get_jwt_token, get_users_for_account, get_envelopes_count, generate_admin_consent_url, get_included_seats, sync_real_licenses
from graph_integration import get_config as get_graph_config, get_graph_token, get_users as get_graph_users, get_subscribed_skus, sku_friendly_name, get_tenants as get_m365_tenants, get_tenant as get_m365_tenant, PRIMARY_TENANT as M365_PRIMARY, get_org_name
from pydantic import BaseModel
import offboarding

load_dotenv()

app = FastAPI(title="Painel de Licenças e Acessos API")

# CORS: o frontend é servido pelo mesmo host/origin via nginx (chama /api), então
# não precisa de CORS no uso normal. Mantemos configurável por env para casos
# cross-origin legítimos (ex.: front em outro domínio), mas SEM "*" por padrão —
# o backend não tem auth própria e tem endpoints DELETE destrutivos.
_cors_origins = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(CORSMiddleware, allow_origins=_cors_origins, allow_methods=["*"], allow_headers=["*"])

DB_PATH   = "/data/accessguard.db"

import fcntl, functools, time as _time
SYNC_LOCK_PATH = os.path.join(os.path.dirname(DB_PATH), ".sync.lock")
SYNC_WAIT_S = 240   # abaixo do proxy_read_timeout (300 s) do nginx

def serialized_sync(fn):
    """Syncs/importações gravam milhares de linhas; o SQLite aceita uma escrita por vez.
    Em vez de 'database is locked', cada um espera a vez (até SYNC_WAIT_S) — funciona
    entre os workers do uvicorn porque o lock é no arquivo."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        os.makedirs(os.path.dirname(SYNC_LOCK_PATH), exist_ok=True)
        with open(SYNC_LOCK_PATH, "w") as fh:
            deadline = _time.monotonic() + SYNC_WAIT_S
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if _time.monotonic() > deadline:
                        raise HTTPException(status_code=409, detail="Outra sincronização ainda está rodando. Tente de novo em 1 minuto.")
                    _time.sleep(1)
            try:
                return fn(*args, **kwargs)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    return wrapper
PLATFORMS = ["365", "docusign", "lucid", "bitbucket", "jira", "google"]

EMAIL_COLUMN_HINTS = {
    "365": ["nome do usuario principal","nome do usuário principal","userprincipalname","user principal name","email","e-mail","mail","login"],
    "default": ["email","e-mail","mail","userprincipalname","login","username","usuario","usuário"]
}
NAME_COLUMN_HINTS = ["nome de exibicao","nome de exibição","display name","nome completo","full name","nome do usuario","nome do usuário","name","nome","sobrenome"]

@app.on_event("startup")
def otimizar_banco():
    conn = get_db()
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_plat_email ON platform_users(email COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_term_email ON terminated_users(email COLLATE NOCASE)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_az_email ON azure_users(email COLLATE NOCASE)")
        conn.commit()
    except Exception as e:
        print("Erro ao criar índices de otimização:", e)
    finally:
        conn.close()

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # busy_timeout evita "database is locked" imediato quando duas escritas coincidem
    # (ex.: dois syncs, ou sync + import): a conexão espera até 5s pelo lock em vez
    # de falhar na hora. Essencial com múltiplos workers/threads sobre o mesmo SQLite.
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA cache_size=-32000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn

def init_db():
    os.makedirs("/data", exist_ok=True)
    conn = get_db()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS terminated_users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL,
        name TEXT, termination_date TEXT, department TEXT,
        imported_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS platform_users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL, platform TEXT NOT NULL,
        display_name TEXT, extra_data TEXT, imported_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(email, platform))""")
    c.execute("""CREATE TABLE IF NOT EXISTS azure_users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL,
        name TEXT, department TEXT, imported_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS import_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, platform TEXT,
        records_imported INTEGER, imported_at TEXT DEFAULT CURRENT_TIMESTAMP, notes TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS docusign_users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL, name TEXT,
        status TEXT, account_id TEXT NOT NULL, account_name TEXT,
        user_id_ds TEXT, raw_json TEXT, imported_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS docusign_sync_log (
        account_id TEXT PRIMARY KEY, account_name TEXT,
        total INTEGER DEFAULT 0, active INTEGER DEFAULT 0, pending INTEGER DEFAULT 0,
        synced_at TEXT, error TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS ms365_users (
        email TEXT PRIMARY KEY, name TEXT, upn TEXT, account_enabled INTEGER,
        licenses TEXT, imported_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS ms365_licenses (
        sku_id TEXT PRIMARY KEY, sku_part_number TEXT, friendly_name TEXT,
        total INTEGER DEFAULT 0, consumed INTEGER DEFAULT 0, synced_at TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS ms365_sync_log (
        id INTEGER PRIMARY KEY CHECK (id=1), synced_at TEXT, error TEXT)""")
    # Multi-tenant M365. ms365_users continua sendo SÓ o tenant principal (offboarding);
    # os outros tenants ficam em ms365_tenant_users. Licenças e log de sync por tenant.
    c.execute("""CREATE TABLE IF NOT EXISTS ms365_tenant_users (
        tenant TEXT NOT NULL, email TEXT NOT NULL, name TEXT, upn TEXT, account_enabled INTEGER,
        licenses TEXT, job_title TEXT, imported_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(tenant, email))""")
    c.execute("""CREATE TABLE IF NOT EXISTS ms365_skus (
        tenant TEXT NOT NULL, sku_id TEXT NOT NULL, sku_part_number TEXT, friendly_name TEXT,
        total INTEGER DEFAULT 0, consumed INTEGER DEFAULT 0, suspended INTEGER DEFAULT 0,
        warning INTEGER DEFAULT 0, capability TEXT, synced_at TEXT, PRIMARY KEY(tenant, sku_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS ms365_tenant_sync (
        tenant TEXT PRIMARY KEY, synced_at TEXT, error TEXT, users INTEGER, paid INTEGER)""")
    # Migração (idempotente): dados antigos de tabela única = tenant principal
    c.execute("""INSERT OR IGNORE INTO ms365_skus (tenant, sku_id, sku_part_number, friendly_name, total, consumed, synced_at)
        SELECT 'comporte', sku_id, sku_part_number, friendly_name, total, consumed, synced_at FROM ms365_licenses""")
    c.execute("""INSERT OR IGNORE INTO ms365_tenant_sync (tenant, synced_at, error)
        SELECT 'comporte', synced_at, error FROM ms365_sync_log WHERE id=1""")
    c.execute("""CREATE TABLE IF NOT EXISTS docusign_license_import (
        account_id TEXT NOT NULL, email TEXT NOT NULL, license_type TEXT, status TEXT,
        imported_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(account_id, email))""")
    # Foto do estado dos usuários por plataforma, para detectar movimentações
    # (novos / alteração de atribuição / removidos) entre uma checagem e a próxima.
    c.execute("""CREATE TABLE IF NOT EXISTS user_snapshot (
        platform TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT, label TEXT,
        PRIMARY KEY(platform, key))""")

    # ─── Offboarding (motor de identidade, ver offboarding.py) ───
    c.execute("""CREATE TABLE IF NOT EXISTS hr_terminations (
        matricula TEXT PRIMARY KEY, name TEXT, company TEXT, cargo TEXT, termination_date TEXT,
        email_rh TEXT, motivo TEXT, rehire_status TEXT, rehire_detail TEXT,
        match_status TEXT, match_detail TEXT, source TEXT,
        imported_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS offboarding_matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, matricula TEXT, person_name TEXT, company TEXT,
        termination_date TEXT, platform TEXT, account_email TEXT, account_name TEXT,
        account_status TEXT, confidence TEXT, method TEXT, detail TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS app_settings (
        key TEXT PRIMARY KEY, value TEXT, updated_by TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS offboarding_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, matricula TEXT, person_name TEXT, platform TEXT,
        account_email TEXT, action TEXT, status TEXT, detail TEXT, extra TEXT, actor TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS offboarding_decisions (
        matricula TEXT NOT NULL, platform TEXT NOT NULL, account_email TEXT NOT NULL,
        decision TEXT NOT NULL, decided_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(matricula, platform, account_email))""")

    for sql in [
        "CREATE INDEX IF NOT EXISTS idx_terminated_email ON terminated_users(email)",
        "CREATE INDEX IF NOT EXISTS idx_platform_email ON platform_users(email)",
        "CREATE INDEX IF NOT EXISTS idx_platform_platform ON platform_users(platform)",
        "CREATE INDEX IF NOT EXISTS idx_platform_email_platform ON platform_users(email, platform)",
        "CREATE INDEX IF NOT EXISTS idx_azure_email ON azure_users(email)",
        "CREATE INDEX IF NOT EXISTS idx_ds_email ON docusign_users(email)",
        "CREATE INDEX IF NOT EXISTS idx_ds_account ON docusign_users(account_id)",
    ]:
        c.execute(sql)

    for col_sql in ["ALTER TABLE platform_users ADD COLUMN display_name TEXT",
                    "ALTER TABLE ms365_users ADD COLUMN employee_id TEXT",   # matrícula SAP
                    "ALTER TABLE ms365_users ADD COLUMN aliases TEXT",
                    "ALTER TABLE ms365_users ADD COLUMN on_prem INTEGER DEFAULT 0",   # sincronizada do AD local
                    "ALTER TABLE offboarding_decisions ADD COLUMN decided_by TEXT",
                    "ALTER TABLE ms365_users ADD COLUMN job_title TEXT",          # cargo (Entra)
                    "ALTER TABLE offboarding_matches ADD COLUMN account_title TEXT",
                    "ALTER TABLE offboarding_matches ADD COLUMN cargo_check TEXT",
                    "CREATE INDEX IF NOT EXISTS idx_ms365_employee ON ms365_users(employee_id)",
                    "ALTER TABLE ms365_tenant_sync ADD COLUMN org_name TEXT"]:   # nome oficial do tenant (Graph)
        try: c.execute(col_sql)
        except: pass
    conn.commit()
    conn.close()

init_db()

# Login do painel (sessão por cookie; o nginx confere em /auth/check). Ver auth.py.
import auth  # noqa: E402
auth.init(get_db)
app.include_router(auth.router)

# Palavras que identificam uma licen\u00e7a 365 como GRATUITA ou TESTE (n\u00e3o conta como licen\u00e7a paga)
FREE_LICENSE_KEYWORDS = ['viral', 'exploratory', 'free', 'standard', 'dev', 'stream', 'spza', 'trial', 'adhoc', 'unlicensed']

def has_paid_license(license_names: list) -> bool:
    for l in license_names:
        l_clean = str(l).strip().lower()
        if l_clean and not any(k in l_clean for k in FREE_LICENSE_KEYWORDS):
            return True
    return False

def normalize_email(email: str) -> str:
    return str(email).strip().lower().replace("\ufeff","") if email else ""

def normalize_str(s: str) -> str:
    s = str(s).strip().lower().replace("\ufeff","")
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if unicodedata.category(c) != "Mn")

def find_column(cols, hints):
    cols_norm = [normalize_str(c) for c in cols]
    
    # 1. Primeiro tenta achar a coluna com o nome EXATO
    for hint in hints:
        hn = normalize_str(hint)
        for i, cn in enumerate(cols_norm):
            if hn == cn:
                return cols[i]
                
    # 2. Se não achar exato, tenta achar por aproximação (substring)
    for hint in hints:
        hn = normalize_str(hint)
        for i, cn in enumerate(cols_norm):
            if hn in cn or cn in hn:
                return cols[i]
                
    return None

def read_csv_flexible(content: bytes) -> pd.DataFrame:
    for kwargs in [
        {"encoding":"utf-8-sig","sep":","}, {"encoding":"utf-8","sep":","},
        {"encoding":"latin1","sep":","}, {"encoding":"utf-16","sep":","},
        {"encoding":"utf-8-sig","sep":";"}, {"encoding":"utf-8","sep":";"},
        {"encoding":"latin1","sep":";"}, {"encoding":"utf-16","sep":";"},
    ]:
        try:
            df = pd.read_csv(io.BytesIO(content), **kwargs)
            if len(df.columns) > 1: return df
        except: continue
    raise HTTPException(status_code=400, detail="Não foi possível ler o CSV.")

def extract_sheet_id(url: str) -> Optional[str]:
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else None

# ─── CORE ENDPOINTS ───────────────────────────────────────────────────────────

@app.get("/health")
def health(): return {"status":"ok","timestamp":datetime.now().isoformat()}

@app.get("/stats")
def get_stats():
    conn = get_db()
    try:
        total = conn.execute("SELECT COUNT(*) FROM hr_terminations "
                             "WHERE COALESCE(match_status,'') != 'fora_da_gestao'").fetchone()[0]
        st = {r[0]: r[1] for r in conn.execute("SELECT match_status, COUNT(*) FROM hr_terminations GROUP BY match_status")}
        exposure = conn.execute("SELECT platform, COUNT(DISTINCT matricula) AS count FROM offboarding_matches "
                                "WHERE confidence='agir' GROUP BY platform").fetchall()
        platform_rows = conn.execute("SELECT platform, COUNT(*) as count FROM platform_users GROUP BY platform").fetchall()
        return {
            "total_terminated": total,
            "terminated_with_active_access": st.get("agir", 0),   # certeza total (agir)
            "to_review": st.get("revisar", 0),
            "rehired": st.get("recontratado", 0),
            "no_account": st.get("sem_conta", 0),
            "exposure_by_platform": {r["platform"]: r["count"] for r in exposure},
            "platform_users": {r["platform"]: r["count"] for r in platform_rows},
        }
    finally:
        conn.close()

@app.get("/users/risk")
def get_risk_users(search: str="", platform: str=""):
    """Desligados com acesso ativo CONFIRMADO (matrícula, e-mail do RH ou revisão aprovada)."""
    conn = get_db()
    try:
        q = "SELECT * FROM offboarding_matches WHERE confidence='agir'"
        params = []
        if search:
            q += " AND (LOWER(person_name) LIKE ? OR LOWER(account_email) LIKE ? OR matricula LIKE ?)"
            params += [f"%{search.lower()}%"] * 3
        rows = conn.execute(q + " ORDER BY termination_date DESC, person_name", params).fetchall()
        guests = {r[0] for r in conn.execute("SELECT LOWER(email) FROM ms365_users WHERE upn LIKE '%#EXT#%'")}
        ad_local = {r[0] for r in conn.execute("SELECT LOWER(email) FROM ms365_users WHERE on_prem=1")}
    finally:
        conn.close()
    people = {}
    for r in rows:
        p = people.setdefault(r["matricula"], {
            "matricula": r["matricula"], "email": r["account_email"], "name": r["person_name"],
            "department": r["company"], "termination_date": r["termination_date"],
            "active_platforms": [], "accounts": []})
        if r["platform"] == "365":
            p["email"] = r["account_email"]
        if r["platform"] not in p["active_platforms"]:
            p["active_platforms"].append(r["platform"])
        p["accounts"].append({"platform": r["platform"], "email": r["account_email"],
                              "name": r["account_name"], "method": r["method"],
                              "guest": r["platform"] == "365" and r["account_email"] in guests,
                              "ad_local": r["platform"] == "365" and r["account_email"] in ad_local})
    result = [p for p in people.values() if not platform or platform in p["active_platforms"]]
    for p in result:
        n = len(p["active_platforms"])
        p["risk_level"] = "high" if n >= 3 else "medium" if n else "low"
    return result

@app.get("/users/terminated")
def get_all_terminated(search: str=""):
    """Todos os desligados importados, com o resultado do cruzamento."""
    conn = get_db()
    try:
        q = ("SELECT matricula, name, company AS department, cargo, termination_date, email_rh AS email, "
             "match_status, match_detail, rehire_status, imported_at FROM hr_terminations")
        params = []
        if search:
            q += " WHERE LOWER(name) LIKE ? OR matricula LIKE ? OR LOWER(email_rh) LIKE ?"
            params = [f"%{search.lower()}%"] * 3
        rows = [dict(r) for r in conn.execute(q + " ORDER BY termination_date DESC, name", params).fetchall()]
        done = {}
        for a in conn.execute("SELECT matricula, platform, account_email, created_at FROM offboarding_actions a "
                              f"WHERE action='desativar' AND status IN ('ok','manual') AND NOT EXISTS ({_UNDONE_SQL}) "
                              "ORDER BY id"):
            done.setdefault(a["matricula"], []).append(f'{a["platform"]}: {a["account_email"]} ({a["created_at"][:10]})')
        for r in rows:
            r["deactivated"] = done.get(r["matricula"], [])
        return rows
    finally:
        conn.close()

@app.delete("/users/terminated/clear")
def clear_terminated_users():
    conn = get_db()
    try:
        # Apaga só a lista de desligados e os cruzamentos. As decisões manuais da revisão
        # ficam guardadas (valem de novo se a pessoa reaparecer numa planilha futura).
        for t in ("terminated_users", "hr_terminations", "offboarding_matches"):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
        return {"message": "Lista de desligados limpa com sucesso!"}
    finally:
        conn.close()

@app.get("/licenses/by-domain")
def licenses_by_domain():
    conn = get_db()
    try:
        c = conn.cursor()
        rows = c.execute("SELECT email, platform FROM platform_users").fetchall()
    finally:
        conn.close()
    from collections import defaultdict
    by_domain = defaultdict(lambda: defaultdict(int)); platforms_found = set()
    for row in rows:
        email,platform = row["email"],row["platform"]
        if "@" in email:
            domain = "@"+email.split("@")[1].lower()
            by_domain[domain][platform] += 1; platforms_found.add(platform)
    order = ["365","docusign","lucid","bitbucket","jira","google"]
    platforms = [p for p in order if p in platforms_found]+[p for p in platforms_found if p not in order]
    return {"platforms":platforms,"by_domain":{d:dict(v) for d,v in by_domain.items()}}

# ─── IMPORT ENDPOINTS ─────────────────────────────────────────────────────────

@app.post("/import/platform/csv")
async def import_platform_csv(platform: str=Form(...), file: UploadFile=File(...)):
    if platform not in PLATFORMS: raise HTTPException(status_code=400, detail=f"Plataforma inválida: {PLATFORMS}")
    content = await file.read(); df = read_csv_flexible(content)
    
    hints = EMAIL_COLUMN_HINTS.get(platform,[]) + EMAIL_COLUMN_HINTS["default"]
    email_col = find_column(list(df.columns), hints) or df.columns[0]
    name_col  = find_column(list(df.columns), NAME_COLUMN_HINTS)
    
    # ─── NOVIDADE: IDENTIFICA A COLUNA DE LICENÇAS NO 365 ───
    lic_col = None
    if platform == "365":
        lic_col = find_column(list(df.columns), ["licenca", "licença", "licenses", "licencasnomes", "assigned licenses"])
        
    conn = get_db(); c = conn.cursor()
    c.execute("DELETE FROM platform_users WHERE platform=?", (platform,))
    count = skipped = 0

    for _, row in df.iterrows():
        email = normalize_email(row.get(email_col,""))
        if not email or "@" not in email:
            skipped+=1
            continue

        # REGRA DO 365: Só entra se tiver ao menos UMA licença paga
        if platform == "365" and lic_col:
            raw_lic = str(row.get(lic_col, ""))
            if not raw_lic or raw_lic.strip().lower() == "nan":
                skipped += 1
                continue

            lics = re.split(r'[;,]', raw_lic)
            if not has_paid_license(lics):
                skipped += 1 # O usuário só tem tranqueira gratuita, é ignorado!
                continue

        display_name = str(row.get(name_col,"")) if name_col else None
        try:
            c.execute("INSERT INTO platform_users (email,platform,display_name) VALUES (?,?,?) ON CONFLICT(email,platform) DO UPDATE SET display_name=excluded.display_name,imported_at=CURRENT_TIMESTAMP", (email,platform,display_name))
            count+=1
        except Exception as e: 
            skipped+=1
            print(f"INSERT ERROR: {e} | {email}")
            
    c.execute("INSERT INTO import_logs (source,platform,records_imported,notes) VALUES (?,?,?,?)", ("csv_upload",platform,count,f"col_email={email_col},col_lic={lic_col},pulados={skipped}"))
    conn.commit(); conn.close()
    _safe_rebuild_offboarding()

    msg = f"{count} usuários importados."
    if platform == "365":
        msg = f"{count} usuários com licenças PAGAS importados com sucesso! ({skipped} gratuitos/sem licença ignorados)."
        
    return {"imported":count,"skipped":skipped,"email_column_used":email_col,"platform":platform,"message":msg}

@app.post("/import/azure/csv")
async def import_azure_csv(file: UploadFile=File(...)):
    content = await file.read(); df = read_csv_flexible(content)
    hints = EMAIL_COLUMN_HINTS["365"]+EMAIL_COLUMN_HINTS["default"]
    email_col = find_column(list(df.columns),hints) or df.columns[0]
    name_col  = find_column(list(df.columns),NAME_COLUMN_HINTS)
    dept_col  = find_column(list(df.columns),["departamento","department","depto","setor"])
    conn = get_db(); c = conn.cursor(); count = 0
    for _, row in df.iterrows():
        email = normalize_email(row.get(email_col,""))
        if not email or "@" not in email: continue
        name = str(row.get(name_col,"")).strip() if name_col else None
        dept = str(row.get(dept_col,"")).strip() if dept_col else None
        try:
            c.execute("INSERT INTO azure_users (email,name,department) VALUES (?,?,?) ON CONFLICT(email) DO UPDATE SET name=excluded.name,department=excluded.department,imported_at=CURRENT_TIMESTAMP", (email,name,dept)); count+=1
        except: pass
    c.execute("INSERT INTO import_logs (source,records_imported,notes) VALUES (?,?,?)",("azure_csv",count,f"coluna={email_col}"))
    conn.commit(); conn.close()
    return {"imported":count,"email_column_used":email_col,"message":f"{count} usuários Azure importados."}

@app.post("/import/terminated/gsheet")
async def import_terminated_gsheet(url: str=Form(...)):
    sheet_id = extract_sheet_id(url)
    if not sheet_id: raise HTTPException(status_code=400, detail="URL inválida.")
    export_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid=0"
    resp = requests.get(export_url, timeout=15)
    if resp.status_code != 200: raise HTTPException(status_code=400, detail="Não foi possível acessar a planilha.")
    df = pd.read_csv(io.StringIO(resp.text))
    return await _process_terminated_df(df, f"gsheet:{url[:60]}")

@app.post("/import/terminated/csv")
async def import_terminated_csv(file: UploadFile=File(...)):
    content = await file.read(); df = read_csv_flexible(content)
    return await _process_terminated_df(df, "csv_rh")

async def _process_terminated_df(df, source):
    hints = EMAIL_COLUMN_HINTS["default"]
    email_col = find_column(list(df.columns), hints)
    name_col  = find_column(list(df.columns), NAME_COLUMN_HINTS)
    dept_col  = find_column(list(df.columns), ["departamento","department","depto","setor","área","area"])
    date_col  = find_column(list(df.columns), ["data desligamento","data","desligamento","termination","demissão","saída"])
    conn = get_db(); c = conn.cursor()
    azure_by_name = {r["name"].lower().strip(): r["email"] for r in c.execute("SELECT email,name FROM azure_users").fetchall() if r["name"]}
    count = matched = not_found = 0
    for _, row in df.iterrows():
        email = None
        name  = str(row.get(name_col,"")).strip() if name_col else None
        dept  = str(row.get(dept_col,"")).strip() if dept_col else None
        date  = str(row.get(date_col,"")).strip() if date_col else None
        if email_col:
            raw = str(row.get(email_col,"")).strip()
            if "@" in raw: email = normalize_email(raw)
        if not email and name:
            email = azure_by_name.get(name.lower())
            if email: matched+=1
        if not email: not_found+=1; continue
        try:
            c.execute("INSERT INTO terminated_users (email,name,department,termination_date) VALUES (?,?,?,?) ON CONFLICT(email) DO UPDATE SET name=excluded.name,department=excluded.department,termination_date=excluded.termination_date,imported_at=CURRENT_TIMESTAMP", (email,name,dept,date)); count+=1
        except: pass
    c.execute("INSERT INTO import_logs (source,records_imported,notes) VALUES (?,?,?)", (source,count,f"por_nome={matched},nao_encontrados={not_found}"))
    conn.commit(); conn.close()
    msg = f"{count} desligados importados."
    if matched: msg += f" {matched} encontrados via Azure."
    if not_found: msg += f" ⚠ {not_found} sem e-mail."
    return {"imported":count,"matched_by_name":matched,"not_found":not_found,"message":msg}

@app.post("/preview/csv")
async def preview_csv(file: UploadFile=File(...), platform: str=Form(default="365")):
    content = await file.read(); df = read_csv_flexible(content)
    cols = list(df.columns)
    hints = EMAIL_COLUMN_HINTS.get(platform,[]) + EMAIL_COLUMN_HINTS["default"]
    detected = find_column(cols, hints)
    name_det  = find_column(cols, NAME_COLUMN_HINTS)
    sample = [str(v) for v in df[detected].dropna().head(5).tolist()] if detected and len(df)>0 else []
    return {"columns":cols,"email_column_detected":detected,"name_column_detected":name_det,"sample_emails":sample,"total_rows":len(df)}

@app.delete("/data/reset")
def reset_all():
    conn = get_db(); c = conn.cursor()
    for t in ["terminated_users","platform_users","azure_users","import_logs","docusign_users","docusign_sync_log","docusign_license_import","ms365_users","ms365_licenses","ms365_sync_log","ms365_tenant_users","ms365_skus","ms365_tenant_sync","hr_terminations","offboarding_matches","offboarding_decisions"]:
        c.execute(f"DELETE FROM {t}")
    conn.commit(); conn.close()
    return {"message":"Banco limpo."}

# ─── DOCUSIGN ENDPOINTS ───────────────────────────────────────────────────────

@app.get("/docusign/status")
def docusign_status():
    config = get_config(); conn = get_db(); c = conn.cursor()
    result = []
    for account in config["accounts"]:
        if not account["id"]: continue
        log = c.execute("SELECT * FROM docusign_sync_log WHERE account_id=?", (account["id"],)).fetchone()
        counts = {r["status"]:r["cnt"] for r in c.execute("SELECT status, COUNT(*) as cnt FROM docusign_users WHERE account_id=? GROUP BY status", (account["id"],)).fetchall()}
        result.append({
            "account_id": account["id"], "account_name": account["name"], "configured": bool(account["id"]),
            "last_sync": to_brt(log["synced_at"]) if log else None, "last_error": log["error"] if log else None,
            "active": counts.get("active",0), "pending": counts.get("pending",0), "total": sum(counts.values()),
        })

    # Resumo de licenças (Free/Professional) — usa a licença REAL quando importada via CSV oficial
    # do DocuSign (a API não deixa ler isso); cai para a estimativa por canSendEnvelope quando não há import.
    imported_map = {(r["account_id"], r["email"]): r["license_type"]
                     for r in c.execute("SELECT account_id, email, license_type FROM docusign_license_import").fetchall()}
    imported_accounts = {r["account_id"] for r in c.execute("SELECT DISTINCT account_id FROM docusign_license_import").fetchall()}

    # Conta licenças por PESSOA (e-mail único), não por conta. Um assento DocuSign é
    # por pessoa e compartilhado entre as contas da assinatura — quem está em 2+ contas
    # consome 1 assento, não N. Somar por conta inflava o número (ex.: 276 em vez dos
    # 254 reais que a própria DocuSign mostra). Agregamos por e-mail: a pessoa é
    # Professional se tiver licença Professional em QUALQUER conta.
    per_email = {}  # email -> {"pro": bool, "can_send": bool}
    # Só ativos/pendentes: usuário FECHADO não ocupa licença (o banco guarda o registro antigo,
    # e a importação de licença pode ainda dizer "Professional" para ele).
    for row in c.execute("SELECT account_id, email, raw_json FROM docusign_users WHERE status IN ('active','pending')").fetchall():
        email = (row["email"] or "").lower().strip()
        if not email: continue
        raw = json.loads(row["raw_json"] or "{}")
        can_send = raw.get("userSettings", {}).get("canSendEnvelope") in ("true", True)
        real = imported_map.get((row["account_id"], email))
        real_norm = "Professional" if real and "professional" in real.lower() else ("Free" if real else None)
        is_pro = (real_norm == "Professional") if real_norm else can_send
        e = per_email.setdefault(email, {"pro": False, "can_send": False})
        if is_pro: e["pro"] = True
        if can_send: e["can_send"] = True

    professional = sum(1 for e in per_email.values() if e["pro"])
    free = sum(1 for e in per_email.values() if not e["pro"])
    # GAP: paga Professional mas em nenhuma conta tem perfil que permite enviar.
    gap_count = sum(1 for e in per_email.values() if e["pro"] and not e["can_send"])

    for r in result:
        r["license_imported"] = r["account_id"] in imported_accounts

    included_seats = None
    first_account = next((a for a in config["accounts"] if a["id"]), None)
    if first_account:
        try:
            token = get_jwt_token(config["integration_key"], config["user_id"], config["rsa_key_path"])
            included_seats = get_included_seats(first_account, token)
        except Exception as e:
            print(f"Erro ao buscar seats do plano: {e}")

    conn.close()
    return {
        "accounts": result, "consent_url": generate_admin_consent_url(config["integration_key"]),
        "license_summary": {"professional": professional, "free": free, "included_seats": included_seats, "gap_count": gap_count},
    }

@app.post("/docusign/sync")
@serialized_sync
def docusign_sync(account_id: str = ""):
    config = get_config()
    token = get_jwt_token(config["integration_key"], config["user_id"], config["rsa_key_path"])
    conn = get_db()
    total_proc = 0

    try:
        # Apenas remove do dashboard geral os que vamos reimportar
        if not account_id: conn.execute("DELETE FROM platform_users WHERE platform='docusign'")

        for acc in config["accounts"]:
            if account_id and acc["id"] != account_id: continue

            try:
                users = get_users_for_account(acc, token)

                conn.execute("DELETE FROM docusign_users WHERE account_id=?", (acc["id"],))
                if account_id:
                    conn.execute("DELETE FROM platform_users WHERE platform='docusign' AND email IN (SELECT email FROM docusign_users WHERE account_id=?)", (account_id,))

                for u in users:
                    email = str(u.get("email", "")).lower().strip()
                    name = str(u.get("userName", "")).strip()
                    s_raw = str(u.get("userStatus", "Active")).lower().strip()

                    # ─── A CORREÇÃO CIRÚRGICA AQUI ───
                    if s_raw in ["active", "ativo"]:
                        status = "active"
                    elif s_raw == "closed":
                        status = "closed"  # Agora os fechados ficam como fechados e somem dos pendentes!
                    else:
                        status = "pending"

                    conn.execute("INSERT INTO docusign_users (account_id, account_name, email, name, status, raw_json) VALUES (?, ?, ?, ?, ?, ?)", (acc["id"], acc["name"], email, name, status, json.dumps(u)))

                    # Filtro para não estourar licenças falsas
                    if status == "active" and email:
                        conn.execute("""INSERT INTO platform_users (email, platform, display_name) VALUES (?, ?, ?) ON CONFLICT(email, platform) DO UPDATE SET display_name=excluded.display_name, imported_at=CURRENT_TIMESTAMP""", (email, "docusign", name))

                    total_proc += 1

                conn.execute("INSERT INTO docusign_sync_log (account_id, account_name, synced_at, error) VALUES (?, ?, CURRENT_TIMESTAMP, NULL) ON CONFLICT(account_id) DO UPDATE SET synced_at=CURRENT_TIMESTAMP, error=NULL", (acc["id"], acc["name"]))

            except Exception as e:
                print(f"Erro na conta {acc['name']}: {e}")
                conn.execute("INSERT INTO docusign_sync_log (account_id, account_name, error) VALUES (?, ?, ?) ON CONFLICT(account_id) DO UPDATE SET error=?", (acc["id"], acc["name"], str(e), str(e)))

        conn.commit()

        # Licença real (Free/Professional) via Admin API — cobre a organização inteira
        # (todas as contas) em uma chamada só, então roda sempre, mesmo se account_id
        # filtrar uma conta específica. Falha aqui não deve derrubar o resto da sincronização
        # (ex.: consentimento da Admin API ainda não concedido).
        license_msg = ""
        try:
            records = sync_real_licenses(config["integration_key"], config["user_id"], config["rsa_key_path"])
            conn.execute("DELETE FROM docusign_license_import")
            for r in records:
                conn.execute("""INSERT INTO docusign_license_import (account_id, email, license_type, status, imported_at)
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(account_id, email) DO UPDATE SET license_type=excluded.license_type, status=excluded.status, imported_at=CURRENT_TIMESTAMP""",
                    (r["account_id"], r["email"], r["license_type"], r["status"]))
            conn.commit()
            license_msg = f" {len(records)} licenças reais atualizadas."
        except Exception as e:
            print(f"Erro ao sincronizar licenças reais (Admin API): {e}")
            license_msg = " (licenças reais não atualizadas — verifique o consentimento da Admin API)"

        _safe_rebuild_offboarding()
        return {"message": f"Sincronização Finalizada! {total_proc} usuários atualizados.{license_msg}"}
    finally:
        conn.close()

@app.get("/docusign/users")
def docusign_users(account_id: str="", status: str="", search: str="", profile: str="", license: str="", gap_only: bool=False):
    conn = get_db()
    try:
        query = "SELECT account_id, email, name, status, account_name, imported_at, raw_json FROM docusign_users WHERE 1=1"
        params = []
        if account_id: query+=" AND account_id=?"; params.append(account_id)
        # Padrão: só quem tem acesso hoje (ativos e pendentes). "closed" = removidos; "todos" = tudo.
        if status == "todos": pass
        elif status:   query+=" AND status=?"; params.append(status)
        else:          query+=" AND status IN ('active','pending')"
        if search:
            query+=" AND (LOWER(email) LIKE ? OR LOWER(name) LIKE ?)"
            params.extend([f"%{search.lower()}%", f"%{search.lower()}%"])

        rows = conn.execute(query, params).fetchall()

        # Licença real, quando importada via CSV oficial do DocuSign (a API não deixa ler isso)
        imported = {(r["account_id"], r["email"]): r["license_type"]
                    for r in conn.execute("SELECT account_id, email, license_type FROM docusign_license_import").fetchall()}

        result = []
        for r in rows:
            d = dict(r)
            acc_id = d.pop("account_id")
            raw = json.loads(d.pop("raw_json") or "{}")
            p = raw.get("permissionProfileName", "Sem Perfil")
            if profile and profile != p: continue

            # A API do DocuSign não expõe "licenseType" na leitura (só aceita gravar via PUT).
            # A tela deles deriva a licença de userSettings.canSendEnvelope: quem pode enviar
            # é "Full - Professional", quem só visualiza é "Free" — reproduzimos essa mesma regra
            # como ESTIMATIVA. Quando o CSV oficial foi importado, usamos o valor REAL no lugar.
            can_send = raw.get("userSettings", {}).get("canSendEnvelope") in ("true", True)
            estimated = "Professional" if can_send else "Free"
            real = imported.get((acc_id, d["email"].lower().strip()))
            real_norm = "Professional" if real and "professional" in real.lower() else ("Free" if real else None)
            license_type = real_norm or estimated
            if license and license != license_type: continue

            # GAP: paga Professional mas o perfil não permite enviar — TI atribuiu a licença errada
            is_gap = bool(real_norm == "Professional" and not can_send and d["status"] in ("active", "pending"))
            if gap_only and not is_gap: continue

            d["permission_profile"] = p
            d["license_type"] = license_type
            d["license_source"] = "real" if real_norm else "estimado"
            d["license_gap"] = is_gap
            d["imported_at"] = to_brt(d["imported_at"])
            result.append(d)
        return result
    finally:
        conn.close()

@app.post("/docusign/sync-licenses")
@serialized_sync
def docusign_sync_licenses():
    """Atualiza só as licenças reais (Free/Professional) via Admin API, sem rodar o sync completo de usuários/envelopes."""
    config = get_config()
    records = sync_real_licenses(config["integration_key"], config["user_id"], config["rsa_key_path"])
    conn = get_db()
    try:
        conn.execute("DELETE FROM docusign_license_import")
        for r in records:
            conn.execute("""INSERT INTO docusign_license_import (account_id, email, license_type, status, imported_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(account_id, email) DO UPDATE SET license_type=excluded.license_type, status=excluded.status, imported_at=CURRENT_TIMESTAMP""",
                (r["account_id"], r["email"], r["license_type"], r["status"]))
        conn.commit()
        return {"imported": len(records), "message": f"{len(records)} licenças reais atualizadas (todas as contas)."}
    finally:
        conn.close()

@app.get("/docusign/envelopes")
def docusign_envelopes(start: str, end: str):
    config = get_config()
    token = get_jwt_token(config["integration_key"], config["user_id"], config["rsa_key_path"])
    accounts = [acc for acc in config["accounts"] if acc["id"]]
    results = []; grand_total = 0
    conn = get_db()

    try:
        # get_envelopes_count busca uma janela estendida (30 dias extras) e pagina os resultados,
        # então cada conta pode levar vários segundos. Buscar as contas em paralelo em vez de uma
        # a uma corta o tempo total de ~N contas sequenciais para ~1 conta (a mais lenta).
        with ThreadPoolExecutor(max_workers=max(1, len(accounts))) as pool:
            api_data_by_account = dict(zip(
                [acc["id"] for acc in accounts],
                pool.map(lambda acc: get_envelopes_count(acc, token, start, end), accounts),
            ))

        for acc in accounts:
            db_users = conn.execute("SELECT email, name, raw_json FROM docusign_users WHERE account_id=?", (acc["id"],)).fetchall()

            env_map = {}
            acc_total = 0

            try:
                api_data = api_data_by_account.get(acc["id"]) or {}
                acc_total = api_data.get("total", 0)

                if api_data.get("error"):
                    print(f"Erro API Envelopes ({acc['name']}): {api_data['error']}")

                for item in api_data.get("users", []):
                    clean_email = str(item.get("email", "")).lower().strip()
                    env_map[clean_email] = item.get("count", 0)
            except Exception as e:
                print(f"Erro API Envelopes ({acc['name']}): {e}")

            user_list = []
            for row in db_users:
                email_db = str(row["email"]).lower().strip()
                raw = json.loads(row["raw_json"] or "{}")
                env_count = env_map.get(email_db, 0)
                
                user_list.append({
                    "email": row["email"], 
                    "name": row["name"], 
                    "count": env_count, 
                    "permission_profile": raw.get("permissionProfileName", "Sem Perfil")
                })

            results.append({"account_id": acc["id"], "account_name": acc["name"], "envelopes_sent": acc_total, "users": user_list})
            grand_total += acc_total

        return {"total_sent": grand_total, "accounts": results}
    finally:
        conn.close()

# ─── GOOGLE WORKSPACE ENDPOINTS ───

@app.post("/google/sync")
@serialized_sync
def google_sync():
    url = os.getenv("GOOGLE_APPS_SCRIPT_URL")
    if not url: raise HTTPException(status_code=400, detail="URL do Apps Script não configurada")

    conn = get_db()
    try:
        # Timeout folgado: o Apps Script busca milhares de usuários do Workspace
        # (6k+), e com 45s estourava de vez em quando. 120s dá margem.
        for tentativa in (1, 2):
            resp = requests.get(url, timeout=120)
            try:
                data = resp.json()
                break
            except ValueError:
                if tentativa == 2:
                    raise Exception(f"O Apps Script respondeu algo que não é JSON (HTTP {resp.status_code}). "
                                    "Se acabou de publicar uma versão nova ou mudar permissões, rode autorizar() no editor e tente de novo.")
                _time.sleep(3)
        if not data.get("success"): raise Exception(data.get("error", "Erro na API Google"))

        users = data.get("users", [])
        conn.execute('''CREATE TABLE IF NOT EXISTS google_users (email TEXT PRIMARY KEY, name TEXT, status TEXT, org_unit TEXT, last_login TEXT, imported_at DATETIME DEFAULT (datetime('now', 'localtime')))''')
        for col in ("employee_id", "job_title"):   # tabelas antigas não têm as colunas
            try:
                conn.execute(f"ALTER TABLE google_users ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError:
                pass
        conn.execute("DELETE FROM google_users")
        conn.execute("DELETE FROM platform_users WHERE platform='google'")

        count = 0
        for u in users:
            email = (u.get("email") or "").lower().strip()
            if not email: continue  # evita IntegrityError (email é PK) e lixo
            name, status = u.get("name"), str(u.get("status")).lower()
            # ON CONFLICT: se o Apps Script devolver o mesmo e-mail 2x, atualiza em vez de quebrar.
            conn.execute("""INSERT INTO google_users (email, name, status, org_unit, last_login, employee_id, job_title) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET name=excluded.name, status=excluded.status, org_unit=excluded.org_unit,
                last_login=excluded.last_login, employee_id=excluded.employee_id, job_title=excluded.job_title""",
                (email, name, status, u.get("org_unit"), u.get("last_login", ""), (u.get("employee_id") or "").strip(),
                 (u.get("job_title") or "").strip()))
            if status == "active":
                conn.execute("INSERT INTO platform_users (email, platform, display_name) VALUES (?, ?, ?) ON CONFLICT(email, platform) DO UPDATE SET display_name=excluded.display_name, imported_at=CURRENT_TIMESTAMP", (email, "google", name)); count += 1

        conn.commit()
        revertidas = _reconcile_google_actions(conn)
        conn.commit()
        try:
            lic_msg = _google_sync_licenses(conn, url)
        except Exception as e:
            print(f"[google] licenças: {e}")
            lic_msg = f" ⚠ Licenças não lidas: {str(e)[:160]}"
        _safe_rebuild_offboarding()
        aviso = f" ⚠ {revertidas} conta(s) suspensa(s) pelo painel foram reativadas no Google (ver Verificar → Alertas)." if revertidas else ""
        return {"message": f"Google Atualizado! {count} injetados.{lic_msg}{aviso}"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Erro no google_sync: {e}")
        raise HTTPException(status_code=500, detail=f"Falha ao sincronizar o Google Workspace: {str(e)[:300]}")
    finally:
        conn.close()

def _google_contratadas() -> dict:
    """Total contratado por tipo de licença (backend/google_licencas.json): a API do Google só dá as atribuídas."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "google_licencas.json")
    try:
        with open(path, encoding="utf-8") as f:
            return {k.strip().lower(): int(v) for k, v in (json.load(f).get("contratadas") or {}).items()}
    except (OSError, ValueError, TypeError):
        return {}

def _google_sync_licenses(conn, url) -> str:
    """GET ?acao=licencas no Apps Script (Enterprise License Manager): uma linha por usuário e tipo."""
    sep = "&" if "?" in url else "?"
    resp = requests.get(url + sep + "acao=licencas", timeout=120)
    try:
        data = resp.json()
    except ValueError:
        raise Exception("o Apps Script não respondeu JSON. Publicou a versão nova (com ?acao=licencas)?")
    if not data.get("success"):
        err = str(data.get("error", ""))
        if "AdminLicenseManager" in err or "not defined" in err:
            err = "ative o serviço 'Enterprise License Manager API' no Apps Script e rode autorizar()"
        raise Exception(err or "erro no Apps Script")
    if "licencas" not in data:   # script antigo ignora ?acao= e devolve os usuários
        raise Exception("o Apps Script publicado ainda é a versão antiga: cole o código novo e publique uma nova versão")
    rows = data.get("licencas") or []
    conn.execute("""CREATE TABLE IF NOT EXISTS google_licenses (
        sku_id TEXT PRIMARY KEY, nome TEXT, atribuidas INTEGER, synced_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    try:
        conn.execute("ALTER TABLE google_users ADD COLUMN licenca TEXT")
    except sqlite3.OperationalError:
        pass
    cont, nomes, por_email = {}, {}, {}
    for r in rows:
        sid = r.get("sku_id") or r.get("sku") or ""
        if not sid:
            continue
        cont[sid] = cont.get(sid, 0) + 1
        nomes[sid] = r.get("sku") or sid
        em = (r.get("email") or "").lower().strip()
        if em:
            por_email.setdefault(em, []).append(nomes[sid])
    conn.execute("DELETE FROM google_licenses")
    for sid, n in cont.items():
        conn.execute("INSERT INTO google_licenses (sku_id, nome, atribuidas, synced_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)", (sid, nomes[sid], n))
    conn.execute("UPDATE google_users SET licenca=NULL")
    conn.executemany("UPDATE google_users SET licenca=? WHERE email=?", [(";".join(v), k) for k, v in por_email.items()])
    conn.commit()
    return f" {sum(cont.values())} licenças em {len(cont)} tipos."

def _google_licencas(conn) -> list:
    """Atribuídas (API) x contratadas (google_licencas.json), por tipo. Vazio se ainda não sincronizou."""
    try:
        rows = conn.execute("SELECT nome, atribuidas FROM google_licenses ORDER BY atribuidas DESC").fetchall()
    except sqlite3.OperationalError:
        return []
    tot = _google_contratadas()
    out = []
    for r in rows:
        total = tot.get((r["nome"] or "").strip().lower())
        out.append({"nome": r["nome"], "atribuidas": r["atribuidas"], "total": total,
                    "disponiveis": max(0, total - r["atribuidas"]) if total is not None else None})
    return out

@app.get("/google/licenses")
def google_licenses():
    conn = get_db()
    try:
        return _google_licencas(conn)
    finally:
        conn.close()

@app.get("/google/users")
def google_users(status: str = "", search: str = ""):
    conn = get_db()
    try: conn.execute("SELECT 1 FROM google_users LIMIT 1")
    except: return []
        
    query = "SELECT * FROM google_users WHERE 1=1"
    params = []
    if status: query += " AND status = ?"; params.append(status)
    if search: query += " AND (LOWER(email) LIKE ? OR LOWER(name) LIKE ?)"; params.extend([f"%{search.lower()}%", f"%{search.lower()}%"])
    query += " ORDER BY name ASC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]

# ─── MICROSOFT 365 / ENTRA ID ENDPOINTS ───────────────────────────────────────

def _m365_tenant_or_404(tenant: str) -> dict:
    try:
        return get_m365_tenant(tenant)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Tenant '{tenant}' não configurado (MS_EXTRA_TENANTS no .env).")

def _m365_users_table(tenant: str):
    """(tabela, filtro, parâmetros): o principal fica em ms365_users (usado no offboarding)."""
    if tenant == M365_PRIMARY:
        return "ms365_users", "1=1", []
    return "ms365_tenant_users", "tenant=?", [tenant]

def _named_tenants(conn) -> list:
    """Tenants com o nome oficial que a Microsoft devolve (gravado no sync); sem ele, o do .env."""
    try:
        org = {r[0]: r[1] for r in conn.execute("SELECT tenant, org_name FROM ms365_tenant_sync WHERE COALESCE(org_name,'')!=''")}
    except sqlite3.OperationalError:
        org = {}
    return [{**t, "nome": org.get(t["id"]) or t["nome"]} for t in get_m365_tenants()]

def _m365_tenant_stats(conn, t) -> dict:
    table, where, params = _m365_users_table(t["id"])
    log = conn.execute("SELECT * FROM ms365_tenant_sync WHERE tenant=?", (t["id"],)).fetchone()
    cnt = {r[0]: r[1] for r in conn.execute(f"SELECT account_enabled, COUNT(*) FROM {table} WHERE {where} GROUP BY account_enabled", params)}
    active, disabled = cnt.get(1, 0), cnt.get(0, 0)
    return {"id": t["id"], "nome": t["nome"], "configured": t["configured"], "principal": t["id"] == M365_PRIMARY,
            "last_sync": to_brt(log["synced_at"]) if log and log["synced_at"] else None,
            "last_error": log["error"] if log else None,
            "active": active, "disabled": disabled, "total": active + disabled}

@app.get("/microsoft365/status")
def microsoft365_status(tenant: str = M365_PRIMARY):
    """Status do tenant pedido (campos no topo, compatível) + lista de todos os tenants."""
    sel = _m365_tenant_or_404(tenant)
    conn = get_db()
    try:
        tenants = [_m365_tenant_stats(conn, t) for t in _named_tenants(conn)]
    finally:
        conn.close()
    cur = next(x for x in tenants if x["id"] == sel["id"])
    return {**cur, "tenant": cur["id"], "tenants": tenants}

def _sku_row(r) -> dict:
    d = dict(r)
    d["available"] = max(0, (d.get("total") or 0) - (d.get("consumed") or 0))
    return d

@app.get("/microsoft365/licenses")
def microsoft365_licenses(tenant: str = M365_PRIMARY):
    """SKUs do tenant: adquiridas (total) x atribuídas (consumed) x disponíveis.
    tenant=todos devolve todos os tenants, com o campo tenant."""
    conn = get_db()
    try:
        if tenant == "todos":
            rows = conn.execute("SELECT * FROM ms365_skus ORDER BY tenant, total DESC").fetchall()
        else:
            _m365_tenant_or_404(tenant)
            rows = conn.execute("SELECT * FROM ms365_skus WHERE tenant=? ORDER BY total DESC", (tenant,)).fetchall()
        return [_sku_row(r) for r in rows]
    finally:
        conn.close()

@app.get("/microsoft365/users")
def microsoft365_users(status: str = "", search: str = "", license: str = "", tenant: str = M365_PRIMARY):
    _m365_tenant_or_404(tenant)
    table, where, params = _m365_users_table(tenant)
    conn = get_db()
    try:
        query = f"SELECT * FROM {table} WHERE {where}"
        params = list(params)
        if status: query += " AND account_enabled=?"; params.append(1 if status == "active" else 0)
        if search: query += " AND (LOWER(email) LIKE ? OR LOWER(name) LIKE ?)"; params.extend([f"%{search.lower()}%", f"%{search.lower()}%"])
        if license: query += " AND licenses LIKE ?"; params.append(f"%{license}%")
        query += " ORDER BY name ASC"
        # Tenant tem ~47k contas (a maioria sem licença); sem busca/filtro, limita para não travar a tabela no navegador
        if not search and not status and not license: query += " LIMIT 500"
        rows = conn.execute(query, params).fetchall()
        return [{**dict(r), "tenant": tenant} for r in rows]
    finally:
        conn.close()

def _sync_m365_tenant(conn, t) -> tuple:
    """Baixa usuários e SKUs de um tenant. Devolve (usuários, com licença paga, reativadas)."""
    token = get_graph_token(t["tenant_id"], t["client_id"], t["client_secret"])
    skus = get_subscribed_skus(token)
    sku_part_by_id = {s["skuId"]: s["skuPartNumber"] for s in skus}
    users = get_graph_users(token)
    primary = t["id"] == M365_PRIMARY

    if primary:
        conn.execute("DELETE FROM ms365_users")
        conn.execute("DELETE FROM platform_users WHERE platform='365'")
    else:
        conn.execute("DELETE FROM ms365_tenant_users WHERE tenant=?", (t["id"],))

    count = 0
    for u in users:
        email = normalize_email(u.get("mail") or u.get("userPrincipalName") or "")
        if not email: continue
        name = u.get("displayName") or ""
        enabled = 1 if u.get("accountEnabled") else 0
        part_numbers = [sku_part_by_id.get(a["skuId"], a["skuId"]) for a in (u.get("assignedLicenses") or [])]
        friendly = [sku_friendly_name(p) for p in part_numbers]
        paid = enabled and has_paid_license(part_numbers)
        count += 1 if paid else 0

        if not primary:
            conn.execute("""INSERT INTO ms365_tenant_users (tenant, email, name, upn, account_enabled, licenses, job_title)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant, email) DO UPDATE SET name=excluded.name, upn=excluded.upn,
                account_enabled=excluded.account_enabled, licenses=excluded.licenses, job_title=excluded.job_title,
                imported_at=CURRENT_TIMESTAMP""",
                (t["id"], email, name, u.get("userPrincipalName"), enabled, ";".join(friendly), (u.get("jobTitle") or "").strip()))
            continue

        emp_id = (u.get("employeeId") or "").strip()
        aliases = sorted({p.split(":", 1)[1].lower() for p in (u.get("proxyAddresses") or []) if p.lower().startswith("smtp:")}
                         | {m.lower() for m in (u.get("otherMails") or []) if m})
        conn.execute("""INSERT INTO ms365_users (email, name, upn, account_enabled, licenses, employee_id, aliases, on_prem, job_title)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET name=excluded.name, upn=excluded.upn, account_enabled=excluded.account_enabled,
            licenses=excluded.licenses, employee_id=excluded.employee_id, aliases=excluded.aliases,
            on_prem=excluded.on_prem, job_title=excluded.job_title, imported_at=CURRENT_TIMESTAMP""",
            (email, name, u.get("userPrincipalName"), enabled, ";".join(friendly), emp_id, ";".join(aliases),
             1 if u.get("onPremisesSyncEnabled") else 0, (u.get("jobTitle") or "").strip()))
        if paid:
            conn.execute("""INSERT INTO platform_users (email, platform, display_name) VALUES (?, '365', ?)
                ON CONFLICT(email, platform) DO UPDATE SET display_name=excluded.display_name, imported_at=CURRENT_TIMESTAMP""",
                (email, name))

    # prepaidUnits.enabled = adquiridas e ativas; warning = vencidas em carência; suspended = bloqueadas
    conn.execute("DELETE FROM ms365_skus WHERE tenant=?", (t["id"],))
    for s in skus:
        part_number = s["skuPartNumber"]
        pre = s.get("prepaidUnits") or {}
        conn.execute("""INSERT INTO ms365_skus (tenant, sku_id, sku_part_number, friendly_name, total, consumed,
            suspended, warning, capability, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
            (t["id"], s["skuId"], part_number, sku_friendly_name(part_number), pre.get("enabled", 0),
             s.get("consumedUnits", 0), pre.get("suspended", 0), pre.get("warning", 0), s.get("capabilityStatus")))
    if primary:   # tabela antiga, mantida para quem ainda lê dela
        conn.execute("DELETE FROM ms365_licenses")
        conn.execute("""INSERT INTO ms365_licenses (sku_id, sku_part_number, friendly_name, total, consumed, synced_at)
            SELECT sku_id, sku_part_number, friendly_name, total, consumed, synced_at FROM ms365_skus WHERE tenant=?""", (t["id"],))
        conn.execute("""INSERT INTO ms365_sync_log (id, synced_at, error) VALUES (1, CURRENT_TIMESTAMP, NULL)
            ON CONFLICT(id) DO UPDATE SET synced_at=CURRENT_TIMESTAMP, error=NULL""")

    org_name = get_org_name(token)
    conn.execute("""INSERT INTO ms365_tenant_sync (tenant, synced_at, error, users, paid, org_name) VALUES (?, CURRENT_TIMESTAMP, NULL, ?, ?, ?)
        ON CONFLICT(tenant) DO UPDATE SET synced_at=CURRENT_TIMESTAMP, error=NULL, users=excluded.users, paid=excluded.paid,
        org_name=COALESCE(NULLIF(excluded.org_name, ''), ms365_tenant_sync.org_name)""",
        (t["id"], len(users), count, org_name))
    revertidas = _reconcile_m365_actions(conn) if primary else 0
    return len(users), count, revertidas

@app.post("/microsoft365/sync")
@serialized_sync
def microsoft365_sync(tenant: str = ""):
    """Sincroniza um tenant (?tenant=chave) ou todos os configurados. Um tenant com erro
    não impede os outros: só dá 500 se nenhum sincronizar."""
    alvos = [_m365_tenant_or_404(tenant)] if tenant else [t for t in get_m365_tenants() if t["configured"]]
    if not alvos or not all(t["configured"] for t in alvos):
        raise HTTPException(status_code=400, detail="Credenciais do Microsoft Graph não configuradas no .env")

    partes, erros, ok_primary = [], [], False
    conn = get_db()
    try:
        for t in alvos:
            try:
                n_users, n_paid, revertidas = _sync_m365_tenant(conn, t)
                conn.commit()
                ok_primary = ok_primary or t["id"] == M365_PRIMARY
                aviso = f" ⚠ {revertidas} conta(s) desativada(s) pelo painel voltaram a ficar ativas (ver Histórico)." if revertidas else ""
                partes.append(f"{t['nome']}: {n_users} usuários, {n_paid} com licença paga.{aviso}")
            except Exception as e:
                print(f"Erro no microsoft365_sync ({t['id']}): {e}")
                erros.append(f"{t['nome']}: {str(e)[:250]}")
                try:   # registrar o erro não pode gerar um segundo erro (ex.: banco ocupado)
                    conn.rollback()
                    conn.execute("""INSERT INTO ms365_tenant_sync (tenant, error) VALUES (?, ?)
                        ON CONFLICT(tenant) DO UPDATE SET error=excluded.error""", (t["id"], str(e)))
                    if t["id"] == M365_PRIMARY:
                        conn.execute("""INSERT INTO ms365_sync_log (id, error) VALUES (1, ?)
                            ON CONFLICT(id) DO UPDATE SET error=?""", (str(e), str(e)))
                    conn.commit()
                except sqlite3.Error:
                    pass
    finally:
        conn.close()
    if ok_primary:
        _safe_rebuild_offboarding()
    if not partes:
        raise HTTPException(status_code=500, detail="Falha ao sincronizar o Microsoft 365 — " + " | ".join(erros))
    msg = "Microsoft 365 sincronizado! " + " ".join(partes)
    if erros:
        msg += " ⚠ Falhou: " + " | ".join(erros)
    return {"message": msg, "erros": erros}

# ─── ALERTAS DE LICENÇA (Google Chat) ──────────────────────────────────────────

def _license_alerts(conn):
    """Linhas de alerta para licenças perto/acima do limite (threshold em %)."""
    threshold = float(os.getenv("ALERT_THRESHOLD_PCT", "90")) / 100.0
    alerts = []
    # DocuSign: assentos Professional (e-mails distintos) vs included_seats do plano.
    prof = conn.execute("SELECT COUNT(DISTINCT email) FROM docusign_license_import WHERE license_type LIKE '%Professional%'").fetchone()[0]
    seats = None
    try:
        config = get_config()
        first = next((a for a in config["accounts"] if a["id"]), None)
        if first:
            token = get_jwt_token(config["integration_key"], config["user_id"], config["rsa_key_path"])
            seats = get_included_seats(first, token)
    except Exception as e:
        print(f"Erro ao buscar seats p/ alerta: {e}")
    if seats and prof >= seats * threshold:
        extra = f" — ACIMA DO LIMITE em {prof - seats}" if prof > seats else ""
        alerts.append(f"*DocuSign Professional:* {prof}/{seats} assentos{extra}")
    # Microsoft 365: desligado por padrão (o pedido foi receber só limites do DocuSign).
    # Ative com ALERT_INCLUDE_M365=true. SKUs com tamanho relevante (>=5 assentos).
    if os.getenv("ALERT_INCLUDE_M365", "false").lower() == "true":
        nomes = {t["id"]: t["nome"] for t in _named_tenants(conn)}
        for r in conn.execute("SELECT tenant, friendly_name, total, consumed FROM ms365_skus WHERE total>=5 AND total<1000000").fetchall():
            if r["consumed"] >= r["total"] * threshold:
                extra = f" — ACIMA em {r['consumed'] - r['total']}" if r["consumed"] > r["total"] else ""
                alerts.append(f"*M365 {nomes.get(r['tenant'], r['tenant'])} — {r['friendly_name']}:* {r['consumed']}/{r['total']}{extra}")
    return alerts

@app.get("/alerts/license-status")
def alerts_license_status():
    """Só lista o que está perto/acima do limite, SEM notificar (para testar)."""
    conn = get_db()
    try:
        return {"alerts": _license_alerts(conn), "threshold_pct": float(os.getenv("ALERT_THRESHOLD_PCT", "90"))}
    finally:
        conn.close()

@app.post("/alerts/license-check")
def alerts_license_check():
    """Checa as licenças e, se houver algo perto/acima do limite, notifica no Google
    Chat (webhook em GOOGLE_CHAT_WEBHOOK_URL). Pensado para rodar junto do sync diário."""
    webhook = os.getenv("GOOGLE_CHAT_WEBHOOK_URL")
    conn = get_db()
    try:
        alerts = _license_alerts(conn)
    finally:
        conn.close()
    if not alerts:
        return {"notified": False, "reason": "nada perto do limite", "alerts": []}
    if not webhook:
        return {"notified": False, "reason": "GOOGLE_CHAT_WEBHOOK_URL não configurado", "alerts": alerts}
    text = "⚠️ *AccessGuard — Alerta de Licenças*\n\n" + "\n".join(alerts)
    try:
        resp = requests.post(webhook, json={"text": text}, timeout=15)
        ok = resp.status_code == 200
        if not ok:
            print(f"Google Chat webhook retornou {resp.status_code}: {resp.text[:200]}")
        return {"notified": ok, "alerts": alerts, "webhook_status": resp.status_code}
    except Exception as e:
        print(f"Erro ao notificar Google Chat: {e}")
        raise HTTPException(status_code=502, detail="Falha ao enviar notificação ao Google Chat. Veja os logs.")

# ─── MOVIMENTAÇÕES DE USUÁRIOS (Google Chat) ──────────────────────────────────

def _docusign_change_items(conn):
    """Estado atual dos usuários DocuSign (por conta+e-mail) para detectar mudanças.
    A 'impressão digital' inclui status + perfil + licença (estimada por canSendEnvelope,
    que vem na API leve de usuários) — assim um downgrade Professional→Free é detectado."""
    items = []
    for r in conn.execute("SELECT account_id, account_name, email, name, status, raw_json FROM docusign_users").fetchall():
        email = (r["email"] or "").lower().strip()
        if not email:
            continue
        raw = json.loads(r["raw_json"] or "{}")
        prof = raw.get("permissionProfileName", "Sem Perfil")
        can_send = raw.get("userSettings", {}).get("canSendEnvelope") in ("true", True)
        lic = "Professional" if can_send else "Free"
        name = r["name"] or email
        items.append({
            "key": f'{r["account_id"]}:{email}',
            "fp": f'{r["status"]}|{prof}|{lic}',   # status | perfil de permissão | licença
            "label": f'{name} · {r["account_name"]}',
        })
    return items

def _describe_change(old_fp, new_fp):
    """Descreve, de forma legível, o que mudou entre duas impressões digitais."""
    campos = ["status", "perfil", "licença"]
    o, n = old_fp.split("|"), new_fp.split("|")
    difs = []
    for i, c in enumerate(campos):
        ov = o[i] if i < len(o) else ""
        nv = n[i] if i < len(n) else ""
        if ov != nv:
            difs.append(f"{c}: {ov} → {nv}")
    return "; ".join(difs) if difs else "alterado"

def _diff_and_update_snapshot(conn, platform, items):
    """Compara o estado atual com o último snapshot, atualiza-o e retorna
    (first_run, novos, alterados, removidos). first_run=True quando não havia snapshot
    (baseline — não notificar, senão listaria todo mundo como 'novo')."""
    prev = {r["key"]: (r["fingerprint"], r["label"])
            for r in conn.execute("SELECT key, fingerprint, label FROM user_snapshot WHERE platform=?", (platform,)).fetchall()}
    first_run = len(prev) == 0
    cur = {it["key"]: it for it in items}
    novos = [cur[k]["label"] for k in cur if k not in prev]
    removidos = [prev[k][1] for k in prev if k not in cur]
    alterados = [(cur[k]["label"], prev[k][0], cur[k]["fp"]) for k in cur if k in prev and prev[k][0] != cur[k]["fp"]]
    conn.execute("DELETE FROM user_snapshot WHERE platform=?", (platform,))
    # usa cur.values() (dict por key) para não duplicar quando o export do DocuSign
    # traz a mesma conta+email mais de uma vez.
    conn.executemany("INSERT OR REPLACE INTO user_snapshot (platform, key, fingerprint, label) VALUES (?,?,?,?)",
                     [(platform, it["key"], it["fp"], it["label"]) for it in cur.values()])
    conn.commit()
    return first_run, novos, alterados, removidos

def _format_changes(novos, alterados, removidos, titulo, limite=20):
    def bloco(lst, head, fmt):
        if not lst:
            return []
        out = [head.format(n=len(lst))] + ["• " + fmt(x) for x in lst[:limite]]
        if len(lst) > limite:
            out.append(f"… e mais {len(lst) - limite}")
        return out
    linhas = [titulo, ""]
    linhas += bloco(novos, "🆕 *Novos ({n}):*", lambda x: x)
    linhas += bloco(alterados, "✏️ *Alteração de atribuição ({n}):*", lambda x: f"{x[0]} — {_describe_change(x[1], x[2])}")
    linhas += bloco(removidos, "🗑️ *Removidos ({n}):*", lambda x: x)
    return "\n".join(linhas)

@app.get("/alerts/changes-status")
def alerts_changes_status():
    """Mostra as movimentações detectadas SEM notificar e SEM atualizar o baseline."""
    conn = get_db()
    try:
        items = _docusign_change_items(conn)
        prev = {r["key"]: r["fingerprint"] for r in conn.execute("SELECT key, fingerprint FROM user_snapshot WHERE platform='docusign'").fetchall()}
        cur = {it["key"]: it for it in items}
        novos = [cur[k]["label"] for k in cur if k not in prev]
        removidos = [v for k, v in [(k, None) for k in prev if k not in cur]]
        alterados = [cur[k]["label"] for k in cur if k in prev and prev[k] != cur[k]["fp"]]
        return {"baseline_existe": len(prev) > 0, "novos": len(novos), "alterados": len(alterados), "removidos": len([k for k in prev if k not in cur])}
    finally:
        conn.close()

@app.post("/alerts/docusign-live-check")
@serialized_sync
def alerts_docusign_live_check():
    """Opção 2 (near real-time): atualiza SÓ os usuários do DocuSign via API leve por
    conta (get_users_for_account, sem o export pesado de licenças) e checa movimentações,
    notificando no Chat. Feito para rodar com frequência (ex.: a cada 15 min) sem
    sobrecarregar a API. A contagem de licenças continua vindo do sync completo diário."""
    config = get_config()
    token = get_jwt_token(config["integration_key"], config["user_id"], config["rsa_key_path"])
    conn = get_db()
    try:
        for acc in config["accounts"]:
            if not acc["id"]:
                continue
            try:
                users = get_users_for_account(acc, token)
                conn.execute("DELETE FROM docusign_users WHERE account_id=?", (acc["id"],))
                for u in users:
                    email = str(u.get("email", "")).lower().strip()
                    name = str(u.get("userName", "")).strip()
                    s_raw = str(u.get("userStatus", "Active")).lower().strip()
                    status = "active" if s_raw in ("active", "ativo") else ("closed" if s_raw == "closed" else "pending")
                    conn.execute("INSERT INTO docusign_users (account_id, account_name, email, name, status, raw_json) VALUES (?, ?, ?, ?, ?, ?)",
                                 (acc["id"], acc["name"], email, name, status, json.dumps(u)))
                conn.execute("INSERT INTO docusign_sync_log (account_id, account_name, synced_at, error) VALUES (?, ?, CURRENT_TIMESTAMP, NULL) ON CONFLICT(account_id) DO UPDATE SET synced_at=CURRENT_TIMESTAMP, error=NULL",
                             (acc["id"], acc["name"]))
            except Exception as e:
                print(f"[live-check] erro na conta {acc['name']}: {e}")
                conn.execute("INSERT INTO docusign_sync_log (account_id, account_name, error) VALUES (?, ?, ?) ON CONFLICT(account_id) DO UPDATE SET error=?", (acc["id"], acc["name"], str(e), str(e)))
        conn.commit()
        items = _docusign_change_items(conn)
        first_run, novos, alterados, removidos = _diff_and_update_snapshot(conn, "docusign", items)
    finally:
        conn.close()
    _safe_rebuild_offboarding()
    resumo = {"novos": len(novos), "alterados": len(alterados), "removidos": len(removidos)}
    if first_run:
        return {"notified": False, "reason": "baseline criado (primeira execução)", **resumo}
    if not (novos or alterados or removidos):
        return {"notified": False, "reason": "sem movimentações", **resumo}
    webhook = os.getenv("GOOGLE_CHAT_WEBHOOK_URL")
    text = _format_changes(novos, alterados, removidos, "👤 *AccessGuard — Movimentações DocuSign*")
    if not webhook:
        return {"notified": False, "reason": "GOOGLE_CHAT_WEBHOOK_URL não configurado", **resumo}
    try:
        resp = requests.post(webhook, json={"text": text}, timeout=15)
        return {"notified": resp.status_code == 200, "webhook_status": resp.status_code, **resumo}
    except Exception as e:
        print(f"Erro ao notificar movimentações no Chat: {e}")
        raise HTTPException(status_code=502, detail="Falha ao enviar notificação ao Google Chat.")

@app.post("/alerts/changes-check")
def alerts_changes_check():
    """Detecta movimentações de usuários do DocuSign (novos / mudança de atribuição /
    removidos) desde a última checagem e notifica no Google Chat. Roda no sync diário."""
    webhook = os.getenv("GOOGLE_CHAT_WEBHOOK_URL")
    conn = get_db()
    try:
        items = _docusign_change_items(conn)
        first_run, novos, alterados, removidos = _diff_and_update_snapshot(conn, "docusign", items)
    finally:
        conn.close()
    resumo = {"novos": len(novos), "alterados": len(alterados), "removidos": len(removidos)}
    if first_run:
        return {"notified": False, "reason": "baseline criado (primeira execução)", **resumo}
    if not (novos or alterados or removidos):
        return {"notified": False, "reason": "sem movimentações", **resumo}
    text = _format_changes(novos, alterados, removidos, "👤 *AccessGuard — Movimentações DocuSign*")
    if not webhook:
        return {"notified": False, "reason": "GOOGLE_CHAT_WEBHOOK_URL não configurado", **resumo}
    try:
        resp = requests.post(webhook, json={"text": text}, timeout=15)
        return {"notified": resp.status_code == 200, "webhook_status": resp.status_code, **resumo}
    except Exception as e:
        print(f"Erro ao notificar movimentações no Chat: {e}")
        raise HTTPException(status_code=502, detail="Falha ao enviar notificação ao Google Chat.")

# ─── OFFBOARDING (motor de identidade) ─────────────────────────────────────────

def _open_alerts(conn) -> int:
    """Contas que o painel desativou e voltaram a ficar ativas (ainda ativas agora)."""
    try:
        n = conn.execute("""SELECT COUNT(DISTINCT a.account_email) FROM offboarding_actions a
            JOIN ms365_users u ON LOWER(u.email)=a.account_email OR LOWER(u.upn)=a.account_email
            WHERE a.action='revertido' AND a.platform='365' AND u.account_enabled=1 AND NOT EXISTS (SELECT 1 FROM offboarding_decisions d WHERE d.decision='rejeitar' AND d.matricula=a.matricula
                                AND d.platform=a.platform AND LOWER(d.account_email)=LOWER(a.account_email))""").fetchone()[0]
        try:
            n += conn.execute("""SELECT COUNT(DISTINCT a.account_email) FROM offboarding_actions a
                JOIN google_users g ON LOWER(g.email)=LOWER(a.account_email)
                WHERE a.action='revertido' AND a.platform='google' AND g.status='active'
                AND NOT EXISTS (SELECT 1 FROM offboarding_actions p WHERE p.action='pessoa_errada' AND p.id>a.id
                                AND LOWER(p.account_email)=LOWER(a.account_email)) AND NOT EXISTS (SELECT 1 FROM offboarding_decisions d WHERE d.decision='rejeitar' AND d.matricula=a.matricula
                                AND d.platform=a.platform AND LOWER(d.account_email)=LOWER(a.account_email))""").fetchone()[0]
        except sqlite3.OperationalError:
            pass
        return n
    except sqlite3.OperationalError:
        return 0

def _offboarding_summary(conn):
    st = {r[0]: r[1] for r in conn.execute("SELECT match_status, COUNT(*) FROM hr_terminations GROUP BY match_status")}
    return {"pessoas": sum(st.values()), "agir": st.get("agir", 0), "revisar": st.get("revisar", 0),
            "recontratados": st.get("recontratado", 0), "sem_conta": st.get("sem_conta", 0),
            "fora_da_gestao": st.get("fora_da_gestao", 0), "alertas": _open_alerts(conn),
            "ultima_importacao": conn.execute("SELECT MAX(imported_at) FROM hr_terminations").fetchone()[0]}

# Início dos avisos de pessoa errada (deploy do #58): confirmações anteriores não viram o aviso.
AVISOS_PESSOA_ERRADA_DESDE = "2026-12-07 15:15:00"


def rebuild_offboarding():
    """Recalcula offboarding_matches a partir dos desligados importados e do estado atual
    de cada sistema. Idempotente; aplica as decisões manuais salvas."""
    conn = get_db()
    try:
        terms = [dict(r) for r in conn.execute("SELECT * FROM hr_terminations").fetchall()]
        m365 = [{"email": r["email"], "upn": r["upn"], "name": r["name"], "enabled": bool(r["account_enabled"]),
                 "employee_id": r["employee_id"] or "", "aliases": [a for a in (r["aliases"] or "").split(";") if a],
                 "job_title": r["job_title"] or ""}
                for r in conn.execute("SELECT email, upn, name, account_enabled, employee_id, aliases, job_title FROM ms365_users")]
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(google_users)")}
            opt = ", ".join(c if c in cols else f"'' AS {c}" for c in ("employee_id", "job_title"))
            google = [{"email": r["email"], "name": r["name"], "active": (r["status"] or "") == "active", "status": "ativa",
                       "employee_id": r["employee_id"] or "", "job_title": r["job_title"] or ""}
                      for r in conn.execute(f"SELECT email, name, status, {opt} FROM google_users")]
        except sqlite3.OperationalError:     # a tabela só existe depois do 1º sync do Google
            google = []
        def _ds_title(raw):
            try:
                return (json.loads(raw or "{}").get("jobTitle") or "").strip()
            except ValueError:
                return ""
        docusign = [{"email": r["email"], "name": r["name"], "active": r["status"] in ("active", "pending"),
                     "status": "ativa" if r["status"] == "active" else "pendente",
                     "label": f'{r["name"] or r["email"]} · {r["account_name"]}', "job_title": _ds_title(r["raw_json"])}
                    for r in conn.execute("SELECT email, name, status, account_name, raw_json FROM docusign_users")]
        others = [{"email": r["email"], "name": r["display_name"] or "", "platform": r["platform"]}
                  for r in conn.execute("SELECT email, platform, display_name FROM platform_users "
                                        "WHERE platform NOT IN ('365','google','docusign')")]
        decisions = {(r["matricula"], r["platform"], r["account_email"]): r["decision"]
                     for r in conn.execute("SELECT matricula, platform, account_email, decision FROM offboarding_decisions")}
        dmap_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "company_domains.json")
        dmap = offboarding.load_domain_map(dmap_path) if os.path.exists(dmap_path) else None
        # Reativada fora do painel e com login depois: provável pessoa errada -> volta para Revisar.
        suspeitas = {(r["platform"], (r["account_email"] or "").lower()): "⚠ reativada fora do painel e com login depois (provável pessoa errada)"
                     for r in conn.execute("SELECT platform, account_email FROM offboarding_actions a WHERE action='revertido' "
                                           "AND detail LIKE '%provável pessoa errada%' AND NOT EXISTS (SELECT 1 FROM offboarding_decisions d "
                                           "WHERE d.platform=a.platform AND LOWER(d.account_email)=LOWER(a.account_email) "
                                           "AND d.decision='confirmar' AND d.decided_at >= a.created_at)")}
        # ^ alerta anterior a um "É a pessoa" já foi visto: não força Revisar de novo.
        # "É a pessoa" clicado depois que os avisos de pessoa errada passaram a existir: quem clicou viu o aviso.
        vistos = {(r["matricula"], r["platform"], r["account_email"]) for r in conn.execute(
            "SELECT matricula, platform, account_email FROM offboarding_decisions WHERE decision='confirmar' AND decided_at >= ?",
            (AVISOS_PESSOA_ERRADA_DESDE,))}
        matches, people = offboarding.build_matches(terms, m365, google, docusign, others, decisions, dmap, suspeitas, vistos)
        conn.execute("DELETE FROM offboarding_matches")
        conn.executemany("""INSERT INTO offboarding_matches (matricula, person_name, company, termination_date, platform,
            account_email, account_name, account_status, confidence, method, detail, account_title, cargo_check)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(m["matricula"], m["person_name"], m["company"], m["termination_date"], m["platform"], m["account_email"],
              m["account_name"], m["account_status"], m["confidence"], m["method"], m["detail"],
              m.get("account_title", ""), m.get("cargo_check", "")) for m in matches])
        conn.executemany("UPDATE hr_terminations SET match_status=?, match_detail=? WHERE matricula=?",
                         [(st, det, mat) for mat, (st, det) in people.items()])
        conn.commit()
        return _offboarding_summary(conn)
    finally:
        conn.close()

def _safe_rebuild_offboarding():
    """Usado ao fim dos syncs: falha aqui não pode derrubar o sync."""
    try:
        rebuild_offboarding()
    except Exception as e:
        print(f"Erro ao recalcular offboarding: {e}")

@app.post("/offboarding/import")
@serialized_sync
def offboarding_import(url: str = Form(...)):
    """Importa a planilha mensal do RH (link do Google Sheets). Acumula o histórico: quem
    saiu em meses anteriores e ainda tem acesso continua aparecendo."""
    try:
        deslig_rows, geral_rows = offboarding.read_hr_sheet(url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except requests.RequestException as e:
        print(f"Erro ao baixar planilha do RH: {e}")
        raise HTTPException(status_code=502, detail="Não consegui baixar a planilha do Google. Tente de novo.")
    terms = offboarding.parse_terminations(deslig_rows)
    census = offboarding.census_index(geral_rows)
    conn = get_db()
    try:
        for t in terms:
            rehire, rdetail = offboarding.classify_rehire(t, census)
            d = offboarding.parse_date(t["termination_date"])
            conn.execute("""INSERT INTO hr_terminations (matricula, name, company, cargo, termination_date, email_rh, motivo,
                rehire_status, rehire_detail, source, imported_at) VALUES (?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(matricula) DO UPDATE SET name=excluded.name, company=excluded.company, cargo=excluded.cargo,
                termination_date=excluded.termination_date, email_rh=excluded.email_rh, motivo=excluded.motivo,
                source=excluded.source, imported_at=CURRENT_TIMESTAMP""",
                (t["matricula"], t["name"], t["company"], t["cargo"], d.isoformat() if d else t["termination_date"],
                 t["email_rh"], t["motivo"], rehire, rdetail, url[:300]))
        # Censo novo reavalia TODO o histórico: alguém desligado em agosto pode ter sido
        # readmitido em setembro.
        if census:
            for r in conn.execute("SELECT matricula, name, termination_date FROM hr_terminations").fetchall():
                rehire, rdetail = offboarding.classify_rehire(dict(r), census)
                conn.execute("UPDATE hr_terminations SET rehire_status=?, rehire_detail=? WHERE matricula=?",
                             (rehire, rdetail, r["matricula"]))
        conn.execute("INSERT INTO import_logs (source, records_imported, notes) VALUES (?,?,?)",
                     ("rh_gsheet", len(terms), f"censo={'sim' if geral_rows else 'nao'}"))
        conn.commit()
    finally:
        conn.close()
    summary = rebuild_offboarding()
    aviso = "" if geral_rows else " ⚠ Aba Geral (censo) não encontrada: recontratações NÃO foram verificadas."
    return {**summary, "importados": len(terms), "censo": bool(geral_rows),
            "message": (f"{len(terms)} desligados importados. {summary['agir']} com acesso a remover (certeza), "
                        f"{summary['revisar']} para revisar, {summary['recontratados']} recontratados.{aviso}")}

@app.post("/offboarding/rebuild")
def offboarding_rebuild():
    return rebuild_offboarding()

@app.get("/offboarding/summary")
def offboarding_summary():
    conn = get_db()
    try:
        return _offboarding_summary(conn)
    finally:
        conn.close()

@app.get("/offboarding/review")
def offboarding_review(search: str = "", platform: str = ""):
    """Fila de revisão: correspondências sem certeza total."""
    conn = get_db()
    try:
        q = ("SELECT m.*, h.cargo AS person_cargo FROM offboarding_matches m "
             "LEFT JOIN hr_terminations h ON h.matricula = m.matricula WHERE m.confidence='revisar'")
        params = []
        if platform:
            q += " AND m.platform=?"
            params.append(platform)
        if search:
            q += " AND (LOWER(m.person_name) LIKE ? OR LOWER(m.account_email) LIKE ? OR m.matricula LIKE ?)"
            params += [f"%{search.lower()}%"] * 3
        return [dict(r) for r in conn.execute(q + " ORDER BY m.person_name, m.platform", params).fetchall()]
    finally:
        conn.close()

class OffboardingDecision(BaseModel):
    matricula: str
    platform: str
    account_email: str
    decision: str          # confirmar | rejeitar | desfazer

@app.post("/offboarding/decision")
def offboarding_decision(d: OffboardingDecision, request: Request):
    if d.decision not in ("confirmar", "rejeitar", "desfazer"):
        raise HTTPException(status_code=400, detail="Decisão inválida.")
    key = (d.matricula, d.platform, d.account_email.lower())
    conn = get_db()
    try:
        if d.decision == "desfazer":
            conn.execute("DELETE FROM offboarding_decisions WHERE matricula=? AND platform=? AND account_email=?", key)
        else:
            conn.execute("""INSERT INTO offboarding_decisions (matricula, platform, account_email, decision, decided_by)
                VALUES (?,?,?,?,?) ON CONFLICT(matricula, platform, account_email) DO UPDATE SET decision=excluded.decision,
                decided_by=excluded.decided_by, decided_at=CURRENT_TIMESTAMP""", (*key, d.decision, _actor(request)))
        conn.commit()
    finally:
        conn.close()
    return rebuild_offboarding()

@app.get("/offboarding/decisions")
def offboarding_decisions(search: str = ""):
    """Decisões manuais da revisão (para conferir e desfazer)."""
    conn = get_db()
    try:
        q = """SELECT d.matricula, d.platform, d.account_email, d.decision, d.decided_at, d.decided_by,
                      h.name AS person_name, h.company, h.termination_date
               FROM offboarding_decisions d LEFT JOIN hr_terminations h ON h.matricula = d.matricula"""
        params = []
        if search:
            q += " WHERE LOWER(h.name) LIKE ? OR LOWER(d.account_email) LIKE ? OR d.matricula LIKE ?"
            params = [f"%{search.lower()}%"] * 3
        return [dict(r) for r in conn.execute(q + " ORDER BY d.decided_at DESC", params).fetchall()]
    finally:
        conn.close()

# Pacotes que incluem os apps do Office (Word/Excel/Outlook...). Prioridade na remoção:
# é licença paga parada em conta de desligado.
OFFICE_LICENSE_KEYWORDS = ["business standard", "business basic", "business premium", "office 365",
                           "microsoft 365 e", "microsoft 365 f", "apps for"]
# Não usa FREE_LICENSE_KEYWORDS: lá 'standard' marcaria o Business Standard como grátis.
M365_FREE_KEYWORDS = ["grátis", "gratis", "free", "viral", "exploratory", "trial", "dev", "adhoc",
                      "unlicensed", "stream"]

def _is_office(lic):
    return any(k in lic.lower() for k in OFFICE_LICENSE_KEYWORDS)

def _is_paid_m365(lic):
    return _is_office(lic) or not any(k in lic.lower() for k in M365_FREE_KEYWORDS)

@app.get("/offboarding/m365-licensed")
def offboarding_m365_licensed(search: str = ""):
    """Contas M365 de desligados (remover ou revisar) que ainda têm licença paga. Office primeiro."""
    conn = get_db()
    try:
        lic_by_mail = {}
        for r in conn.execute("SELECT email, upn, licenses FROM ms365_users WHERE COALESCE(licenses,'') != ''"):
            for a in (r["email"], r["upn"]):
                if a:
                    lic_by_mail[a.lower()] = r["licenses"]
        q = "SELECT * FROM offboarding_matches WHERE platform='365' AND confidence IN ('agir','revisar')"
        params = []
        if search:
            q += " AND (LOWER(person_name) LIKE ? OR LOWER(account_email) LIKE ? OR matricula LIKE ?)"
            params += [f"%{search.lower()}%"] * 3
        rows = conn.execute(q, params).fetchall()
    finally:
        conn.close()
    result = []
    for r in rows:
        paid = [l for l in (lic_by_mail.get(r["account_email"]) or "").split(";") if l and _is_paid_m365(l)]
        if not paid:
            continue
        office = [l for l in paid if _is_office(l)]
        result.append({**dict(r), "licenses": paid, "office": office})
    result.sort(key=lambda x: (not x["office"], x["confidence"] != "agir", x["person_name"] or ""))
    return result

# ─── OFFBOARDING: AÇÕES (desativar / reativar via API) ───────────────────────
# Regras de segurança:
# - Só age em contas que estão em "Remover" (confidence='agir') NO MOMENTO da execução.
# - Só desativa/suspende (reversível). Nunca exclui conta.
# - OFFBOARDING_ACTIONS_ENABLED != "true" → tudo roda como simulação.
# - Toda tentativa (simulada, ok ou erro) vai para offboarding_actions, com quem pediu.

import graph_integration as graph_api
import docusign_integration as ds_api
from fastapi import Request

API_PLATFORMS = ("365", "google", "docusign", "jira")
MAX_BATCH = 25

def _actions_allowed() -> bool:
    """Trava do servidor (.env). Se false, nem o botão da tela consegue ligar o modo real."""
    return os.getenv("OFFBOARDING_ACTIONS_ENABLED", "false").strip().lower() == "true"

def _actions_enabled() -> bool:
    if not _actions_allowed():
        return False
    conn = get_db()
    try:
        r = conn.execute("SELECT value FROM app_settings WHERE key='offboarding_live'").fetchone()
    finally:
        conn.close()
    return bool(r) and r["value"] == "true"

def _m365_key(conn, email):
    """Graph endereça por id/UPN. Convidados (#EXT#) não são achados pelo e-mail."""
    r = conn.execute("SELECT upn FROM ms365_users WHERE LOWER(email)=? OR LOWER(upn)=?", (email, email)).fetchone()
    return (r["upn"] if r and r["upn"] else email)

def _protected_emails() -> set:
    return {e.strip().lower() for e in os.getenv("OFFBOARDING_PROTECTED_EMAILS", "").split(",") if e.strip()}

def _actor(request: Request) -> str:
    # nginx repassa o usuário do Basic Auth (frontend/nginx.conf)
    return request.headers.get("x-remote-user") or "desconhecido"

def _log_action(conn, m, action, status, detail, actor, extra=None):
    conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
        status, detail, extra, actor) VALUES (?,?,?,?,?,?,?,?,?)""",
        (m["matricula"], m["person_name"], m["platform"], m["account_email"], action, status, detail,
         json.dumps(extra) if extra else None, actor))

def _google_post(action, email, **extra):
    url, token = os.getenv("GOOGLE_APPS_SCRIPT_URL"), os.getenv("GOOGLE_APPS_SCRIPT_TOKEN")
    if not url or not token:
        raise Exception("GOOGLE_APPS_SCRIPT_TOKEN não configurado (veja google_apps_script.gs, passo 4).")
    resp = requests.post(url, json={"token": token, "action": action, "email": email, **extra}, timeout=60)
    try:
        data = resp.json()
    except ValueError:
        raise Exception(f"Apps Script respondeu algo inesperado ({resp.status_code}). Publicou a versão nova?")
    if not data.get("success"):
        err = str(data.get("error"))
        if action == "set_license" and "requisição inválida" in err:
            err = "o Apps Script publicado ainda não troca licença: cole a versão nova, rode autorizar() e publique (passo 7)"
        raise Exception(f"Google: {err}")
    return data

# ─── Google: licença de conta desligada vai para Frontline Starter ──────────
# Libera as vagas de Enterprise (que acabam) sem deixar a conta sem licença (dados preservados).
# É uma troca direta no Google (update de SKU); o Histórico guarda a licença original para o desfazer.
GOOGLE_LICENCA_DESLIGADO = os.getenv("GOOGLE_LICENCA_DESLIGADO", "Google Workspace Frontline Starter").strip()

def _google_trocar_ao_desligar() -> bool:
    return os.getenv("GOOGLE_TROCAR_LICENCA_AO_DESLIGAR", "true").strip().lower() == "true"

def _gnome(nome) -> str:
    """'Google Workspace Enterprise Starter' -> 'Enterprise Starter' (texto do Histórico)."""
    n = str(nome or "")
    return n[len("Google Workspace "):] if n.lower().startswith("google workspace ") else n

def _google_skus(conn) -> dict:
    """nome (minúsculo) -> {sku_id, nome, atribuidas, total}. Vazio se o sync de licenças nunca rodou."""
    tot = _google_contratadas()
    try:
        rows = conn.execute("SELECT sku_id, nome, atribuidas FROM google_licenses").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {(r["nome"] or "").strip().lower(): {"sku_id": r["sku_id"], "nome": r["nome"], "atribuidas": r["atribuidas"] or 0,
                                                "total": tot.get((r["nome"] or "").strip().lower())} for r in rows}

def _google_vagas(info) -> Optional[int]:
    return None if not info or info.get("total") is None else info["total"] - info["atribuidas"]

def _google_plano_licenca(conn, email, de_nome=None, para_nome=None) -> dict:
    """O que fazer com a licença da conta. Padrão: a licença atual -> GOOGLE_LICENCA_DESLIGADO.
    Devolve {acao: trocar|nada|erro, motivo, de, sku_de, para, sku_para}. Não altera nada."""
    skus = _google_skus(conn)
    alvo = (para_nome or GOOGLE_LICENCA_DESLIGADO).strip().lower()
    dest = skus.get(alvo)
    if not dest:
        return {"acao": "erro", "motivo": f"Tipo de licença '{_gnome(para_nome or GOOGLE_LICENCA_DESLIGADO)}' não encontrado: sincronize o Google"}
    try:
        r = conn.execute("SELECT licenca FROM google_users WHERE LOWER(email)=?", (email.lower(),)).fetchone()
    except sqlite3.OperationalError:
        r = None
    atuais = [x.strip() for x in ((r["licenca"] if r else "") or "").split(";") if x.strip()]
    if de_nome:                                        # desfazer: sai exatamente da licença que o painel deu
        if de_nome.strip().lower() not in [a.lower() for a in atuais]:
            return {"acao": "erro", "motivo": f"A conta não está mais em {_gnome(de_nome)} (alguém mudou a licença?)"}
        outras = [de_nome]
    else:
        if not atuais:
            return {"acao": "nada", "motivo": "Sem licença"}
        outras = [a for a in atuais if a.lower() != alvo]
        if not outras:
            return {"acao": "nada", "motivo": f"Já está em {_gnome(dest['nome'])}"}
        if len(atuais) > 1:
            return {"acao": "erro", "motivo": f"Tem mais de uma licença ({', '.join(_gnome(a) for a in atuais)}): ajuste no Admin Console"}
    orig = skus.get(outras[0].strip().lower())
    if not orig:
        return {"acao": "erro", "motivo": f"Tipo de licença '{_gnome(outras[0])}' não encontrado: sincronize o Google"}
    vagas = _google_vagas(dest)
    if vagas is not None and vagas <= 0:
        return {"acao": "erro", "motivo": f"Sem vaga de {_gnome(dest['nome'])} (atualize google_licencas.json se o contrato mudou)"}
    return {"acao": "trocar", "motivo": f"{_gnome(orig['nome'])} → {_gnome(dest['nome'])}",
            "de": orig["nome"], "sku_de": orig["sku_id"], "para": dest["nome"], "sku_para": dest["sku_id"]}

def _google_trocar_licenca(conn, email, p) -> dict:
    """Executa o plano no Google e reflete na base (sem esperar o próximo sync). Levanta exceção se falhar."""
    _google_post("set_license", email, from_sku=p["sku_de"], to_sku=p["sku_para"])
    conn.execute("UPDATE google_users SET licenca=? WHERE LOWER(email)=?", (p["para"], email.lower()))
    conn.execute("UPDATE google_licenses SET atribuidas=atribuidas-1 WHERE sku_id=?", (p["sku_de"],))
    conn.execute("UPDATE google_licenses SET atribuidas=atribuidas+1 WHERE sku_id=?", (p["sku_para"],))
    return {"licenca_de": p["de"], "sku_de": p["sku_de"], "licenca_para": p["para"], "sku_para": p["sku_para"]}

def _google_desfazer_licenca(conn, email, extra) -> str:
    """Devolve a licença original gravada no Histórico. Texto para o detalhe (nunca levanta)."""
    if not (extra or {}).get("licenca_de"):
        return ""
    p = _google_plano_licenca(conn, email, de_nome=extra["licenca_para"], para_nome=extra["licenca_de"])
    if p["acao"] != "trocar":
        return f"; licença {_gnome(extra['licenca_de'])} NÃO devolvida: {p['motivo']}"
    try:
        _google_trocar_licenca(conn, email, p)
        return f"; licença {_gnome(extra['licenca_de'])} devolvida"
    except Exception as e:
        return f"; licença {_gnome(extra['licenca_de'])} NÃO devolvida: {str(e)[:200]}"

def _docusign_targets(conn, email):
    """Todas as contas DocuSign ativas com esse e-mail (a pessoa pode estar em mais de uma)."""
    out = []
    for r in conn.execute("SELECT id, account_id, account_name, user_id_ds, raw_json FROM docusign_users "
                          "WHERE LOWER(email)=? AND status IN ('active','pending')", (email,)):
        uid = r["user_id_ds"]
        if not uid:
            try:
                uid = json.loads(r["raw_json"] or "{}").get("userId")
            except ValueError:
                uid = None
        out.append((r["id"], r["account_id"], r["account_name"], uid))
    return out

def _deactivate(conn, m, remove_licenses):
    """Executa de verdade. Devolve (detalhe, extra) ou levanta exceção."""
    email = m["account_email"]
    if m["platform"] == "365":
        cfg = get_graph_config()
        onp = conn.execute("SELECT on_prem FROM ms365_users WHERE LOWER(email)=? OR LOWER(upn)=?", (email, email)).fetchone()
        if onp and onp["on_prem"]:
            raise Exception("Conta sincronizada do AD local: desative no Active Directory (o Entra replica).")
        token = get_graph_token(cfg["tenant_id"], cfg["client_id"], cfg["client_secret"])
        key = _m365_key(conn, email)
        graph_api.set_account_enabled(token, key, False)
        graph_api.revoke_sessions(token, key)
        skus = graph_api.remove_all_licenses(token, key) if remove_licenses else []
        conn.execute("UPDATE ms365_users SET account_enabled=0 WHERE LOWER(email)=? OR LOWER(upn)=?", (email, email))
        det = "Entrada bloqueada e sessões revogadas" + (f"; {len(skus)} licença(s) removida(s)" if skus else "")
        if "#ext#" in key.lower():
            det += " (conta convidada: só perde o acesso à holding)"
        return det, {"licenses_removed": skus}
    if m["platform"] == "google":
        _google_post("suspend", email)
        conn.execute("UPDATE google_users SET status='suspended' WHERE LOWER(email)=?", (email,))
        conn.execute("DELETE FROM platform_users WHERE platform='google' AND LOWER(email)=?", (email,))
        det, extra = "Conta suspensa no Google Workspace", None
        if _google_trocar_ao_desligar():
            # A suspensão já valeu: uma falha na troca de licença só vira aviso no detalhe.
            p = _google_plano_licenca(conn, email)
            if p["acao"] == "trocar":
                try:
                    extra = _google_trocar_licenca(conn, email, p)
                    det += f"; licença {p['motivo']}"
                except Exception as e:
                    det += f"; licença NÃO trocada: {str(e)[:200]}"
            elif p["acao"] == "erro":
                det += f"; licença não trocada: {p['motivo']}"
        return det, extra
    if m["platform"] == "docusign":
        targets = _docusign_targets(conn, email)
        if not targets:
            raise Exception("Nenhuma conta DocuSign ativa com esse e-mail (já foi fechada?)")
        cfg = ds_api.get_config()
        token = get_jwt_token(cfg["integration_key"], cfg["user_id"], cfg["rsa_key_path"])
        accounts = {a["id"]: a for a in cfg["accounts"]}
        closed = []
        for row_id, acc_id, acc_name, uid in targets:
            if not uid or acc_id not in accounts:
                raise Exception(f"Sem userId/conta configurada para {acc_name}; rode o sync do DocuSign")
            ds_api.close_user(accounts[acc_id], token, uid)
            conn.execute("UPDATE docusign_users SET status='closed' WHERE id=?", (row_id,))
            closed.append(acc_name)
        conn.execute("DELETE FROM platform_users WHERE platform='docusign' AND LOWER(email)=?", (email,))
        return f"Acesso fechado no DocuSign: {', '.join(closed)}", {"accounts": closed}
    if m["platform"] == "jira" and atl_api.configurado():
        return _atl_suspender(conn, email)
    # Plataformas sem API (Lucid, Bitbucket; Jira sem chave configurada): registra que foi feito à mão.
    conn.execute("DELETE FROM platform_users WHERE platform=? AND LOWER(email)=?", (m["platform"], email))
    return "Marcado como desativado manualmente", None

class DeactivateItem(BaseModel):
    matricula: str
    platform: str
    account_email: str

class DeactivateRequest(BaseModel):
    items: list[DeactivateItem]
    remove_licenses: bool = False
    dry_run: bool = False

@app.get("/offboarding/actions/config")
def offboarding_actions_config():
    return {"enabled": _actions_enabled(), "allowed": _actions_allowed(), "max_batch": MAX_BATCH,
            "google_ready": bool(os.getenv("GOOGLE_APPS_SCRIPT_TOKEN")),
            "protected": len(_protected_emails())}

class ModeRequest(BaseModel):
    enabled: bool

@app.post("/offboarding/actions/mode")
def offboarding_actions_mode(req: ModeRequest, request: Request):
    """Liga/desliga o modo real pela tela. Fica registrado no histórico."""
    if req.enabled and not _actions_allowed():
        raise HTTPException(status_code=400, detail="O servidor não permite ações reais (OFFBOARDING_ACTIONS_ENABLED=false no .env).")
    actor = _actor(request)
    conn = get_db()
    try:
        conn.execute("""INSERT INTO app_settings (key, value, updated_by) VALUES ('offboarding_live', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP""",
            ("true" if req.enabled else "false", actor))
        conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action, status, detail, actor)
            VALUES ('', '', '-', '', 'modo', 'ok', ?, ?)""",
            ("Modo real LIGADO" if req.enabled else "Modo real desligado (simulação)", actor))
        conn.commit()
    finally:
        conn.close()
    return offboarding_actions_config()

@app.post("/offboarding/deactivate")
def offboarding_deactivate(req: DeactivateRequest, request: Request):
    if not req.items:
        raise HTTPException(status_code=400, detail="Nenhuma conta selecionada.")
    if len(req.items) > MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"Máximo de {MAX_BATCH} contas por vez.")
    simulate = req.dry_run or not _actions_enabled()
    actor, protected = _actor(request), _protected_emails()
    results = []
    conn = get_db()
    try:
        for it in req.items:
            email = it.account_email.lower()
            row = conn.execute("SELECT * FROM offboarding_matches WHERE matricula=? AND platform=? AND account_email=? "
                               "AND confidence='agir'", (it.matricula, it.platform, email)).fetchone()
            base = {"matricula": it.matricula, "platform": it.platform, "account_email": email}
            if not row:
                results.append({**base, "status": "erro", "detail": "Não está em 'Remover' (confirme na revisão ou recarregue)"})
                continue
            m = dict(row)
            if email in protected:
                _log_action(conn, m, "desativar", "bloqueado", "Conta protegida (OFFBOARDING_PROTECTED_EMAILS)", actor)
                results.append({**base, "status": "bloqueado", "detail": "Conta protegida"})
                continue
            if simulate:
                det = "Simulação: nada foi alterado" + ("" if _actions_enabled() else " (ações desligadas no servidor)")
                _log_action(conn, m, "desativar", "simulado", det, actor)
                results.append({**base, "status": "simulado", "detail": det})
                continue
            try:
                det, extra = _deactivate(conn, m, req.remove_licenses and m["platform"] == "365")
                status = "manual" if det.startswith("Marcado como desativado manualmente") else "ok"
                _log_action(conn, m, "desativar", status, det, actor, extra)
                results.append({**base, "status": status, "detail": det})
            except Exception as e:
                _log_action(conn, m, "desativar", "erro", str(e)[:500], actor)
                results.append({**base, "status": "erro", "detail": str(e)[:300]})
            conn.commit()      # cada conta é gravada na hora: uma falha no meio não perde o histórico
        conn.commit()
    finally:
        conn.close()
    if not simulate:
        _safe_rebuild_offboarding()
    return {"simulated": simulate, "results": results,
            "ok": sum(r["status"] in ("ok", "manual") for r in results),
            "errors": sum(r["status"] == "erro" for r in results)}

def _alertas_resolvidos(conn, rows) -> dict:
    """Erros/alertas que já não precisam de atenção → {id: motivo}. Um erro fica resolvido quando
    uma tentativa POSTERIOR na mesma conta e sistema deu certo (ex.: troca de licença repetida depois
    de corrigir o Apps Script), ou quando a conta já está no estado desejado (desativada/suspensa)."""
    out = {}
    for r in rows:
        em = (r["account_email"] or "").lower()
        if not em or r["action"] == "modo":
            continue
        later = conn.execute("""SELECT action, created_at FROM offboarding_actions WHERE id>? AND platform=? AND LOWER(account_email)=?
            AND status IN ('ok','manual') ORDER BY id LIMIT 1""", (r["id"], r["platform"], em)).fetchone()
        if later:
            quando = to_brt(later["created_at"]) or ""
            if len(quando) >= 16:
                quando = f"{quando[8:10]}/{quando[5:7]}/{quando[:4]} {quando[11:16]}"
            rot = {"licenca": "troca de licença", "desativar": "desativação", "reativar": "reativação",
                   "pessoa_errada": "marcada como pessoa errada"}.get(later["action"], later["action"])
            out[r["id"]] = f"Resolvido depois: {rot} feita em {quando}"
            continue
        # Conta marcada como "Não é a pessoa" (em Revisar ou Pessoa errada): ficar ativa é o certo.
        if r["action"] in ("desativar", "revertido") and r["matricula"]:
            d = conn.execute("SELECT decided_at FROM offboarding_decisions WHERE matricula=? AND platform=? AND LOWER(account_email)=? "
                             "AND decision='rejeitar'", (r["matricula"], r["platform"], em)).fetchone()
            if d:
                quando = to_brt(d["decided_at"]) or ""
                if len(quando) >= 16:
                    quando = f"{quando[8:10]}/{quando[5:7]}/{quando[:4]} {quando[11:16]}"
                out[r["id"]] = f"Resolvido: marcada como não é a pessoa em {quando} (a conta é de outra pessoa e segue ativa)"
                continue
        if r["action"] in ("desativar", "revertido"):
            if r["platform"] == "365":
                u = conn.execute("SELECT account_enabled FROM ms365_users WHERE LOWER(email)=? OR LOWER(upn)=?", (em, em)).fetchone()
                if u is not None and not u["account_enabled"]:
                    out[r["id"]] = "Conta já está desativada no Microsoft 365"
            elif r["platform"] == "google":
                u = conn.execute("SELECT status FROM google_users WHERE LOWER(email)=?", (em,)).fetchone()
                if u is not None and u["status"] == "suspended":
                    out[r["id"]] = "Conta já está suspensa no Google"
            elif r["platform"] == "jira":
                _atl_tables(conn)
                u = conn.execute("SELECT membership FROM atlassian_users WHERE LOWER(email)=?", (em,)).fetchone()
                if u is not None and u["membership"] == "suspended":
                    out[r["id"]] = "Acesso já está suspenso na Atlassian"
    return out

@app.get("/offboarding/actions")
def offboarding_actions(search: str = "", limit: int = 500):
    conn = get_db()
    try:
        q, params = "SELECT * FROM offboarding_actions", []
        if search:
            q += " WHERE LOWER(person_name) LIKE ? OR LOWER(account_email) LIKE ? OR matricula LIKE ?"
            params = [f"%{search.lower()}%"] * 3
        rows = [dict(r) for r in conn.execute(q + " ORDER BY id DESC LIMIT ?", (*params, min(limit, 2000)))]
        undone = {r[0] for r in conn.execute("SELECT CAST(extra AS INTEGER) FROM offboarding_actions "
                                            "WHERE (action='reativar' AND status='ok') OR action='revertido'")}
        resolvido = _alertas_resolvidos(conn, [r for r in rows if r["status"] in ("erro", "alerta")])
        rejeitados = {(r[0], r[1], (r[2] or "").lower()) for r in conn.execute(
            "SELECT matricula, platform, account_email FROM offboarding_decisions WHERE decision='rejeitar'")}
    finally:
        conn.close()
    for r in rows:
        if r["id"] in resolvido:
            r["resolvido"] = resolvido[r["id"]]
        r["can_reactivate"] = (r["status"] == "ok" and r["id"] not in undone and (
            (r["action"] == "desativar" and r["platform"] in ("365", "google", "jira")) or r["action"] in ("downgrade", "licenca")))
        # "Pessoa errada": casamento com o RH que estava errado (desfaz o match; reativa se ainda estiver suspensa).
        r["pode_pessoa_errada"] = bool(r["matricula"]) and r["action"] in ("desativar", "revertido") \
            and r["status"] in ("ok", "alerta") and r["platform"] in ("365", "google", "jira", "docusign") \
            and (r["matricula"], r["platform"], (r["account_email"] or "").lower()) not in rejeitados
    return rows

class PessoaErradaRequest(BaseModel):
    matricula: str
    platform: str
    account_email: str
    motivo: str = ""
    reativar: bool = False      # a conta ainda está desativada/suspensa pelo painel: desfaz também

@app.post("/offboarding/pessoa-errada")
def offboarding_pessoa_errada(req: PessoaErradaRequest, request: Request):
    """O painel casou a conta com a pessoa errada do RH: desfaz o casamento de vez (decisão 'rejeitar'),
    registra no Histórico com o motivo e, se pedido, reativa a conta que o painel tinha desativado."""
    email = req.account_email.strip().lower()
    motivo = req.motivo.strip()[:300]
    actor = _actor(request)
    conn = get_db()
    try:
        h = conn.execute("SELECT name FROM hr_terminations WHERE matricula=?", (req.matricula,)).fetchone()
        if not h:
            raise HTTPException(status_code=404, detail="Matrícula não encontrada nos desligados do RH.")
        conn.execute("""INSERT INTO offboarding_decisions (matricula, platform, account_email, decision, decided_by)
            VALUES (?,?,?,'rejeitar',?) ON CONFLICT(matricula, platform, account_email) DO UPDATE SET decision='rejeitar',
            decided_by=excluded.decided_by, decided_at=CURRENT_TIMESTAMP""", (req.matricula, req.platform, email, actor))
        conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
            status, detail, extra, actor) VALUES (?,?,?,?,'pessoa_errada','ok',?,NULL,?)""",
            (req.matricula, h["name"], req.platform, email,
             "Não é a pessoa desligada: casamento desfeito" + (f". Motivo: {motivo}" if motivo else ""), actor))
        pend = None
        if req.reativar:
            pend = conn.execute(f"""SELECT a.id FROM offboarding_actions a WHERE a.action='desativar' AND a.status='ok'
                AND a.platform=? AND LOWER(a.account_email)=? AND NOT EXISTS ({_UNDONE_SQL}) ORDER BY a.id DESC LIMIT 1""",
                (req.platform, email)).fetchone()
        conn.commit()
    finally:
        conn.close()
    msg = "Casamento desfeito: a conta não volta mais para a lista desta pessoa."
    if pend:
        try:
            msg += " " + offboarding_reactivate(ReactivateRequest(action_id=pend["id"]), request)["message"] + "."
        except HTTPException as e:
            msg += f" Não consegui reativar: {e.detail}"
    else:
        _safe_rebuild_offboarding()
    return {"message": msg}

class ReactivateRequest(BaseModel):
    action_id: int

@app.post("/offboarding/reactivate")
def offboarding_reactivate(req: ReactivateRequest, request: Request):
    """Desfaz uma desativação (365: desbloqueia e devolve licenças; Google: tira a suspensão e devolve a licença).
    Grava 'Não é a pessoa' para o match, senão ele voltaria para a lista de remoção."""
    if not _actions_enabled():
        raise HTTPException(status_code=400, detail="Ações desligadas no servidor (OFFBOARDING_ACTIONS_ENABLED).")
    actor = _actor(request)
    conn = get_db()
    try:
        a = conn.execute("SELECT * FROM offboarding_actions WHERE id=? AND action IN ('desativar','downgrade','licenca') AND status='ok'",
                         (req.action_id,)).fetchone()
        if not a or (a["action"] == "desativar" and a["platform"] not in ("365", "google", "jira")):
            raise HTTPException(status_code=400, detail="Essa ação não pode ser desfeita por aqui.")
        if conn.execute("SELECT 1 FROM offboarding_actions WHERE action='reativar' AND status='ok' AND extra=?",
                        (str(a["id"]),)).fetchone():
            raise HTTPException(status_code=400, detail="Já foi reativada.")
        m, email = dict(a), a["account_email"]
        try:
            if a["action"] == "downgrade":
                # Volta a licença Professional e o perfil anterior (snapshot gravado no downgrade)
                ex = json.loads(a["extra"] or "{}")
                dcfg = get_config()
                acc = next(x for x in dcfg["accounts"] if x.get("id") == ex["account_id"])
                dtok = get_jwt_token(dcfg["integration_key"], dcfg["user_id"], dcfg["rsa_key_path"])
                err = ds_api.update_users(acc, dtok, [{"userId": ex["userId"], "licenseType": ex.get("old_license", "Professional"),
                                                       "permissionProfileId": ex["old_profile_id"]}]).get(ex["userId"])
                if err:
                    raise Exception(err)
                conn.execute("UPDATE docusign_license_import SET license_type=? WHERE account_id=? AND LOWER(email)=?",
                             (ex.get("old_license", "Professional"), ex["account_id"], email))
                det = f"Licença {ex.get('old_license', 'Professional')} e perfil {ex.get('old_profile_name')} restaurados"
            elif a["action"] == "licenca":
                ex = json.loads(a["extra"] or "{}")
                p = _google_plano_licenca(conn, email, de_nome=ex.get("licenca_para"), para_nome=ex.get("licenca_de"))
                if p["acao"] != "trocar":
                    raise Exception(p["motivo"])
                _google_trocar_licenca(conn, email, p)
                det = f"Licença {_gnome(ex.get('licenca_de'))} devolvida"
            elif a["platform"] == "365":
                cfg = get_graph_config()
                token = get_graph_token(cfg["tenant_id"], cfg["client_id"], cfg["client_secret"])
                key = _m365_key(conn, email)
                graph_api.set_account_enabled(token, key, True)
                skus = (json.loads(a["extra"] or "{}") or {}).get("licenses_removed") or []
                graph_api.add_licenses(token, key, skus)
                conn.execute("UPDATE ms365_users SET account_enabled=1 WHERE LOWER(email)=? OR LOWER(upn)=?", (email, email))
                det = "Entrada liberada" + (f"; {len(skus)} licença(s) devolvida(s)" if skus else "")
            elif a["platform"] == "jira":
                det = _atl_restaurar(conn, email, json.loads(a["extra"] or "{}"))
            else:
                _google_post("unsuspend", email)
                conn.execute("UPDATE google_users SET status='active' WHERE LOWER(email)=?", (email,))
                det = "Suspensão removida no Google" + _google_desfazer_licenca(conn, email, json.loads(a["extra"] or "{}"))
        except Exception as e:
            conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
                status, detail, extra, actor) VALUES (?,?,?,?,?,?,?,?,?)""",
                (m["matricula"], m["person_name"], m["platform"], email, "reativar", "erro", str(e)[:500], str(a["id"]), actor))
            conn.commit()
            raise HTTPException(status_code=502, detail=str(e)[:300])
        conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
            status, detail, extra, actor) VALUES (?,?,?,?,?,?,?,?,?)""",
            (m["matricula"], m["person_name"], m["platform"], email, "reativar", "ok", det, str(a["id"]), actor))
        if a["action"] == "desativar" and m["matricula"]:   # downgrade/troca de licença/sem uso não tem match de offboarding
            conn.execute("""INSERT INTO offboarding_decisions (matricula, platform, account_email, decision) VALUES (?,?,?,'rejeitar')
                ON CONFLICT(matricula, platform, account_email) DO UPDATE SET decision='rejeitar', decided_at=CURRENT_TIMESTAMP""",
                (m["matricula"], m["platform"], email))
        conn.commit()
    finally:
        conn.close()
    _safe_rebuild_offboarding()
    return {"message": det}


def _reconcile_google_actions(conn) -> int:
    """Depois do sync do Google: conta que o painel suspendeu e alguém reativou fora do painel vira alerta.
    Se a pessoa entrou depois da suspensão, o alerta diz 'provável pessoa errada' (e o match volta para Revisar)."""
    try:
        rows = conn.execute(f"""SELECT a.*, g.last_login FROM offboarding_actions a
            JOIN google_users g ON LOWER(g.email)=LOWER(a.account_email)
            WHERE a.platform='google' AND a.action='desativar' AND a.status='ok' AND g.status='active'
            AND NOT EXISTS ({_UNDONE_SQL})
            AND NOT EXISTS (SELECT 1 FROM offboarding_actions b WHERE b.platform='google' AND b.action='desativar'
                            AND b.status='ok' AND b.id>a.id AND LOWER(b.account_email)=LOWER(a.account_email))""").fetchall()
    except sqlite3.OperationalError:
        return 0
    for a in rows:
        ll = (a["last_login"] or "")[:19].replace("T", " ")
        det = "Voltou a ficar ATIVA no Google após a suspensão pelo painel (alguém reativou no Admin do Google)"
        if ll and ll > (a["created_at"] or ""):
            det += f"; houve login em {ll[8:10]}/{ll[5:7]} depois disso: provável pessoa errada. Use \"Pessoa errada\" se não for quem saiu"
        else:
            det += "; verifique quem reativou e por quê"
        conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
            status, detail, extra, actor) VALUES (?,?,?,?,'revertido','alerta',?,?,'sync')""",
            (a["matricula"], a["person_name"], "google", a["account_email"], det, str(a["id"])))
    return len(rows)

# Desfeito = reativado pelo painel OU revertido por sincronização externa (AD local).
_UNDONE_SQL = ("SELECT 1 FROM offboarding_actions r WHERE r.extra=CAST(a.id AS TEXT) AND "
               "((r.action='reativar' AND r.status='ok') OR r.action='revertido')")

def _reconcile_m365_actions(conn) -> int:
    """Depois do sync do M365: conta que o painel desativou e voltou a ficar ativa
    (ex.: Entra Connect sobrescrevendo a partir do AD local) vira um alerta no Histórico."""
    rows = conn.execute(f"""SELECT a.*, u.on_prem FROM offboarding_actions a
        JOIN ms365_users u ON LOWER(u.email)=a.account_email OR LOWER(u.upn)=a.account_email
        WHERE a.platform='365' AND a.action='desativar' AND a.status='ok' AND u.account_enabled=1
        AND NOT EXISTS ({_UNDONE_SQL})""").fetchall()
    for a in rows:
        det = "Voltou a ficar ATIVA no Azure após a desativação"
        det += (": conta sincronizada do AD local, desative no Active Directory (use o script PowerShell)"
                if a["on_prem"] else ": verifique se alguém a reativou")
        conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
            status, detail, extra, actor) VALUES (?,?,?,?,'revertido','alerta',?,?,'sync')""",
            (a["matricula"], a["person_name"], "365", a["account_email"], det, str(a["id"])))
    return len(rows)

@app.get("/offboarding/ad-local-script")
def offboarding_ad_local_script():
    """Script PowerShell para desativar no AD local as contas em 'Remover' que vêm do AD
    (o Graph não consegue: o Entra Connect sobrescreve a nuvem)."""
    conn = get_db()
    try:
        rows = conn.execute("""SELECT DISTINCT m.matricula, m.person_name, u.upn FROM offboarding_matches m
            JOIN ms365_users u ON LOWER(u.email)=m.account_email OR LOWER(u.upn)=m.account_email
            WHERE m.platform='365' AND m.confidence='agir' AND u.on_prem=1 AND u.account_enabled=1
            ORDER BY u.upn""").fetchall()
    finally:
        conn.close()
    lines = "\n".join(f"    '{r['upn']}'   # mat. {r['matricula']} - {(r['person_name'] or '').replace(chr(39), '')}" for r in rows)
    from fastapi.responses import Response
    script = f"""# AccessGuard - desativar no AD LOCAL contas de desligados ({datetime.now():%d/%m/%Y %H:%M})
# {len(rows)} conta(s). O Entra Connect replica para o Azure/M365 no próximo ciclo (~30 min).
#
# Rodar num servidor do domínio com o módulo ActiveDirectory (RSAT), como admin do AD.
# 1) Primeiro SEM parâmetro: só mostra o que faria.
#      .\\desativar-ad-local.ps1
# 2) Conferiu? Rode de verdade:
#      .\\desativar-ad-local.ps1 -Executar
# Do seu PC (com RSAT), apontando para um controlador de domínio e/ou outra conta:
#      .\\desativar-ad-local.ps1 -Server dc01.dominio.local -Credential (Get-Credential)
param([switch]$Executar, [string]$Server, [pscredential]$Credential)

# ===== No PowerShell ISE (botão Play): troque para $true para desativar de verdade =====
$MODO_REAL = $false
# =======================================================================================
if ($MODO_REAL) {{ $Executar = $true }}

Import-Module ActiveDirectory -ErrorAction Stop
if ($Executar) {{
    $log = Join-Path ([Environment]::GetFolderPath('Desktop')) ("desativar-ad-local-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + ".log")
    Start-Transcript -Path $log | Out-Null
    Write-Host "MODO REAL - log em $log" -ForegroundColor Red
}}
$ad = @{{}}
if ($Server) {{ $ad.Server = $Server }}
if ($Credential) {{ $ad.Credential = $Credential }}

$contas = @(
{lines}
)

foreach ($upn in $contas) {{
    $u = Get-ADUser @ad -Filter "UserPrincipalName -eq '$upn'" -Properties Enabled
    if (-not $u) {{ Write-Warning "Não encontrado no AD: $upn"; continue }}
    if (-not $u.Enabled) {{ Write-Host "Já desativada: $upn"; continue }}
    if ($Executar) {{
        Disable-ADAccount @ad -Identity $u
        Write-Host "DESATIVADA: $upn" -ForegroundColor Yellow
    }} else {{
        Write-Host "[simulação] desativaria: $upn" -ForegroundColor Cyan
    }}
}}
if ($Executar) {{ Stop-Transcript | Out-Null; Write-Host "`nConcluído. Log salvo em $log" }} else {{ Write-Host "`nNada foi alterado. Para valer: troque `$MODO_REAL para `$true (linha do topo) e clique em Play, ou rode com -Executar." }}
"""
    return Response(("\ufeff" + script.replace("\n", "\r\n")).encode("utf-8"), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="desativar-ad-local.ps1"'})

# ─── Atlassian Cloud (Jira, Confluence, JSM...) ──────────────────────────────
# Sync diário pela Admin API da organização (atlassian_integration.py). Alimenta:
# - a aba Sistemas → Atlassian (quem tem acesso a cada produto e quando usou por último);
# - o Offboarding: as contas ATIVAS entram como plataforma 'jira' (antes vinha de planilha);
# - o Inventário de Licenças (outras plataformas).
# Licença é sob demanda (cobra por usuário ativo): não há total contratado. Quem não usa há
# ATLASSIAN_SEM_USO_DIAS (padrão 90) aparece destacado — candidato a suspender (não é cobrado).
import atlassian_integration as atl_api  # noqa: E402

ATL_SEM_USO_DIAS = int(os.getenv("ATLASSIAN_SEM_USO_DIAS", "90"))

def _atl_ignorar() -> set:
    """ATLASSIAN_IGNORAR (.env, e-mails separados por vírgula): gestores e o próprio time de TI.
    Nunca aparecem como sem uso nem pendentes no Bitbucket, não entram nos alertas e o painel não
    deixa suspender. Continuam contando como pessoas com acesso (são cobradas)."""
    return {e.strip().lower() for e in os.getenv("ATLASSIAN_IGNORAR", "").split(",") if e.strip()}

def _atl_tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS atlassian_users (
        account_id TEXT PRIMARY KEY, email TEXT, name TEXT, status TEXT, membership TEXT, account_type TEXT,
        added_to_org TEXT, products TEXT, last_active TEXT, synced_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    cols = {c[1] for c in conn.execute("PRAGMA table_info(atlassian_users)")}
    if "directory_id" not in cols:
        conn.execute("ALTER TABLE atlassian_users ADD COLUMN directory_id TEXT")
    if "bb_acesso" not in cols:
        conn.execute("ALTER TABLE atlassian_users ADD COLUMN bb_acesso TEXT")
    # Exceção com prazo: "sei que essa pessoa está assim, me lembre de novo em N dias". Vale por lado
    # (escopo 'atlassian' = Jira/Confluence/..., 'bitbucket'): manter no Bitbucket não esconde o Jira parado.
    ecols = {c[1] for c in conn.execute("PRAGMA table_info(atlassian_excecoes)")}
    if ecols and "escopo" not in ecols:
        conn.execute("ALTER TABLE atlassian_excecoes RENAME TO atlassian_excecoes_v1")
    conn.execute("""CREATE TABLE IF NOT EXISTS atlassian_excecoes (
        account_id TEXT, escopo TEXT, nome TEXT, email TEXT, motivo TEXT, ate TEXT, criado_por TEXT,
        criado_em TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (account_id, escopo))""")
    if ecols and "escopo" not in ecols:
        for esc in ("atlassian", "bitbucket"):
            conn.execute(f"""INSERT OR IGNORE INTO atlassian_excecoes (account_id, escopo, nome, email, motivo, ate, criado_por, criado_em)
                SELECT account_id, '{esc}', nome, email, motivo, ate, criado_por, criado_em FROM atlassian_excecoes_v1""")
        conn.execute("DROP TABLE atlassian_excecoes_v1")
    # Remoção guiada do Bitbucket (a API não remove membros): quem o admin marcou como removido no Bitbucket.
    # O sync confirma (confirmado_em) quando a conta some do workspace; se continuar lá, o painel avisa.
    conn.execute("""CREATE TABLE IF NOT EXISTS bitbucket_remocoes (
        account_id TEXT PRIMARY KEY, nome TEXT, email TEXT, marcado_em TEXT DEFAULT CURRENT_TIMESTAMP, marcado_por TEXT,
        confirmado_em TEXT)""")
    # Histórico: as permissões que a pessoa tinha ANTES de sair (o Bitbucket não guarda isso).
    rcols = {r[1] for r in conn.execute("PRAGMA table_info(bitbucket_remocoes)")}
    for col in ("permissoes", "papel", "permissoes_lidas_em", "evidencia"):
        if col not in rcols:
            conn.execute(f"ALTER TABLE bitbucket_remocoes ADD COLUMN {col} TEXT")
    # Última ação conhecida no Bitbucket, sem limite de data (só para informação de quem está parado).
    # quando NULL = procurado e nada achado; procura de novo depois de BB_HIST_REVISAR_DIAS.
    conn.execute("""CREATE TABLE IF NOT EXISTS bitbucket_ultima_acao (
        account_id TEXT PRIMARY KEY, quando TEXT, tipo TEXT, repo TEXT, verificado_em TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS atlassian_sync (
        id INTEGER PRIMARY KEY CHECK (id = 1), synced_at TEXT, total INTEGER, error TEXT)""")

def _atl_ativo(u) -> bool:
    return u.get("status") == "active" and u.get("membership") == "active"

def _atl_dias(iso) -> Optional[int]:
    """Dias desde o último uso (None = nunca usou)."""
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")[:19])
    except ValueError:
        return None
    return max(0, (datetime.utcnow() - d).days)

@app.post("/atlassian/sync")
def atlassian_sync():
    if not atl_api.configurado():
        raise HTTPException(status_code=400, detail="Atlassian não configurado (ATLASSIAN_ORG_ID e ATLASSIAN_API_KEY no .env).")
    conn = get_db()
    try:
        _atl_tables(conn)
        try:
            users = atl_api.get_users()
        except Exception as e:
            conn.execute("""INSERT INTO atlassian_sync (id, synced_at, total, error) VALUES (1, CURRENT_TIMESTAMP, NULL, ?)
                ON CONFLICT(id) DO UPDATE SET error=excluded.error""", (str(e)[:500],))
            conn.commit()
            raise HTTPException(status_code=502, detail=f"Falha ao ler a Atlassian: {str(e)[:300]}")
        bb_msg, bb_n = "", 0
        if atl_api.bitbucket_configurado():
            try:
                membros = atl_api.get_bitbucket_members()
                por_id = {u["account_id"]: u for u in users}
                for m in membros:
                    u = por_id.get(m["account_id"])
                    if not u:   # membro do Bitbucket que não está na organização: sem e-mail conhecido
                        u = {"account_id": m["account_id"] or m["uuid"], "email": "", "name": m["name"], "status": "active",
                             "membership": "active", "account_type": "bitbucket", "added_to_org": "", "products": []}
                        users.append(u); por_id[u["account_id"]] = u
                    u["products"].append({"key": "bitbucket", "nome": "Bitbucket", "last_active": None, "sem_data": True})
                bb_n = len(membros)
                bb_msg = f" Bitbucket: {bb_n} membros."
                # Membro x colaborador (só acesso direto a repositório: não aparece no User directory).
                try:
                    papeis = atl_api.get_bitbucket_papeis()
                    for u in users:
                        for p in u["products"]:
                            if p["key"] == "bitbucket":
                                p["papel"] = papeis.get(u["account_id"])
                    n_col = sum(1 for v in papeis.values() if v == "collaborator")
                    if n_col:
                        bb_msg += f" {n_col} colaborador(es) com acesso só por repositório."
                except Exception as e:
                    print(f"[atlassian] papeis bitbucket: {e}")
                # Último uso = commit ou pull request (a API não informa login). Falhou: fica sem_data.
                try:
                    atv = atl_api.get_bitbucket_atividade(ATL_SEM_USO_DIAS)
                    for u in users:
                        for p in u["products"]:
                            if p["key"] != "bitbucket":
                                continue
                            # Junta o que veio pela conta, pelo e-mail do commit e pelo nome (cada evento conta uma vez só).
                            ult, acao, cont = atl_api.resumir_atividade(atv, [u["account_id"], "email:" + (u["email"] or "").lower(),
                                                                              "nome:" + (u["name"] or "").strip().lower()])
                            p.update({"last_active": ult, "sem_data": False, "janela": ATL_SEM_USO_DIAS, "acao": acao, "contagem": cont,
                                      "lido_em": None})
                            if not u["email"] and u["account_id"] in atv.get("emails", {}):
                                p["email_commit"] = atv["emails"][u["account_id"]][1]
                    bb_msg += f" Uso (commits/PRs) lido em {atv['repos']} repositórios."
                    bb_msg += _bb_ultima_acao(conn, users)
                    try:
                        bb_msg += _bb_evidencias(conn, users)
                    except Exception as e:
                        print(f"[bitbucket] evidências: {e}")
                except Exception as e:
                    # Não zera a tela: mantém a última leitura boa de cada pessoa (com a data em que foi lida).
                    ant = {}
                    for r in conn.execute("SELECT account_id, products, synced_at FROM atlassian_users"):
                        bp = next((x for x in json.loads(r["products"] or "[]") if x.get("key") == "bitbucket" and not x.get("sem_data")), None)
                        if bp:
                            ant[r["account_id"]] = dict(bp, lido_em=bp.get("lido_em") or r["synced_at"])
                    for u in users:
                        for p in u["products"]:
                            if p["key"] == "bitbucket" and u["account_id"] in ant:
                                p.update({k: v for k, v in ant[u["account_id"]].items() if k != "papel"})
                    bb_msg += f" Uso do Bitbucket não lido agora ({str(e)[:120]}); mantida a leitura anterior de {len(ant)} pessoa(s)."
            except Exception as e:
                bb_msg = f" Bitbucket NÃO sincronizado: {str(e)[:200]}"
        # Permissões diretas (rede) ANTES de gravar: o banco não fica travado durante as consultas.
        acesso = {}
        if bb_n:
            marcados = {r[0] for r in conn.execute("SELECT account_id FROM bitbucket_remocoes WHERE confirmado_em IS NULL")}
            for u in users:
                bbp = next((p for p in u["products"] if p["key"] == "bitbucket"), None)
                if bbp and (not _atl_ativo(u) or u["account_id"] in marcados or bbp.get("papel") == "collaborator"
                            or (not bbp.get("sem_data") and not bbp.get("last_active"))):
                    try:
                        acesso[u["account_id"]] = atl_api.get_bitbucket_acesso_direto(u["account_id"])
                    except Exception as e:
                        print(f"[atlassian] acesso direto {u['account_id']}: {e}")
        conn.execute("DELETE FROM atlassian_users")
        for u in users:
            lasts = [p["last_active"] for p in u["products"] if p.get("last_active")]
            conn.execute("""INSERT INTO atlassian_users (account_id, email, name, status, membership, account_type, added_to_org,
                products, last_active, directory_id) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (u["account_id"], u["email"], u["name"], u["status"], u["membership"], u["account_type"], u["added_to_org"],
                 json.dumps(u["products"]), max(lasts) if lasts else None, u.get("directory_id")))
        if bb_n:
            # Candidatos a sair do Bitbucket (sem atividade, fora/suspenso na org ou marcados como removidos):
            # em que repositórios têm acesso DIRETO — é o que faz o "Remove" parecer funcionar e a pessoa continuar.
            ids_bb = {u["account_id"] for u in users if any(p["key"] == "bitbucket" for p in u["products"])}
            conn.execute("UPDATE bitbucket_remocoes SET confirmado_em=CURRENT_TIMESTAMP WHERE confirmado_em IS NULL AND account_id NOT IN (%s)"
                         % ",".join("?" * len(ids_bb)), tuple(ids_bb))
            for aid, ac in acesso.items():
                conn.execute("UPDATE atlassian_users SET bb_acesso=? WHERE account_id=?", (json.dumps(ac), aid))
                if ac:
                    conn.execute("""UPDATE bitbucket_remocoes SET permissoes=?, permissoes_lidas_em=CURRENT_TIMESTAMP
                        WHERE account_id=? AND permissoes IS NULL""", (json.dumps(ac), aid))
        # Offboarding: quem tem acesso HOJE (ativo e com algum produto) entra como plataforma 'jira'.
        conn.execute("DELETE FROM platform_users WHERE platform='jira'")
        if atl_api.bitbucket_configurado() and bb_n:
            conn.execute("DELETE FROM platform_users WHERE platform='bitbucket'")
            for u in users:
                if u["email"] and any(p["key"] == "bitbucket" for p in u["products"]):
                    conn.execute("""INSERT INTO platform_users (email, platform, display_name, extra_data) VALUES (?, 'bitbucket', ?, ?)
                        ON CONFLICT(email, platform) DO NOTHING""", (u["email"], u["name"], json.dumps({"fonte": "bitbucket_api"})))
        n = 0
        for u in users:
            if _atl_ativo(u) and any(p["key"] != "bitbucket" for p in u["products"]) and u["email"]:
                extra = json.dumps({"fonte": "atlassian_api", "produtos": [p["nome"] for p in u["products"]]})
                conn.execute("""INSERT INTO platform_users (email, platform, display_name, extra_data) VALUES (?, 'jira', ?, ?)
                    ON CONFLICT(email, platform) DO UPDATE SET display_name=excluded.display_name, extra_data=excluded.extra_data,
                    imported_at=CURRENT_TIMESTAMP""", (u["email"], u["name"], extra))
                n += 1
        conn.execute("""INSERT INTO atlassian_sync (id, synced_at, total, error) VALUES (1, CURRENT_TIMESTAMP, ?, NULL)
            ON CONFLICT(id) DO UPDATE SET synced_at=excluded.synced_at, total=excluded.total, error=NULL""", (len(users),))
        conn.commit()
    finally:
        conn.close()
    _safe_rebuild_offboarding()
    return {"message": f"Atlassian sincronizado: {len(users)} pessoas, {n} com acesso ativo ao Jira/Confluence.{bb_msg}",
            "total": len(users), "ativos": n, "bitbucket": bb_n}

BB_HIST_REVISAR_DIAS = 30

def _bb_ultima_acao(conn, users) -> str:
    """Guarda a última ação de cada membro do Bitbucket (vista nos 90 dias) e, para quem está parado e ainda
    não tem registro, procura o último PR (1 requisição por pessoa) e o último commit antigo (busca limitada)."""
    _atl_tables(conn)
    mem = {r["account_id"]: dict(r) for r in conn.execute("SELECT * FROM bitbucket_ultima_acao")}
    lim = (datetime.utcnow() - timedelta(days=BB_HIST_REVISAR_DIAS)).strftime("%Y-%m-%d %H:%M:%S")
    gravar = []
    def grava(aid, ev):
        gravar.append((aid, ev))
    def grava_tudo():
        for aid, ev in gravar:
            conn.execute("""INSERT INTO bitbucket_ultima_acao (account_id, quando, tipo, repo, verificado_em) VALUES (?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(account_id) DO UPDATE SET quando=excluded.quando, tipo=excluded.tipo, repo=excluded.repo,
            verificado_em=CURRENT_TIMESTAMP""", (aid, *(ev or (None, None, None))))
        conn.commit()
    procurar = {}
    for u in users:
        p = next((x for x in u["products"] if x["key"] == "bitbucket"), None)
        if not p or p.get("sem_data"):
            continue
        aid = u["account_id"]
        if p.get("last_active"):
            if not mem.get(aid) or (mem[aid]["quando"] or "") < p["last_active"]:
                grava(aid, (p["last_active"], p["acao"]["tipo"], p["acao"]["repo"]))
        elif not mem.get(aid) or (not mem[aid]["quando"] and (mem[aid]["verificado_em"] or "") < lim):
            procurar[aid] = [aid, "email:" + (u["email"] or "").lower() if u["email"] else None,
                             "nome:" + (u["name"] or "").strip().lower() if u["name"] else None]
    if not procurar:
        grava_tudo()
        return ""
    achado, completo = {}, True
    try:
        for aid in procurar:
            pr = atl_api.get_bitbucket_ultimo_pr(aid)
            if pr:
                achado[aid] = pr
    except Exception as e:
        completo = False
        print(f"[bitbucket] último PR: {e}")
    hist, ok = atl_api.get_bitbucket_historico(procurar)
    completo = completo and ok
    for aid, ev in hist.items():
        if aid not in achado or ev[0] > achado[aid][0]:
            achado[aid] = ev
    for aid in procurar:
        if aid in achado or completo:   # busca cortada (limite do Bitbucket): quem faltou é procurado no próximo sync
            grava(aid, achado.get(aid))
    grava_tudo()
    return f" Última ação procurada para {len(procurar)} pessoa(s) parada(s): {len(achado)} encontrada(s)."

def _bb_evidencias(conn, users) -> str:
    """Último commit e último PR de quem foi marcado como removido (justificativa da remoção). Commits e PRs
    continuam no Bitbucket depois que a pessoa sai, então funciona também para remoções antigas.
    Rede primeiro, gravação depois (não trava o banco). Busca incompleta e nada achado: tenta no próximo sync."""
    alvo = [dict(r) for r in conn.execute("SELECT account_id, nome, email FROM bitbucket_remocoes WHERE evidencia IS NULL LIMIT 40")]
    if not alvo:
        return ""
    por_id = {u["account_id"]: u for u in users}
    procurar, prs, ok_pr = {}, {}, True
    for r in alvo:
        u = por_id.get(r["account_id"]) or {}
        bbp = next((p for p in u.get("products", []) if p.get("key") == "bitbucket"), {})
        email = (r["email"] or u.get("email") or bbp.get("email_commit") or "").lower()
        # Só conta e e-mail (nome não: homônimos dariam o commit de outra pessoa como justificativa).
        procurar[r["account_id"]] = [r["account_id"], "email:" + email if email else None]
    try:
        for aid in procurar:
            prs[aid] = atl_api.get_bitbucket_ultimo_pr_detalhe(aid)
    except Exception as e:
        ok_pr = False
        print(f"[bitbucket] evidência (PR): {e}")
    det = {}
    hist, completo = atl_api.get_bitbucket_historico(procurar, detalhes=det)
    gravar = []
    for aid in procurar:
        commit = dict(det.get(aid) or {}, quando=hist[aid][0], repo=hist[aid][2]) if aid in hist else None
        if aid not in prs or (not commit and not completo):
            continue   # leitura cortada: tenta de novo no próximo sync
        gravar.append((json.dumps({"commit": commit, "pr": prs[aid], "busca_completa": completo}), aid))
    for ev, aid in gravar:
        conn.execute("UPDATE bitbucket_remocoes SET evidencia=? WHERE account_id=?", (ev, aid))
    conn.commit()
    return f" Último commit/PR registrado para {len(gravar)} removido(s)." if gravar else ""

def _atl_rows(conn) -> list:
    _atl_tables(conn)
    out, ignorar = [], _atl_ignorar()
    hoje = datetime.utcnow().strftime("%Y-%m-%d")
    # Desligado = está na lista do RH e o motor de desligamento casou a conta (Remover ou Revisar).
    # Ter o Jira suspenso NÃO quer dizer que saiu da empresa (o painel suspende quem não usa o Jira).
    rh = {}
    for r in conn.execute("""SELECT LOWER(account_email) e, confidence, person_name, termination_date FROM offboarding_matches
                             WHERE platform IN ('bitbucket','jira') AND confidence IN ('agir','revisar')"""):
        if r["e"] and (r["e"] not in rh or r["confidence"] == "agir"):
            rh[r["e"]] = {"confianca": r["confidence"], "nome_rh": r["person_name"], "desligado_em": r["termination_date"]}
    exc = {(r["account_id"], r["escopo"]): dict(r) for r in conn.execute("SELECT * FROM atlassian_excecoes WHERE ate >= ?", (hoje,))}
    remocao = {r["account_id"]: dict(r) for r in conn.execute("SELECT * FROM bitbucket_remocoes WHERE confirmado_em IS NULL")}
    ultima = {r["account_id"]: dict(r) for r in conn.execute("SELECT * FROM bitbucket_ultima_acao")}
    ult_sync = (conn.execute("SELECT synced_at FROM atlassian_sync WHERE id=1").fetchone() or [None])[0] or ""
    for x in remocao.values():   # o sync depois da marcação ainda viu a pessoa no workspace
        x["ainda_aparece"] = bool(ult_sync) and ult_sync > (x["marcado_em"] or "")
    for r in conn.execute("SELECT * FROM atlassian_users"):
        d = dict(r)
        d["products"] = json.loads(d["products"] or "[]")
        d["bb_acesso"] = json.loads(d.get("bb_acesso") or "null")
        d["bb_papel"] = next((p.get("papel") for p in d["products"] if p.get("key") == "bitbucket"), None)
        d["excecao_atl"] = exc.get((d["account_id"], "atlassian"))
        d["excecao_bb"] = exc.get((d["account_id"], "bitbucket"))
        d["excecao"] = d["excecao_atl"] or d["excecao_bb"]
        # Regra fixa (ATLASSIAN_IGNORAR) vale para os dois lados; a exceção com prazo, só para o lado dela.
        d["ignorado"] = (d["email"] or "").lower() in ignorar
        d["ignorado_atl"] = d["ignorado"] or bool(d["excecao_atl"])
        d["ignorado_bb"] = d["ignorado"] or bool(d["excecao_bb"])
        for p in d["products"]:
            p["dias"] = _atl_dias(p.get("last_active"))
            p["sem_uso"] = (not (d["ignorado_bb"] if p["key"] == "bitbucket" else d["ignorado_atl"])) and (not p.get("sem_data")) and (p["dias"] is None or p["dias"] >= ATL_SEM_USO_DIAS)
        d["ativo"] = _atl_ativo(d)
        d["dias"] = _atl_dias(d["last_active"])
        d["bitbucket"] = any(p["key"] == "bitbucket" for p in d["products"])
        # Suspenso na organização, mas ainda membro do workspace do Bitbucket (não ligado à org):
        # continua com acesso aos repositórios — quase sempre alguém que saiu.
        d["rh"] = rh.get((d["email"] or "").lower())
        d["atl_suspenso"] = not d["ativo"] and not d["account_type"] == "bitbucket"
        # Pendente no Bitbucket = desligado pelo RH e ainda membro do workspace.
        d["bb_pendente"] = d["bitbucket"] and bool(d["rh"]) and not d["ignorado_bb"]
        d["fora_da_org"] = d["account_type"] == "bitbucket"
        bbp = next((p for p in d["products"] if p["key"] == "bitbucket"), None)
        d["email_commit"] = (bbp or {}).get("email_commit") if not d["email"] else None
        # Última ação conhecida (qualquer data): só informação, para quem não tem nada nos 90 dias.
        ua = ultima.get(d["account_id"]) if bbp else None
        d["bb_ultima"] = ({"quando": ua["quando"], "tipo": ua["tipo"], "repo": ua["repo"], "dias": _atl_dias(ua["quando"])}
                          if ua and ua["quando"] else {"procurado": True} if ua else None)
        # Marcado como removido, mas o último sync ainda viu a pessoa no workspace.
        d["bb_remocao"] = remocao.get(d["account_id"]) if d["bitbucket"] else None
        d["bb_sem_uso"] = any(p["key"] == "bitbucket" and p["sem_uso"] for p in d["products"])
        # Suspender pelo painel: conta da organização, ativa, com algum produto além do Bitbucket.
        d["pode_suspender"] = d["ativo"] and not d["ignorado_atl"] and bool(d.get("directory_id")) and bool(d["email"]) and not d["fora_da_org"]             and any(p["key"] != "bitbucket" for p in d["products"])
        # "Sem uso" da Atlassian = cobrança de Jira/Confluence/...: o Bitbucket tem contagem própria (bb_sem_uso).
        atl_prods = [p for p in d["products"] if p["key"] != "bitbucket"]
        d["sem_uso"] = d["ativo"] and bool(atl_prods) and all(p["sem_uso"] for p in atl_prods) and not any(p.get("sem_data") for p in atl_prods)
        out.append(d)
    return out

def _atl_resumo(conn) -> dict:
    rows = _atl_rows(conn)
    prods = {}
    for u in rows:
        for p in u["products"]:
            x = prods.setdefault(p["key"], {"key": p["key"], "nome": p["nome"], "ativos": 0, "suspensos": 0, "sem_uso": 0})
            if u["ativo"] or p["key"] == "bitbucket":   # Bitbucket: membro do workspace = acesso
                x["ativos"] += 1
                if p["sem_uso"]:
                    x["sem_uso"] += 1
            else:
                x["suspensos"] += 1
    sync = conn.execute("SELECT synced_at, total, error FROM atlassian_sync WHERE id=1").fetchone()
    return {"configurado": atl_api.configurado(), "bitbucket_configurado": atl_api.bitbucket_configurado(), "sem_uso_dias": ATL_SEM_USO_DIAS,
            "acoes_ligadas": _actions_enabled(), "bitbucket_workspace": atl_api.bitbucket_config()["workspace"],
            "bitbucket": {"membros": sum(1 for u in rows if u["bitbucket"]), "suspensos_na_org": sum(1 for u in rows if u["bb_pendente"]),
                          "fora_da_org": sum(1 for u in rows if u["fora_da_org"]),
                          "sem_uso": sum(1 for u in rows if u["bb_sem_uso"] and not u["bb_pendente"]),
                          "uso_lido": any(p["key"] == "bitbucket" and not p.get("sem_data") for u in rows for p in u["products"])},
            "excecoes": sum(1 for u in rows if u["excecao"]),
            "bb_remocao": {"a_remover": sum(1 for u in rows if (u["bb_pendente"] or u["bb_sem_uso"]) and not u["ignorado_bb"] and not u["bb_remocao"]),
                           "aguardando": sum(1 for u in rows if u["bb_remocao"]),
                           "confirmadas": [dict(dict(r), permissoes=json.loads(r["permissoes"]) if r["permissoes"] else None,
                                                evidencia=json.loads(r["evidencia"]) if r["evidencia"] else None) for r in conn.execute(
                               "SELECT * FROM bitbucket_remocoes WHERE confirmado_em IS NOT NULL ORDER BY confirmado_em DESC")]},
            "sincronizado_em": to_brt(sync["synced_at"]) if sync and sync["synced_at"] else None,
            "erro": sync["error"] if sync else None,
            "pessoas": len(rows), "ativos": sum(1 for u in rows if u["ativo"] and any(p["key"] != "bitbucket" for p in u["products"])),
            "suspensos": sum(1 for u in rows if not u["ativo"]), "sem_uso": sum(1 for u in rows if u["sem_uso"]),
            "ignorados": sum(1 for u in rows if u["ignorado"]),
            "produtos": sorted(prods.values(), key=lambda x: -x["ativos"])}

def _atl_suspender(conn, email):
    """Suspende o acesso à organização (todos os produtos; deixa de ser cobrado). Devolve (detalhe, extra)."""
    _atl_tables(conn)
    u = conn.execute("""SELECT account_id, directory_id, name, products FROM atlassian_users WHERE LOWER(email)=?
        AND status='active' AND membership='active'""", (email,)).fetchone()
    if not u:
        raise Exception("Nenhum acesso ativo na Atlassian com esse e-mail (já suspenso? rode o sync da Atlassian)")
    if email.lower() in _atl_ignorar():
        raise Exception("Pessoa na lista de ignorados da Atlassian (ATLASSIAN_IGNORAR): não é suspensa pelo painel")
    if not u["directory_id"]:
        raise Exception("Diretório da conta desconhecido: rode o sync da Atlassian e tente de novo")
    atl_api.suspender(u["directory_id"], u["account_id"])
    conn.execute("UPDATE atlassian_users SET membership='suspended' WHERE account_id=?", (u["account_id"],))
    conn.execute("DELETE FROM platform_users WHERE platform='jira' AND LOWER(email)=?", (email,))
    prods = [p.get("nome") for p in json.loads(u["products"] or "[]") if p.get("key") != "bitbucket"]
    det = "Acesso suspenso na Atlassian" + (f" ({', '.join(prods)})" if prods else "") + "; deixa de ser cobrado"
    return det, {"account_id": u["account_id"], "directory_id": u["directory_id"]}

def _atl_restaurar(conn, email, extra):
    _atl_tables(conn)
    aid, did = extra.get("account_id"), extra.get("directory_id")
    if not aid:
        u = conn.execute("SELECT account_id, directory_id FROM atlassian_users WHERE LOWER(email)=?", (email,)).fetchone()
        if not u:
            raise Exception("Conta não encontrada na Atlassian (rode o sync)")
        aid, did = u["account_id"], u["directory_id"]
    atl_api.restaurar(did, aid)
    conn.execute("UPDATE atlassian_users SET membership='active' WHERE account_id=?", (aid,))
    return "Acesso restaurado na Atlassian"

class AtlSuspenderRequest(BaseModel):
    mode: str = "simular"            # simular | aplicar
    account_ids: list[str] = []

@app.post("/atlassian/suspender")
def atlassian_suspender(req: AtlSuspenderRequest, request: Request):
    """Suspende quem está ativo e sem uso (escolhidos na tela). Cada um vai para o Histórico com desfazer."""
    if req.mode not in ("simular", "aplicar"):
        raise HTTPException(status_code=400, detail="Modo inválido.")
    if not req.account_ids:
        raise HTTPException(status_code=400, detail="Escolha pelo menos uma pessoa.")
    if len(req.account_ids) > MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"Máximo de {MAX_BATCH} pessoas por vez.")
    real = req.mode == "aplicar" and _actions_enabled()
    actor, protected = _actor(request), _protected_emails()
    conn = get_db()
    results = []
    try:
        rows = {u["account_id"]: u for u in _atl_rows(conn)}
        for aid in req.account_ids:
            u = rows.get(aid)
            if not u or not u["ativo"] or not u["email"]:
                results.append({"account_id": aid, "name": (u or {}).get("name"), "email": (u or {}).get("email"),
                                "status": "erro", "detail": "Não está mais ativo (recarregue)"})
                continue
            m = {"matricula": "", "person_name": u["name"], "platform": "jira", "account_email": u["email"]}
            base = {"account_id": aid, "name": u["name"], "email": u["email"]}
            if u["email"] in protected or u["ignorado_atl"]:
                why = ("Conta protegida (OFFBOARDING_PROTECTED_EMAILS)" if u["email"] in protected
                       else "Na lista de ignorados (ATLASSIAN_IGNORAR)" if u["ignorado"] else f"Exceção da Atlassian até {u['excecao_atl']['ate']}")
                _log_action(conn, m, "desativar", "bloqueado", why, actor)
                results.append({**base, "status": "bloqueado", "detail": why})
            elif not real:
                det = "Simulação: nada foi alterado" + ("" if _actions_enabled() else " (ações desligadas no servidor)")
                _log_action(conn, m, "desativar", "simulado", det, actor)
                results.append({**base, "status": "simulado", "detail": det})
            else:
                motivo = f"sem uso há {ATL_SEM_USO_DIAS}+ dias" if u["sem_uso"] else "escolhido na tela"
                try:
                    det, extra = _atl_suspender(conn, u["email"])
                    det += f" · {motivo}"
                    _log_action(conn, m, "desativar", "ok", det, actor, extra)
                    results.append({**base, "status": "ok", "detail": det})
                except Exception as e:
                    _log_action(conn, m, "desativar", "erro", str(e)[:500], actor)
                    results.append({**base, "status": "erro", "detail": str(e)[:300]})
            conn.commit()
    finally:
        conn.close()
    if real:
        _safe_rebuild_offboarding()
    return {"simulated": not real, "results": results,
            "ok": sum(r["status"] == "ok" for r in results), "errors": sum(r["status"] == "erro" for r in results)}

class AtlExcecaoRequest(BaseModel):
    account_id: str
    escopo: str = "atlassian"        # atlassian | bitbucket
    dias: int = 90
    motivo: str = ""

@app.post("/atlassian/excecoes")
def atlassian_excecao_criar(req: AtlExcecaoRequest, request: Request):
    """Mantém a pessoa como está por N dias (fora de alertas e do sem uso); depois volta a aparecer."""
    if req.escopo not in ("atlassian", "bitbucket"):
        raise HTTPException(status_code=400, detail="Escopo inválido (atlassian ou bitbucket).")
    if req.dias not in (30, 90, 180, 365):
        raise HTTPException(status_code=400, detail="Prazo inválido (30, 90, 180 ou 365 dias).")
    conn = get_db()
    try:
        _atl_tables(conn)
        u = conn.execute("SELECT name, email FROM atlassian_users WHERE account_id=?", (req.account_id,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail="Pessoa não encontrada (rode o sync da Atlassian).")
        ate = (datetime.utcnow() + timedelta(days=req.dias)).strftime("%Y-%m-%d")
        conn.execute("""INSERT INTO atlassian_excecoes (account_id, escopo, nome, email, motivo, ate, criado_por) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(account_id, escopo) DO UPDATE SET motivo=excluded.motivo, ate=excluded.ate, criado_por=excluded.criado_por,
            criado_em=CURRENT_TIMESTAMP""", (req.account_id, req.escopo, u["name"], u["email"], req.motivo.strip()[:200], ate, _actor(request)))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "ate": ate}

@app.delete("/atlassian/excecoes/{account_id}")
def atlassian_excecao_remover(account_id: str, escopo: str = "atlassian"):
    conn = get_db()
    try:
        _atl_tables(conn)
        conn.execute("DELETE FROM atlassian_excecoes WHERE account_id=? AND escopo=?", (account_id, escopo))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}

class BbRemocaoRequest(BaseModel):
    account_ids: list[str] = []

@app.post("/bitbucket/remocoes")
def bitbucket_remocao_marcar(req: BbRemocaoRequest, request: Request):
    """'Já removi no Bitbucket': o painel guarda e o próximo sync confirma se a pessoa saiu mesmo do workspace."""
    if not req.account_ids or len(req.account_ids) > 100:
        raise HTTPException(status_code=400, detail="Informe de 1 a 100 pessoas.")
    conn = get_db()
    try:
        _atl_tables(conn)
        n = 0
        for aid in req.account_ids:
            u = conn.execute("SELECT name, email, bb_acesso, products, synced_at FROM atlassian_users WHERE account_id=?", (aid,)).fetchone()
            if not u:
                continue
            papel = next((p.get("papel") for p in json.loads(u["products"] or "[]") if p.get("key") == "bitbucket"), None)
            perms = u["bb_acesso"] if u["bb_acesso"] and u["bb_acesso"] != "[]" else None
            # Foto das permissões do último sync (antes da remoção). Não apaga uma foto já guardada.
            conn.execute("""INSERT INTO bitbucket_remocoes (account_id, nome, email, marcado_por, permissoes, papel, permissoes_lidas_em)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(account_id) DO UPDATE SET marcado_em=CURRENT_TIMESTAMP, marcado_por=excluded.marcado_por, confirmado_em=NULL,
                  permissoes=COALESCE(excluded.permissoes, bitbucket_remocoes.permissoes),
                  permissoes_lidas_em=CASE WHEN excluded.permissoes IS NOT NULL THEN excluded.permissoes_lidas_em ELSE bitbucket_remocoes.permissoes_lidas_em END,
                  papel=COALESCE(excluded.papel, bitbucket_remocoes.papel)""",
                (aid, u["name"], u["email"], _actor(request), perms, papel, u["synced_at"] if perms else None))
            n += 1
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "marcados": n}

@app.delete("/bitbucket/remocoes/{account_id}")
def bitbucket_remocao_desmarcar(account_id: str):
    conn = get_db()
    try:
        _atl_tables(conn)
        conn.execute("DELETE FROM bitbucket_remocoes WHERE account_id=?", (account_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}

@app.get("/atlassian/status")
def atlassian_status():
    conn = get_db()
    try:
        return _atl_resumo(conn)
    finally:
        conn.close()

@app.get("/atlassian/users")
def atlassian_users():
    conn = get_db()
    try:
        rows = _atl_rows(conn)
    finally:
        conn.close()
    rows.sort(key=lambda u: (not u["bb_pendente"], not u["ativo"], not u["sem_uso"], (u["name"] or "").lower()))
    return rows

# ─── Google: contas JÁ suspensas que ainda seguram licença Enterprise ───────
# Ajuste único (e de vez em quando): mesma troca do desligamento, para quem foi suspenso
# antes dela existir ou direto no Admin Console. Proteções: OFFBOARDING_PROTECTED_EMAILS e
# a conta precisa CONTINUAR suspensa no momento de aplicar.
GOOGLE_LIC_MAX_BATCH = 100

def _google_suspensas_com_licenca(conn) -> list:
    try:
        rows = conn.execute("SELECT email, name, org_unit, licenca FROM google_users WHERE status='suspended' "
                            "AND licenca IS NOT NULL AND licenca<>'' ORDER BY name").fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]

@app.get("/google/licencas-suspensas")
def google_licencas_suspensas():
    """Lista do ajuste, já com o que acontece em cada conta. Não altera nada."""
    conn = get_db()
    try:
        protected = _protected_emails()
        rows, ja = [], 0
        for u in _google_suspensas_com_licenca(conn):
            em = (u["email"] or "").lower()
            p = _google_plano_licenca(conn, em)
            if p["acao"] == "nada":
                ja += 1
                continue
            status = "protegido" if em in protected else ("elegivel" if p["acao"] == "trocar" else "erro")
            rows.append({"email": em, "name": u["name"], "org_unit": u["org_unit"],
                         "licenca": "; ".join(_gnome(x) for x in (u["licenca"] or "").split(";") if x),
                         "status": status, "detalhe": "Conta protegida (OFFBOARDING_PROTECTED_EMAILS)" if status == "protegido" else p["motivo"]})
        rows.sort(key=lambda x: (x["status"] != "elegivel", x["licenca"], x["name"] or ""))
        dest = _google_skus(conn).get(GOOGLE_LICENCA_DESLIGADO.lower())
        por_tipo = {}
        for r in rows:
            if r["status"] == "elegivel":
                por_tipo[r["licenca"]] = por_tipo.get(r["licenca"], 0) + 1
        return {"destino": _gnome(GOOGLE_LICENCA_DESLIGADO), "vagas_destino": _google_vagas(dest), "rows": rows,
                "resumo": {"elegiveis": sum(r["status"] == "elegivel" for r in rows), "ja_no_destino": ja, "por_tipo": por_tipo,
                           "protegidos": sum(r["status"] == "protegido" for r in rows), "erros": sum(r["status"] == "erro" for r in rows)},
                "max_batch": GOOGLE_LIC_MAX_BATCH}
    finally:
        conn.close()

class GoogleLicencaRequest(BaseModel):
    mode: str = "simular"            # simular | aplicar
    emails: list[str] = []

@app.post("/google/licencas-suspensas/aplicar")
def google_licencas_suspensas_aplicar(req: GoogleLicencaRequest, request: Request):
    if req.mode not in ("simular", "aplicar"):
        raise HTTPException(status_code=400, detail="Modo inválido.")
    if not req.emails:
        raise HTTPException(status_code=400, detail="Escolha pelo menos uma conta.")
    if len(req.emails) > GOOGLE_LIC_MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"Máximo de {GOOGLE_LIC_MAX_BATCH} contas por vez.")
    real = req.mode == "aplicar" and _actions_enabled()
    actor, protected = _actor(request), _protected_emails()
    conn = get_db()
    try:
        atuais = {(u["email"] or "").lower(): u for u in _google_suspensas_com_licenca(conn)}
        results = []

        def log(em, name, status, detail, extra=None):
            results.append({"email": em, "name": name, "status": status, "detail": detail})
            conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
                status, detail, extra, actor) VALUES ('',?,?,?,?,?,?,?,?)""",
                (name, "google", em, "licenca", status, detail, json.dumps(extra) if extra else None, actor))

        for em in dict.fromkeys(e.lower().strip() for e in req.emails):
            u = atuais.get(em)
            if not u:
                results.append({"email": em, "name": "", "status": "ignorado", "detail": "Não está mais suspensa com licença"})
                continue
            if em in protected:
                log(em, u["name"], "bloqueado", "Conta protegida (OFFBOARDING_PROTECTED_EMAILS)")
                continue
            p = _google_plano_licenca(conn, em)
            if p["acao"] != "trocar":
                results.append({"email": em, "name": u["name"], "status": "erro" if p["acao"] == "erro" else "ignorado", "detail": p["motivo"]})
                continue
            if not real:
                log(em, u["name"], "simulado", f"Simulação: licença {p['motivo']}" + ("" if _actions_enabled() else " (ações desligadas no servidor)"))
                continue
            try:
                extra = _google_trocar_licenca(conn, em, p)
                log(em, u["name"], "ok", f"Conta suspensa: licença {p['motivo']}", extra)
            except Exception as e:
                log(em, u["name"], "erro", str(e)[:500])
            conn.commit()      # cada conta é gravada na hora
        conn.commit()
    finally:
        conn.close()
    return {"mode": req.mode, "real": real, "results": results,
            "ok": sum(r["status"] == "ok" for r in results), "errors": sum(r["status"] == "erro" for r in results),
            "ignorados": sum(r["status"] == "ignorado" for r in results)}

# ─── DocuSign: corrigir gaps de licença (Professional sem perfil de envio) ──
# Mesma regra do script de downgrade mensal, aplicada só aos GAPS:
#   licença Free + perfil "DocuSign Viewer". Diferença: confere licença E perfil
#   (o script pulava quem já era Viewer, por isso esses gaps nunca eram corrigidos).
# Proteções iguais às do script: grupo "nao_modificar" (conta sem o grupo é pulada
# inteira — fail-safe), administradores, e OFFBOARDING_PROTECTED_EMAILS.

DS_GAP_LICENSE = "Free"
DS_GAP_PROFILE = "DocuSign Viewer"
DS_PROTECT_GROUP = os.getenv("DOCUSIGN_PROTECT_GROUP", "nao_modificar")

def _docusign_gap_rows(conn):
    """Gaps = licença real Professional e perfil que não permite enviar."""
    imported = {(r["account_id"], r["email"]): r["license_type"]
                for r in conn.execute("SELECT account_id, email, license_type FROM docusign_license_import")}
    out = []
    for r in conn.execute("SELECT id, account_id, account_name, email, name, raw_json FROM docusign_users "
                          "WHERE status IN ('active','pending')"):
        raw = json.loads(r["raw_json"] or "{}")
        real = imported.get((r["account_id"], (r["email"] or "").lower().strip())) or ""
        can_send = raw.get("userSettings", {}).get("canSendEnvelope") in ("true", True)
        if "professional" in real.lower() and not can_send:
            out.append({"row_id": r["id"], "account_id": r["account_id"], "account_name": r["account_name"],
                        "email": (r["email"] or "").lower(), "name": r["name"], "raw": raw})
    return out

def _ds_license_label(real: str) -> str:
    r = (real or "").lower()
    return "Professional" if "professional" in r else "Free" if "free" in r else (real or "")

def _ds_is_admin(raw) -> bool:
    return str(raw.get("isAdmin", "")).lower() == "true" or "admin" in (raw.get("permissionProfileName") or "").lower()

def _ds_downgrade(conn, items, mode, actor, origem):
    """Licença Free + perfil DocuSign Viewer, com as proteções do script mensal:
    grupo nao_modificar (conta sem o grupo é pulada inteira), administradores e
    OFFBOARDING_PROTECTED_EMAILS. items: [{row_id, account_id, account_name, email, name, raw, licenca}].
    mode: preview (não registra) | simular | aplicar. Cada alteração vai para o Histórico com o
    estado anterior (licença e perfil), para o botão de desfazer."""
    real = mode == "aplicar" and _actions_enabled()
    log_it = mode != "preview"
    protected = _protected_emails()
    cfg = get_config()
    accounts = {x["id"]: x for x in cfg["accounts"] if x.get("id")}
    token = get_jwt_token(cfg["integration_key"], cfg["user_id"], cfg["rsa_key_path"])
    results = []
    by_acc = {}
    for g in items:
        by_acc.setdefault(g["account_id"], []).append(g)

    def log(g, status, detail, extra=None):
        results.append({"email": g["email"], "name": g["name"], "account_name": g["account_name"],
                        "profile": g["raw"].get("permissionProfileName"), "status": status, "detail": detail})
        if log_it:
            conn.execute("""INSERT INTO offboarding_actions (matricula, person_name, platform, account_email, action,
                status, detail, extra, actor) VALUES ('',?,?,?,?,?,?,?,?)""",
                (g["name"], "docusign", g["email"], "downgrade", status, f"{origem}: {detail}",
                 json.dumps(extra) if extra else None, actor))

    for acc_id, group in by_acc.items():
        acc = accounts.get(acc_id)
        if not acc:
            for g in group: log(g, "erro", "Conta DocuSign não configurada no .env")
            continue
        ok, prot_ids, prot_emails = ds_api.get_group_members(acc, token, DS_PROTECT_GROUP)
        if not ok:
            for g in group: log(g, "bloqueado", f"Conta pulada: grupo de proteção '{DS_PROTECT_GROUP}' não encontrado (fail-safe)")
            continue
        viewer_id = ds_api.get_permission_profile_id(acc, token, DS_GAP_PROFILE)
        if not viewer_id:
            for g in group: log(g, "erro", f"Perfil '{DS_GAP_PROFILE}' não existe nesta conta")
            continue
        todo = []
        for g in group:
            raw, uid = g["raw"], g["raw"].get("userId")
            if uid in prot_ids or g["email"] in prot_emails:
                log(g, "bloqueado", f"Protegido: grupo '{DS_PROTECT_GROUP}'"); continue
            if _ds_is_admin(raw):
                log(g, "bloqueado", "Protegido: administrador da conta"); continue
            if g["email"] in protected:
                log(g, "bloqueado", "Protegido: OFFBOARDING_PROTECTED_EMAILS"); continue
            if not uid:
                log(g, "erro", "Sem userId; rode o sync do DocuSign"); continue
            todo.append(g)
        if not todo:
            continue
        if not real:
            for g in todo:
                perfil, lic = g["raw"].get("permissionProfileName") or "?", g.get("licenca") or "?"
                passos = []
                if lic.lower() != DS_GAP_LICENSE.lower(): passos.append(f"licença {lic} → {DS_GAP_LICENSE}")
                if perfil.lower() != DS_GAP_PROFILE.lower(): passos.append(f"perfil {perfil} → {DS_GAP_PROFILE}")
                log(g, "simulado" if mode != "preview" else "previsto",
                    ("Simulação: " if mode != "preview" else "") + ("; ".join(passos) or "sem mudança"))
            continue
        errs = ds_api.update_users(acc, token, [
            {"userId": g["raw"]["userId"], "licenseType": DS_GAP_LICENSE, "permissionProfileId": viewer_id} for g in todo])
        for g in todo:
            raw = g["raw"]; err = errs.get(raw["userId"])
            if err:
                log(g, "erro", err[:300]); continue
            extra = {"account_id": acc_id, "userId": raw["userId"], "old_license": g.get("licenca") or "Professional",
                     "old_profile_id": raw.get("permissionProfileId"), "old_profile_name": raw.get("permissionProfileName")}
            log(g, "ok", f"Licença {DS_GAP_LICENSE} + perfil {DS_GAP_PROFILE}", extra)
            # reflete na base sem esperar o próximo sync
            raw["permissionProfileId"], raw["permissionProfileName"] = viewer_id, DS_GAP_PROFILE
            conn.execute("UPDATE docusign_users SET raw_json=? WHERE id=?", (json.dumps(raw), g["row_id"]))
            conn.execute("UPDATE docusign_license_import SET license_type=? WHERE account_id=? AND LOWER(email)=?",
                         (DS_GAP_LICENSE, acc_id, g["email"]))
        conn.commit()
    conn.commit()
    return {"mode": mode, "real": real, "results": results,
            "ok": sum(r["status"] == "ok" for r in results), "errors": sum(r["status"] == "erro" for r in results),
            "protegidos": sum(r["status"] == "bloqueado" for r in results)}

class GapFixRequest(BaseModel):
    mode: str = "preview"        # preview (não registra) | simular | aplicar
    emails: Optional[list[str]] = None   # só estes (opcional)

@app.post("/docusign/gaps/fix")
def docusign_gaps_fix(req: GapFixRequest, request: Request):
    if req.mode not in ("preview", "simular", "aplicar"):
        raise HTTPException(status_code=400, detail="Modo inválido.")
    conn = get_db()
    try:
        gaps = _docusign_gap_rows(conn)
        if req.emails:
            wanted = {e.lower() for e in req.emails}
            gaps = [g for g in gaps if g["email"] in wanted]
        for g in gaps:
            g["licenca"] = "Professional"
        return _ds_downgrade(conn, gaps, req.mode, _actor(request), "Gap de licença")
    finally:
        conn.close()

# ─── DocuSign: licenças sem uso (downgrade mensal, antes feito por script) ──
# Regra do script: quem enviou MENOS de DOCUSIGN_SEM_USO_LIMITE (5) envelopes no mês
# anterior fechado vai para Free + DocuSign Viewer. O nº de envios é o MAIOR do e-mail em
# qualquer conta; sem envio = 0. Quem já é Viewer fica de fora (nada a fazer), e quem entrou
# na conta depois do início do mês também (ainda não teve um mês cheio). Proteções em _ds_downgrade.

DS_SEM_USO_LIMITE = int(os.getenv("DOCUSIGN_SEM_USO_LIMITE", "5"))

def _ds_periodo_anterior():
    hoje = datetime.now()
    fim = hoje.replace(day=1) - timedelta(days=1)
    ini = fim.replace(day=1)
    return ini.date(), fim.date(), f"{_MESES_PT[ini.month - 1]}/{ini.year}"

def _ds_envios_usuarios(conn, ini, fim, periodo, refresh=False):
    """Envelopes ENVIADOS por e-mail e conta no período (data de envio, fuso de Brasília).
    Guardado por período: o mês fechado não muda. Se alguma conta vier incompleta, não guarda
    e levanta erro — contar 'sem dado' como 0 com leitura parcial rebaixaria quem usa."""
    conn.execute("""CREATE TABLE IF NOT EXISTS docusign_envios_usuario (
        periodo TEXT, account_id TEXT, email TEXT, envios INTEGER, PRIMARY KEY(periodo, account_id, email))""")
    conn.execute("CREATE TABLE IF NOT EXISTS docusign_envios_periodo (periodo TEXT PRIMARY KEY, gerado_em TEXT DEFAULT CURRENT_TIMESTAMP)")
    done = conn.execute("SELECT gerado_em FROM docusign_envios_periodo WHERE periodo=?", (periodo,)).fetchone()
    if not done or refresh:
        cfg = get_config()
        token = get_jwt_token(cfg["integration_key"], cfg["user_id"], cfg["rsa_key_path"])
        accs = [x for x in cfg["accounts"] if x.get("id")]
        with ThreadPoolExecutor(max_workers=max(1, len(accs))) as pool:
            res = list(pool.map(lambda x: get_envelopes_count(x, token, ini.isoformat(), fim.isoformat()), accs))
        for x, r in zip(accs, res):
            if r.get("error"):
                raise Exception(f"Envelopes de {x['name']}: {str(r['error'])[:200]}")
            if r.get("partial"):
                raise Exception(f"Envelopes de {x['name']}: leitura incompleta da API do DocuSign. Tente de novo em alguns minutos.")
        conn.execute("DELETE FROM docusign_envios_usuario WHERE periodo=?", (periodo,))
        for x, r in zip(accs, res):
            conn.executemany("INSERT OR REPLACE INTO docusign_envios_usuario (periodo, account_id, email, envios) VALUES (?,?,?,?)",
                             [(periodo, x["id"], u["email"], u["count"]) for u in r.get("users") or []])
        conn.execute("INSERT OR REPLACE INTO docusign_envios_periodo (periodo, gerado_em) VALUES (?, CURRENT_TIMESTAMP)", (periodo,))
        conn.commit()
        done = conn.execute("SELECT gerado_em FROM docusign_envios_periodo WHERE periodo=?", (periodo,)).fetchone()
    por_email, por_conta = {}, {}
    for r in conn.execute("SELECT account_id, email, envios FROM docusign_envios_usuario WHERE periodo=?", (periodo,)):
        por_conta[(r["account_id"], r["email"])] = r["envios"]
        por_email[r["email"]] = max(r["envios"], por_email.get(r["email"], 0))
    return por_email, por_conta, done["gerado_em"]

def _ds_sem_uso(conn, refresh=False):
    ini, fim, periodo = _ds_periodo_anterior()
    por_email, por_conta, gerado_em = _ds_envios_usuarios(conn, ini, fim, periodo, refresh)
    imported = {(r["account_id"], (r["email"] or "").lower()): r["license_type"]
                for r in conn.execute("SELECT account_id, email, license_type FROM docusign_license_import")}
    itens, novos = [], 0
    for r in conn.execute("SELECT id, account_id, account_name, email, name, raw_json FROM docusign_users "
                          "WHERE status IN ('active','pending')"):
        raw = json.loads(r["raw_json"] or "{}")
        email = (r["email"] or "").lower().strip()
        if (raw.get("permissionProfileName") or "").lower() == DS_GAP_PROFILE.lower():
            continue   # já é Viewer: nada a fazer (igual ao script)
        env = por_email.get(email, 0)
        if env >= DS_SEM_USO_LIMITE:
            continue
        entrou = (raw.get("userAddedToAccountDateTime") or raw.get("createdDateTime") or "")[:10]
        if entrou and entrou >= ini.isoformat():
            novos += 1
            continue   # entrou na conta durante/depois do período: ainda não teve um mês cheio
        itens.append({"row_id": r["id"], "account_id": r["account_id"], "account_name": r["account_name"], "email": email,
                      "name": r["name"], "raw": raw, "licenca": _ds_license_label(imported.get((r["account_id"], email))),
                      "envios": env, "envios_conta": por_conta.get((r["account_id"], email), 0), "entrou": entrou})
    return {"periodo": periodo, "inicio": ini.isoformat(), "fim": fim.isoformat(), "limite": DS_SEM_USO_LIMITE,
            "envios_lidos_em": to_brt(gerado_em) if gerado_em else None, "novos_ignorados": novos, "itens": itens}

@app.get("/docusign/sem-uso")
def docusign_sem_uso(refresh: bool = False):
    """Lista do downgrade mensal, já com quem é protegido (e por quê). Não altera nada."""
    conn = get_db()
    try:
        try:
            base = _ds_sem_uso(conn, refresh)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Não foi possível contar os envios do mês: {str(e)[:250]}")
        plano = _ds_downgrade(conn, base["itens"], "preview", "", "Sem uso")
        res = {(x["account_name"], x["email"]): x for x in plano["results"]}
        rows = []
        for it in base["itens"]:
            r = res.get((it["account_name"], it["email"]), {})
            rows.append({"key": it["account_id"] + ":" + it["email"], "account_id": it["account_id"], "account_name": it["account_name"],
                         "email": it["email"], "name": it["name"], "perfil": it["raw"].get("permissionProfileName"),
                         "licenca": it["licenca"], "envios": it["envios"], "envios_conta": it["envios_conta"], "entrou": it["entrou"],
                         "status": {"previsto": "elegivel", "bloqueado": "protegido"}.get(r.get("status"), r.get("status") or "erro"),
                         "detalhe": r.get("detail", "")})
        rows.sort(key=lambda x: (x["status"] != "elegivel", x["account_name"], x["envios"], x["name"] or ""))
        el = [x for x in rows if x["status"] == "elegivel"]
        return {**{k: v for k, v in base.items() if k != "itens"}, "rows": rows,
                "resumo": {"elegiveis": len(el), "professional": sum(x["licenca"] == "Professional" for x in el),
                           "protegidos": sum(x["status"] == "protegido" for x in rows),
                           "erros": sum(x["status"] == "erro" for x in rows)}}
    finally:
        conn.close()

class SemUsoRequest(BaseModel):
    mode: str = "simular"            # simular | aplicar
    keys: list[str] = []             # "account_id:email" escolhidos na tela

@app.post("/docusign/sem-uso/aplicar")
def docusign_sem_uso_aplicar(req: SemUsoRequest, request: Request):
    if req.mode not in ("simular", "aplicar"):
        raise HTTPException(status_code=400, detail="Modo inválido.")
    if not req.keys:
        raise HTTPException(status_code=400, detail="Escolha pelo menos um usuário.")
    conn = get_db()
    try:
        # recalcula na hora: só age em quem AINDA está na regra (envios, perfil, data de entrada)
        base = _ds_sem_uso(conn)
        wanted = set(req.keys)
        itens = [it for it in base["itens"] if it["account_id"] + ":" + it["email"] in wanted]
        out = _ds_downgrade(conn, itens, req.mode, _actor(request), f"Sem uso em {base['periodo']} (< {base['limite']} envios)")
        out["ignorados"] = len(wanted) - len(itens)
        return out
    finally:
        conn.close()

@app.post("/alerts/docusign-sem-uso")
def alerts_docusign_sem_uso(force: bool = False):
    """Lembrete mensal no Google Chat: na 1ª execução de cada mês (roda no sync diário)."""
    ini, fim, periodo = _ds_periodo_anterior()
    conn = get_db()
    try:
        done = conn.execute("SELECT value FROM app_settings WHERE key='ds_sem_uso_aviso'").fetchone()
        if done and done["value"] == periodo and not force:
            return {"notified": False, "reason": f"já avisado para {periodo}"}
    finally:
        conn.close()
    webhook = os.getenv("GOOGLE_CHAT_WEBHOOK_URL")
    if not webhook:
        return {"notified": False, "reason": "GOOGLE_CHAT_WEBHOOK_URL não configurado"}
    lista = docusign_sem_uso()
    n, prof = lista["resumo"]["elegiveis"], lista["resumo"]["professional"]
    ok = True
    if n:
        link = os.getenv("PAINEL_URL", "http://54.85.24.144").rstrip("/") + "/sistemas/docusign"
        text = (f"*DocuSign · revisão mensal ({periodo})*\n{n} usuário(s) enviaram menos de {lista['limite']} envelopes"
                f" ({prof} com licença Professional). Revise e aplique Free + Viewer: {link}")
        try:
            ok = requests.post(webhook, json={"text": text}, timeout=15).status_code == 200
        except requests.RequestException:
            ok = False
    if ok:
        conn = get_db()
        try:
            conn.execute("""INSERT INTO app_settings (key, value, updated_by) VALUES ('ds_sem_uso_aviso', ?, 'sync')
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (periodo,))
            conn.commit()
        finally:
            conn.close()
    return {"notified": bool(n) and ok, "periodo": periodo, "elegiveis": n}


# ─── Licenças M365 por empresa (domínio do e-mail) ───────────────────────────
def _m365_empresas(conn) -> list:
    """Licenças PAGAS atribuídas a contas ATIVAS, agrupadas por empresa. A empresa vem do
    domínio do e-mail (company_domains.json); domínio do grupo = 'Grupo Comporte (corporativo)';
    domínio *.onmicrosoft.com de um tenant extra = o próprio tenant; fora do mapa = o domínio."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "company_domains.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    nomes = raw.get("nomes", {})
    dom_emp = {d.lower(): k for k, v in raw.get("empresas", {}).items() for d in v}
    grupo = {d.lower() for d in raw.get("grupo", [])}
    tenants = {t["id"]: t["nome"] for t in _named_tenants(conn)}
    paid = {(r["tenant"], r["friendly_name"]) for r in conn.execute("SELECT tenant, friendly_name, total FROM ms365_skus")
            if r["total"] and r["total"] < 10000 and _is_paid_m365(r["friendly_name"])}

    def empresa_de(dom, tenant):
        if dom in dom_emp:
            k = dom_emp[dom]
            return k, nomes.get(k) or k.title(), True
        if dom in grupo:
            return "grupo", "Grupo Comporte (corporativo)", True
        if dom.endswith(".onmicrosoft.com") and tenant != M365_PRIMARY:
            return "tenant:" + tenant, tenants.get(tenant, tenant), True
        return "dom:" + dom, dom, False

    rows = [(M365_PRIMARY, r) for r in conn.execute(
        "SELECT email, upn, licenses FROM ms365_users WHERE account_enabled=1 AND COALESCE(licenses,'')!=''")]
    rows += [(r["tenant"], r) for r in conn.execute(
        "SELECT tenant, email, upn, licenses FROM ms365_tenant_users WHERE account_enabled=1 AND COALESCE(licenses,'')!=''")]
    agg = {}
    for tenant, r in rows:
        lic = [l for l in (r["licenses"] or "").split(";") if (tenant, l) in paid]
        if not lic:
            continue
        dom = (r["email"] or "").rsplit("@", 1)[-1].lower()
        key, nome, mapeada = empresa_de(dom, tenant)
        e = agg.setdefault(key, {"id": key, "nome": nome, "mapeada": mapeada, "dominios": set(), "tenants": set(),
                                 "contas": 0, "licencas": 0, "skus": {}, "convidados": 0})
        e["dominios"].add(dom); e["tenants"].add(tenant)
        e["contas"] += 1; e["licencas"] += len(lic)
        if "#ext#" in (r["upn"] or "").lower():
            e["convidados"] += 1
        for l in lic:
            k = (tenant, l)
            e["skus"][k] = e["skus"].get(k, 0) + 1
    out = []
    for e in agg.values():
        out.append({**e, "dominios": sorted(e["dominios"]), "tenants": sorted(e["tenants"]),
                    "skus": sorted(({"tenant": t, "nome": n, "contas": c} for (t, n), c in e["skus"].items()),
                                   key=lambda x: -x["contas"])})
    return sorted(out, key=lambda x: (-x["licencas"], x["nome"]))

@app.get("/microsoft365/empresas")
def microsoft365_empresas():
    conn = get_db()
    try:
        return _m365_empresas(conn)
    finally:
        conn.close()

# ─── Saúde de licenças (card da Visão geral) ─────────────────────────────────
@app.get("/licenses/health")
def licenses_health():
    """Resumo por sistema. Só o DocuSign Professional tem alerta (contrato por assento);
    no M365 100% de uso é normal, então só mostramos uso/total das licenças PAGAS."""
    out = {"docusign": None, "m365": [], "m365_tenants": [], "google": None}
    try:
        st = docusign_status()
        ls = st.get("license_summary") or {}
        out["docusign"] = {"professional": ls.get("professional", 0), "seats": ls.get("included_seats"),
                           "free": ls.get("free", 0), "gaps": ls.get("gap_count", 0)}
    except Exception as e:
        print(f"[licenses/health] docusign: {e}")
    conn = get_db()
    try:
        tenants = _named_tenants(conn)
        nomes = {t["id"]: t["nome"] for t in tenants}
        rows = conn.execute("SELECT tenant, friendly_name, consumed, total, warning, suspended FROM ms365_skus").fetchall()
        # SKUs "ilimitados" (10 mil+) são gratuitos/automáticos da Microsoft
        paid = [{"tenant": r["tenant"], "tenant_nome": nomes.get(r["tenant"], r["tenant"]),
                 "name": r["friendly_name"], "consumed": r["consumed"], "total": r["total"],
                 "available": max(0, r["total"] - r["consumed"]), "warning": r["warning"] or 0,
                 "suspended": r["suspended"] or 0, "office": _is_office(r["friendly_name"])}
                for r in rows if r["total"] and r["total"] < 10000 and _is_paid_m365(r["friendly_name"])]
        ordem = {t["id"]: i for i, t in enumerate(tenants)}
        out["m365"] = sorted(paid, key=lambda x: (ordem.get(x["tenant"], 99), not x["office"], -x["total"]))
        for t in tenants:
            st = _m365_tenant_stats(conn, t)
            mine = [l for l in paid if l["tenant"] == t["id"]]
            out["m365_tenants"].append({"id": t["id"], "nome": t["nome"], "configured": t["configured"],
                                        "last_sync": st["last_sync"], "last_error": st["last_error"],
                                        "adquiridas": sum(l["total"] for l in mine),
                                        "atribuidas": sum(l["consumed"] for l in mine)})
        try:
            g = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM google_users GROUP BY status")}
            out["google"] = {"active": g.get("active", 0), "suspended": g.get("suspended", 0), "total": sum(g.values()),
                             "licencas": _google_licencas(conn)}
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    return out

# ─── Inventário de Licenças (artefato no claude.ai) ──────────────────────────
# Monta o snapshot no formato que o artefato "Inventário de Licenças" lê
# (inventario/atual + historico/<data>). Uma rotina diária busca este JSON e grava
# no banco do artefato. Acesso por token (INVENTARIO_TOKEN), sem o Basic Auth do
# painel: o nginx libera só este caminho.

_MESES_PT = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
             "setembro", "outubro", "novembro", "dezembro"]

def _check_inventario_token(request: Request):
    expected = os.getenv("INVENTARIO_TOKEN", "")
    got = request.headers.get("x-inventario-token") or request.query_params.get("token") or ""
    if not expected or not secrets.compare_digest(expected, got):
        raise HTTPException(status_code=401, detail="Token inválido.")

def _envios_mes_anterior(conn):
    """Envelopes do mês anterior por conta + top 5 remetentes. Pesado (API do DocuSign):
    calculado uma vez por mês e guardado em inventario_envios."""
    hoje = datetime.now()
    fim = hoje.replace(day=1) - timedelta(days=1)
    ini = fim.replace(day=1)
    periodo = f"{_MESES_PT[ini.month - 1]}/{ini.year}"
    conn.execute("CREATE TABLE IF NOT EXISTS inventario_envios (periodo TEXT PRIMARY KEY, dados TEXT, gerado_em TEXT DEFAULT CURRENT_TIMESTAMP)")
    row = conn.execute("SELECT dados FROM inventario_envios WHERE periodo=?", (periodo,)).fetchone()
    if row:
        return json.loads(row["dados"])
    cfg = get_config()
    token = get_jwt_token(cfg["integration_key"], cfg["user_id"], cfg["rsa_key_path"])
    accounts = [a for a in cfg["accounts"] if a.get("id")]
    with ThreadPoolExecutor(max_workers=max(1, len(accounts))) as pool:
        res = list(pool.map(lambda a: get_envelopes_count(a, token, ini.strftime("%Y-%m-%d"), fim.strftime("%Y-%m-%d")), accounts))
    unidades = []
    for a, r in zip(accounts, res):
        if r.get("error"):
            raise Exception(f"Envelopes {a['name']}: {r['error']}")
        unidades.append({"nome": a["name"], "total": r.get("total", 0),
                         "top_remetentes": [{"nome": u.get("name") or u.get("email"), "envelopes": u.get("count", 0)}
                                            for u in (r.get("users") or [])[:5]]})
    dados = {"periodo": periodo, "total": sum(u["total"] for u in unidades),
             "unidades": sorted(unidades, key=lambda u: -u["total"])}
    conn.execute("INSERT OR REPLACE INTO inventario_envios (periodo, dados) VALUES (?, ?)", (periodo, json.dumps(dados)))
    conn.commit()
    return dados

@app.get("/inventario/snapshot")
def inventario_snapshot(request: Request):
    _check_inventario_token(request)
    agora = datetime.now().astimezone().isoformat(timespec="seconds")
    health = licenses_health()
    st = docusign_status()
    conn = get_db()
    try:
        ds = health.get("docusign") or {}
        contas = [{"nome": a.get("account_name"), "ativos": a.get("active", 0), "pendentes": a.get("pending", 0), "total": a.get("total", 0)}
                  for a in (st.get("accounts") or [])]
        try:
            envios = _envios_mes_anterior(conn)
        except Exception as e:
            print(f"[inventario] envelopes: {e}")
            envios = None
        skus = [{"tenant": l["tenant"], "nome": l["name"], "usadas": l["consumed"], "total": l["total"],
                 "disponiveis": l["available"], "aviso": l["warning"], "suspensas": l["suspended"], "office": l["office"]}
                for l in health.get("m365") or []]
        m365_tenants = [{"id": t["id"], "nome": t["nome"], "sincronizado_em": t["last_sync"],
                         "erro": (t["last_error"] or "")[:200] or None, "configurado": t["configured"],
                         "adquiridas": t["adquiridas"], "atribuidas": t["atribuidas"]}
                        for t in health.get("m365_tenants") or []]
        plat = {r[0]: r[1] for r in conn.execute("SELECT platform, COUNT(*) FROM platform_users GROUP BY platform")}
        g = health.get("google") or {}
        outras = [{"id": "google", "nome": "Google Workspace", "contas": g.get("active", 0), "suspensas": g.get("suspended", 0),
                   "licencas": g.get("licencas") or []}]
        atl = None
        try:
            atl = _atl_resumo(conn) if atl_api.configurado() else None
        except Exception as e:
            print(f"[inventario] atlassian: {e}")
        if atl and atl["sincronizado_em"]:
            # Sob demanda: cobra por usuário ativo, sem total contratado.
            outras.append({"id": "jira", "nome": "Atlassian (Jira, Confluence...)", "contas": atl["ativos"],
                           "suspensas": atl["suspensos"], "sem_uso": atl["sem_uso"], "sem_uso_dias": atl["sem_uso_dias"],
                           "cobranca": "sob demanda",
                           "produtos": [{"nome": p["nome"], "ativos": p["ativos"], "sem_uso": p["sem_uso"]}
                                        for p in atl["produtos"] if p["key"] != "bitbucket"]})
        bb = (atl or {}).get("bitbucket") or {}
        if atl and atl["sincronizado_em"] and bb.get("membros"):
            # Bitbucket: membros do workspace; "pendentes" = suspensos na org que ainda acessam os repositórios.
            outras.append({"id": "bitbucket", "nome": "Bitbucket", "contas": bb["membros"],
                           "pendentes": bb["suspensos_na_org"], "fora_da_org": bb["fora_da_org"],
                           **({"sem_uso": bb["sem_uso"], "sem_uso_dias": atl["sem_uso_dias"]} if bb.get("uso_lido") else {})})
        for pid, nome in (("jira", "Jira"), ("bitbucket", "Bitbucket"), ("lucid", "Lucid")):
            if any(o["id"] == pid for o in outras):
                continue
            if plat.get(pid):
                outras.append({"id": pid, "nome": nome, "contas": plat[pid]})
        last_sync = conn.execute("SELECT synced_at FROM ms365_tenant_sync WHERE tenant=?", (M365_PRIMARY,)).fetchone()
        try:
            empresas = _m365_empresas(conn)
        except Exception as e:
            print(f"[inventario] empresas: {e}")
            empresas = []
    finally:
        conn.close()
    snap = {
        "schema_version": 3,
        "gerado_em": agora,
        "plataformas_sincronizadas_em": to_brt(last_sync[0]) if last_sync and last_sync[0] else agora,
        "sincronizacao": {"atualizado_em": agora, "intervalo_horas": 24, "status": "ok",
                          "origem": "servidor AccessGuard (rotina diária)"},
        "docusign": {"licencas": {"plano": "Professional", "total": ds.get("seats"), "usadas": ds.get("professional", 0)},
                     "gaps_licenca": ds.get("gaps", 0), "contas": contas, **({"envios": envios} if envios else {})},
        # skus: todos os tenants, cada um com "tenant". tenants: resumo por tenant (adquiridas x atribuídas)
        "m365": {"sku_principal": "Microsoft 365 Business Standard", "tenant_principal": M365_PRIMARY,
                 "limite_minimo": 1, "skus": skus, "tenants": m365_tenants, "empresas": empresas,
                 "sem_alerta": True},   # no M365 100% de uso é normal: o artefato não alerta
        "outras_plataformas": outras,
    }
    historico = {
        "data": datetime.now().strftime("%Y-%m-%d"),
        "docusign": {"usadas": ds.get("professional", 0), "total": ds.get("seats"), "gaps": ds.get("gaps", 0)},
        "m365": [{"tenant": s["tenant"], "nome": s["nome"], "usadas": s["usadas"], "total": s["total"]} for s in skus],
        "empresas": [{"id": e["id"], "licencas": e["licencas"], "contas": e["contas"]} for e in empresas],
        "outras": [{"id": o["id"], "contas": o["contas"],
                    **({"licencas": [{"nome": l["nome"], "atribuidas": l["atribuidas"], "total": l["total"]} for l in o["licencas"]]} if o.get("licencas") else {})}
                   for o in outras],
        **({"envelopes_total": envios["total"], "unidades": [{"nome": u["nome"], "total": u["total"]} for u in envios["unidades"]]} if envios else {}),
    }
    return {"atual": snap, "historico": historico}
