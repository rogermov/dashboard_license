"""Atlassian Cloud (Jira, Confluence, Jira Service Management...) — leitura via Admin API da organização.

Chave: admin.atlassian.com → Configurações da organização → Chaves de API, COM escopos
(read:accounts:admin, read:directories:admin, read:groups:admin): só lê, não altera nada.
.env: ATLASSIAN_ORG_ID e ATLASSIAN_API_KEY (a chave vale no máximo 1 ano: renovar antes de vencer).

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
        raise Exception(f"Atlassian negou {what} (403): a chave precisa dos escopos read:accounts:admin e read:directories:admin.")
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
