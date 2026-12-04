"""Atlassian Cloud (Jira, Confluence, Jira Service Management...) — leitura via Admin API da organização.

Chave: admin.atlassian.com → Configurações da organização → Chaves de API, SEM escopos
("acesso a tudo"). Precisa ser sem escopo porque a Atlassian ainda não libera suspender/restaurar
para chaves com escopo (jira.atlassian.com/browse/ID-9217). O painel só lê e suspende/restaura acesso.
.env: ATLASSIAN_ORG_ID e ATLASSIAN_API_KEY (a chave vale no máximo 1 ano: renovar antes de vencer).

Suspender = tirar o acesso da pessoa a todos os produtos da organização (deixa de ser cobrada).
Não apaga a conta nem o histórico; restaurar devolve o acesso que ela tinha.

Fonte: POST /admin/v2/orgs/{org}/directories/{dir}/users/search com expand=productAccess, que traz
cada pessoa da organização, o status dela (ativa/suspensa) e, por produto, a data do último uso.
(O GET /v1/orgs/{org}/users só lista contas de domínio verificado — aqui vem vazio.)
"""
import os
import requests

API = "https://api.atlassian.com/admin"
TIMEOUT = 60

# key do produto na API -> nome mostrado no painel
PRODUTOS = {
    "jira-software": "Jira",
    "jira-servicedesk": "Jira Service Management",
    "jira-core": "Jira Work Management",
    "confluence": "Confluence",
    "jira-product-discovery": "Jira Product Discovery",
    "jira-customer-service": "Customer Service Management",
    "statuspage": "Statuspage",
    "assets": "Assets",
    "compass": "Compass",
    "bitbucket": "Bitbucket",
}


def nome_produto(key: str) -> str:
    return PRODUTOS.get(key, key)


def get_config() -> dict:
    return {"org_id": os.getenv("ATLASSIAN_ORG_ID", "").strip(), "api_key": os.getenv("ATLASSIAN_API_KEY", "").strip()}


def configurado() -> bool:
    c = get_config()
    return bool(c["org_id"] and c["api_key"])


def _headers(key):
    return {"Authorization": f"Bearer {key}", "Accept": "application/json", "Content-Type": "application/json"}


def _check(r, what):
    if r.status_code == 401:
        raise Exception("Atlassian recusou a chave (401): ela venceu ou foi revogada? Gere outra em admin.atlassian.com → Chaves de API.")
    if r.status_code == 403:
        raise Exception(f"Atlassian negou {what} (403): use uma chave SEM escopo (admin.atlassian.com → Chaves de API).")
    r.raise_for_status()


def get_directories(cfg) -> list:
    r = requests.get(f"{API}/v2/orgs/{cfg['org_id']}/directories", headers=_headers(cfg["api_key"]), timeout=TIMEOUT)
    _check(r, "a lista de diretórios")
    return r.json().get("data") or []


def get_users(cfg=None) -> list:
    """Todas as pessoas de todos os diretórios da organização, com o acesso a cada produto.
    Devolve [{account_id, email, name, status, membership, account_type, added_to_org,
              products: [{key, nome, last_active}]}]."""
    cfg = cfg or get_config()
    out, vistos = [], set()
    for d in get_directories(cfg):
        url = f"{API}/v2/orgs/{cfg['org_id']}/directories/{d['directoryId']}/users/search"
        cursor, pages = None, 0
        while True:
            body = {"limit": 100, "expand": ["productAccess"]}
            if cursor:
                body["cursor"] = cursor
            r = requests.post(url, headers=_headers(cfg["api_key"]), json=body, timeout=TIMEOUT)
            _check(r, "a lista de usuários")
            j = r.json()
            for u in j.get("data") or []:
                aid = u.get("accountId")
                if not aid or aid in vistos:
                    continue
                vistos.add(aid)
                out.append({
                    "account_id": aid,
                    "directory_id": d["directoryId"],
                    "email": (u.get("email") or "").strip().lower(),
                    "name": u.get("name") or u.get("nickname") or "",
                    "status": u.get("status") or "",                 # active | suspended | deactivated
                    "membership": u.get("membershipStatus") or "",   # active | suspended
                    "account_type": u.get("accountType") or "",
                    "added_to_org": u.get("addedToOrg") or "",
                    "products": [{"key": p.get("key"), "nome": nome_produto(p.get("key")),
                                  "last_active": p.get("lastActiveTimestamp")}
                                 for p in (u.get("productAccess") or []) if p.get("key")],
                })
            cursor = (j.get("links") or {}).get("next")
            pages += 1
            if not cursor or pages > 500:   # trava de segurança: 50 mil pessoas
                break
    return out


# ─── Bitbucket Cloud (workspace) ─────────────────────────────────────────────
# O workspace do Bitbucket não aparece no productAccess da organização: lemos os membros
# direto da API do Bitbucket com um API token COM escopos (id.atlassian.com → Segurança →
# "Criar token de API com escopos" → app Bitbucket → read:workspace:bitbucket e
# read:user:bitbucket). Autenticação: Basic com o e-mail da conta Atlassian + o token.
# A API não devolve e-mail nem último uso: o e-mail vem cruzando o account_id com a organização.
BB_API = "https://api.bitbucket.org/2.0"


def bitbucket_config() -> dict:
    return {"workspace": os.getenv("BITBUCKET_WORKSPACE", "").strip(), "email": os.getenv("BITBUCKET_EMAIL", "").strip(),
            "token": os.getenv("BITBUCKET_API_TOKEN", "").strip()}


def bitbucket_configurado() -> bool:
    c = bitbucket_config()
    return bool(c["workspace"] and c["email"] and c["token"])


def get_bitbucket_members(cfg=None) -> list:
    """[{account_id, uuid, name, nickname}] de todos os membros do workspace."""
    cfg = cfg or bitbucket_config()
    url, out, pages = f"{BB_API}/workspaces/{cfg['workspace']}/members?pagelen=100", [], 0
    while url and pages < 200:
        r = requests.get(url, auth=(cfg["email"], cfg["token"]), headers={"Accept": "application/json"}, timeout=TIMEOUT)
        if r.status_code == 401:
            raise Exception("Bitbucket recusou o token (401): confira BITBUCKET_EMAIL (e-mail da conta Atlassian) e se o token venceu.")
        if r.status_code == 403:
            raise Exception("Bitbucket negou a lista de membros (403): o token precisa do escopo read:workspace:bitbucket.")
        if r.status_code == 404:
            raise Exception(f"Workspace '{cfg['workspace']}' não encontrado no Bitbucket.")
        r.raise_for_status()
        j = r.json()
        for m in j.get("values") or []:
            u = m.get("user") or {}
            out.append({"account_id": u.get("account_id"), "uuid": u.get("uuid"),
                        "name": u.get("display_name") or u.get("nickname") or "", "nickname": u.get("nickname") or ""})
        url, pages = j.get("next"), pages + 1
    return out


def _acesso(acao, directory_id, account_id, cfg=None):
    cfg = cfg or get_config()
    r = requests.post(f"{API}/v2/orgs/{cfg['org_id']}/directories/{directory_id}/users/{account_id}/{acao}",
                      headers=_headers(cfg["api_key"]), timeout=TIMEOUT)
    _check(r, "suspender" if acao == "suspend" else "restaurar")


def suspender(directory_id, account_id, cfg=None):
    """Tira o acesso à organização (todos os produtos). Repetir em quem já está suspenso não muda nada."""
    _acesso("suspend", directory_id, account_id, cfg)


def restaurar(directory_id, account_id, cfg=None):
    _acesso("restore", directory_id, account_id, cfg)
