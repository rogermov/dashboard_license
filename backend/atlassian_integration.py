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


# ─── Bitbucket: último uso (commits e pull requests) e acesso direto ────────
# A API não informa login. "Uso" = commit, pull request aberto ou participação (revisão/aprovação)
# nos últimos `dias`. Só varre repositórios atualizados na janela (os parados custam 1 chamada no total).
# Escopos (leitura): read:repository:bitbucket e read:pullrequest:bitbucket.
import re as _re
from datetime import datetime as _dt, timedelta as _td


def _bb_get(sess, url):
    r = sess.get(url if url.startswith("http") else BB_API + url, timeout=TIMEOUT)
    if r.status_code == 403:
        raise Exception("Bitbucket negou a leitura de repositórios (403): o token precisa de read:repository:bitbucket e read:pullrequest:bitbucket.")
    r.raise_for_status()
    return r.json()


def get_bitbucket_atividade(dias: int, cfg=None) -> dict:
    """{"conta": {account_id: iso}, "email": {email: iso}, "nome": {nome: iso}, "repos": n_varridos, "janela": dias}
    com a data mais recente de uso de cada pessoa dentro da janela."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    sess.headers["Accept"] = "application/json"
    lim = (_dt.utcnow() - _td(days=dias)).strftime("%Y-%m-%dT%H:%M:%S")
    out = {"conta": {}, "email": {}, "nome": {}, "repos": 0, "janela": dias}

    def marca(tipo, chave, quando):
        if chave and quando and quando[:19] >= lim and quando > out[tipo].get(chave, ""):
            out[tipo][chave] = quando

    repos, url = [], f"/repositories/{cfg['workspace']}?pagelen=100&fields=next,values.slug,values.updated_on"
    while url:
        j = _bb_get(sess, url)
        repos += j.get("values") or []
        url = j.get("next")
    for rp in repos:
        if (rp.get("updated_on") or "")[:19] < lim:
            continue
        out["repos"] += 1
        base = f"/repositories/{cfg['workspace']}/{rp['slug']}"
        url = base + "/commits?pagelen=100&fields=next,values.date,values.author.raw,values.author.user.account_id"
        while url:
            j, fim = _bb_get(sess, url), False
            for c in j.get("values") or []:
                if (c.get("date") or "")[:19] < lim:
                    fim = True
                    break
                a = c.get("author") or {}
                marca("conta", (a.get("user") or {}).get("account_id"), c["date"])
                m = _re.match(r"\s*(.*?)\s*<([^>]+)>", a.get("raw") or "")
                if m:
                    marca("email", m.group(2).strip().lower(), c["date"])
                    marca("nome", m.group(1).strip().lower(), c["date"])
            url = None if fim else j.get("next")
        url = (base + f'/pullrequests?state=OPEN&state=MERGED&state=DECLINED&state=SUPERSEDED&pagelen=50&q=updated_on>="{lim}"'
               "&fields=next,values.created_on,values.author.account_id,values.participants.user.account_id,values.participants.participated_on")
        while url:
            j = _bb_get(sess, url)
            for p in j.get("values") or []:
                marca("conta", (p.get("author") or {}).get("account_id"), p.get("created_on"))
                for pa in p.get("participants") or []:
                    marca("conta", (pa.get("user") or {}).get("account_id"), pa.get("participated_on"))
            url = j.get("next")
    return out


def get_bitbucket_acesso_direto(account_id: str, cfg=None) -> list:
    """Repositórios em que a pessoa tem permissão DIRETA (não por grupo). É o que costuma impedir
    a remoção do workspace: o 'Remover' parece funcionar, mas a pessoa continua membro."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    out, url = [], (f'/workspaces/{cfg["workspace"]}/permissions/repositories?pagelen=100&q=user.account_id="{account_id}"'
                    "&fields=next,values.repository.name,values.permission")
    while url:
        j = _bb_get(sess, url)
        out += [{"repo": (v.get("repository") or {}).get("name"), "permissao": v.get("permission")} for v in j.get("values") or []]
        url = j.get("next")
    return out
