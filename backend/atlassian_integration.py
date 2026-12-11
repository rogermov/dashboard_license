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
    import time
    for tentativa in range(3):
        r = sess.get(url if url.startswith("http") else BB_API + url, timeout=TIMEOUT)
        if r.status_code != 429:
            break
        # Limite de requisições por hora do token: espera um pouco (pico curto); se persistir, o sync usa a última leitura boa.
        time.sleep(min(int(r.headers.get("Retry-After") or 20), 60))
    if r.status_code == 429:
        raise Exception("Bitbucket limitou as requisições (429): limite por hora do token atingido; tente o sync mais tarde.")
    if r.status_code == 403:
        raise Exception("Bitbucket negou a leitura de repositórios (403): o token precisa de read:repository:bitbucket e read:pullrequest:bitbucket.")
    r.raise_for_status()
    return r.json()


def get_bitbucket_atividade(dias: int, cfg=None) -> dict:
    """Eventos de cada pessoa nos últimos `dias`, por chave (account_id, "email:..." do commit, "nome:..."):
    {"chaves": {chave: {id_evento: (iso, tipo, repo)}}, "repos": n_varridos, "janela": dias}.
    tipo: commit | pr (abriu PR) | revisao (comentou/revisou) | aprovacao. Um commit entra em todas as chaves
    que ele tem (conta, e-mail e nome); quem junta as chaves de uma pessoa usa resumir_atividade(), que não
    conta o mesmo evento duas vezes."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    sess.headers["Accept"] = "application/json"
    lim = (_dt.utcnow() - _td(days=dias)).strftime("%Y-%m-%dT%H:%M:%S")
    out = {"chaves": {}, "repos": 0, "janela": dias, "emails": {}}   # emails: account_id -> e-mail visto no commit mais recente
    def marca(chaves, evid, quando, tipo, repo):
        if not quando or quando[:19] < lim:
            return
        for ch in chaves:
            if ch:
                out["chaves"].setdefault(ch, {})[evid] = (quando, tipo, repo)

    repos, url = [], f"/repositories/{cfg['workspace']}?pagelen=100&fields=next,values.slug,values.updated_on"
    while url:
        j = _bb_get(sess, url)
        repos += j.get("values") or []
        url = j.get("next")
    for rp in repos:
        if (rp.get("updated_on") or "")[:19] < lim:
            continue
        out["repos"] += 1
        slug = rp["slug"]
        base = f"/repositories/{cfg['workspace']}/{slug}"
        url = base + "/commits?pagelen=100&fields=next,values.hash,values.date,values.author.raw,values.author.user.account_id"
        while url:
            j, fim = _bb_get(sess, url), False
            for c in j.get("values") or []:
                if (c.get("date") or "")[:19] < lim:
                    fim = True
                    break
                a = c.get("author") or {}
                aid = (a.get("user") or {}).get("account_id")
                m = _re.match(r"\s*(.*?)\s*<([^>]+)>", a.get("raw") or "")
                marca([aid, m and "email:" + m.group(2).strip().lower(), m and "nome:" + m.group(1).strip().lower()],
                      "c:" + (c.get("hash") or ""), c["date"], "commit", slug)
                em = m and m.group(2).strip().lower()
                if aid and em and "@" in em and "noreply" not in em and c["date"] > out["emails"].get(aid, ("",))[0]:
                    out["emails"][aid] = (c["date"], em)
            url = None if fim else j.get("next")
        url = (base + f'/pullrequests?state=OPEN&state=MERGED&state=DECLINED&state=SUPERSEDED&pagelen=50&q=updated_on>="{lim}"'
               "&fields=next,values.id,values.created_on,values.author.account_id,values.participants.user.account_id,"
               "values.participants.participated_on,values.participants.approved")
        while url:
            j = _bb_get(sess, url)
            for p in j.get("values") or []:
                autor, pid = (p.get("author") or {}).get("account_id"), f"{slug}#{p.get('id')}"
                marca([autor], "p:" + pid, p.get("created_on"), "pr", slug)
                for pa in p.get("participants") or []:
                    quem = (pa.get("user") or {}).get("account_id")
                    if quem and quem != autor:
                        marca([quem], f"r:{pid}:{quem}", pa.get("participated_on"), "aprovacao" if pa.get("approved") else "revisao", slug)
            url = j.get("next")
    return out


def get_bitbucket_ultimo_pr(account_id: str, cfg=None):
    """Último PR aberto pela pessoa em todo o workspace (qualquer data) -> (iso, "pr", repo) ou None. 1 requisição."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    j = _bb_get(sess, f"/workspaces/{cfg['workspace']}/pullrequests/{account_id}?state=OPEN&state=MERGED&state=DECLINED"
                      "&state=SUPERSEDED&pagelen=1&sort=-created_on&fields=values.created_on,values.destination.repository.slug")
    v = (j.get("values") or [None])[0]
    return (v["created_on"], "pr", ((v.get("destination") or {}).get("repository") or {}).get("slug")) if v else None


def get_bitbucket_ultimo_pr_detalhe(account_id: str, cfg=None):
    """Último PR aberto pela pessoa no workspace (qualquer data), com número, título, estado e link -> dict ou None."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    j = _bb_get(sess, f"/workspaces/{cfg['workspace']}/pullrequests/{account_id}?state=OPEN&state=MERGED&state=DECLINED"
                      "&state=SUPERSEDED&pagelen=1&sort=-created_on&fields=values.id,values.title,values.state,values.created_on,"
                      "values.updated_on,values.destination.repository.slug,values.links.html.href")
    v = (j.get("values") or [None])[0]
    if not v:
        return None
    return {"quando": v.get("created_on"), "atualizado": v.get("updated_on"), "id": v.get("id"), "titulo": (v.get("title") or "")[:200],
            "estado": v.get("state"), "repo": ((v.get("destination") or {}).get("repository") or {}).get("slug"),
            "link": ((v.get("links") or {}).get("html") or {}).get("href")}


def get_bitbucket_historico(procurar: dict, max_paginas: int = 3, max_req: int = 400, cfg=None, detalhes=None) -> dict:
    """Último commit de cada pessoa em `procurar` ({account_id: [chaves]}, chaves como em get_bitbucket_atividade),
    sem limite de data. Percorre os repositórios do mais recente para o mais antigo e para quando a data achada de
    cada pessoa já é mais nova que o próximo repositório (nada depois pode ser mais recente). Lê no máximo
    `max_paginas` páginas de 100 commits por repositório e `max_req` requisições no total; se o Bitbucket limitar
    (429), devolve o que achou. -> ({account_id: (iso, "commit", repo)}, completo)
    `detalhes` (dict opcional) recebe {account_id: {hash, mensagem, link}} do commit achado."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    sess.headers["Accept"] = "application/json"
    dono = {ch: aid for aid, chs in procurar.items() for ch in chs if ch}
    achado, faltam, req, completo = {}, set(procurar), 0, False
    try:
        repos, url = [], f"/repositories/{cfg['workspace']}?pagelen=100&fields=next,values.slug,values.updated_on"
        while url:
            j = _bb_get(sess, url); req += 1
            repos += j.get("values") or []
            url = j.get("next")
        repos.sort(key=lambda r: r.get("updated_on") or "", reverse=True)
        for i, rp in enumerate(repos):
            if not faltam or req >= max_req:
                break
            url, pag = (f"/repositories/{cfg['workspace']}/{rp['slug']}/commits?pagelen=100"
                        "&fields=next,values.date,values.hash,values.message,values.author.raw,values.author.user.account_id"), 0
            while url and pag < max_paginas and req < max_req:
                j = _bb_get(sess, url); req += 1; pag += 1
                for c in j.get("values") or []:
                    a = c.get("author") or {}
                    m = _re.match(r"\s*(.*?)\s*<([^>]+)>", a.get("raw") or "")
                    for ch in ((a.get("user") or {}).get("account_id"), m and "email:" + m.group(2).strip().lower(),
                               m and "nome:" + m.group(1).strip().lower()):
                        aid = dono.get(ch) if ch else None
                        if aid and c.get("date") and c["date"] > achado.get(aid, ("",))[0]:
                            achado[aid] = (c["date"], "commit", rp["slug"])
                            if detalhes is not None:
                                detalhes[aid] = {"hash": (c.get("hash") or "")[:40], "mensagem": (c.get("message") or "").strip().split("\n")[0][:200],
                                                 "link": f"https://bitbucket.org/{cfg['workspace']}/{rp['slug']}/commits/{c.get('hash') or ''}"}
                url = j.get("next")
            prox = (repos[i + 1].get("updated_on") or "") if i + 1 < len(repos) else ""
            faltam = {aid for aid in faltam if aid not in achado or achado[aid][0] < prox}
        completo = req < max_req
    except Exception as e:
        print(f"[bitbucket] histórico parcial ({req} requisições): {e}")
    return achado, completo


def resumir_atividade(atv: dict, chaves: list):
    """Junta os eventos das chaves de uma pessoa (sem repetir) -> (ultimo_iso, {"tipo","repo"}, contagem) ou (None, None, zeros)."""
    ev = {}
    for ch in chaves:
        ev.update(atv["chaves"].get(ch) or {})
    cont = {"commits": 0, "prs": 0, "revisoes": 0, "aprovacoes": 0}
    nome = {"commit": "commits", "pr": "prs", "revisao": "revisoes", "aprovacao": "aprovacoes"}
    for quando, tipo, repo in ev.values():
        cont[nome[tipo]] += 1
    if not ev:
        return None, None, cont
    quando, tipo, repo = max(ev.values(), key=lambda e: e[0])
    return quando, {"tipo": tipo, "repo": repo}, cont


def get_bitbucket_acesso_direto(account_id: str, cfg=None) -> list:
    """Repositórios em que a pessoa tem permissão DIRETA (não por grupo). É o que costuma impedir
    a remoção do workspace: o 'Remover' parece funcionar, mas a pessoa continua membro."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    out, url = [], (f'/workspaces/{cfg["workspace"]}/permissions/repositories?pagelen=100&q=user.account_id="{account_id}"'
                    "&fields=next,values.repository.name,values.repository.full_name,values.permission")
    while url:
        j = _bb_get(sess, url)
        out += [{"repo": (v.get("repository") or {}).get("name"), "full_name": (v.get("repository") or {}).get("full_name"),
                 "permissao": v.get("permission")} for v in j.get("values") or []]
        url = j.get("next")
    return out


def get_bitbucket_papeis(cfg=None) -> dict:
    """{account_id: 'owner'|'member'|'collaborator'}. Colaborador = NÃO é membro do workspace, só tem
    permissão dada direto em repositório(s): some do User directory, mas continua com acesso."""
    cfg = cfg or bitbucket_config()
    sess = requests.Session()
    sess.auth = (cfg["email"], cfg["token"])
    out, url = {}, f'/workspaces/{cfg["workspace"]}/permissions?pagelen=100&fields=next,values.permission,values.user.account_id'
    while url:
        j = _bb_get(sess, url)
        for v in j.get("values") or []:
            aid = (v.get("user") or {}).get("account_id")
            if aid:
                out[aid] = v.get("permission")
        url = j.get("next")
    return out
