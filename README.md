# Painel de Licenças e Acessos

Painel para **controlar quem tem acesso a quê** nas ferramentas corporativas e **tirar acesso e licença de quem saiu da empresa**.

O painel cruza a lista de desligados do RH com as contas reais de cada sistema (Microsoft 365, Google Workspace, DocuSign, Jira/Confluence e Bitbucket). Ele mostra o que ainda está ativo, sugere o que remover e executa a remoção onde a API permite. Tudo fica registrado em histórico para auditoria.

> Nome técnico do projeto (contêineres e scripts): **AccessGuard**.

---

## Sumário

- [O que o painel faz](#o-que-o-painel-faz)
- [Arquitetura](#arquitetura)
- [Integrações](#integrações)
- [Requisitos de servidor](#requisitos-de-servidor)
- [Configuração](#configuração)
- [Rodando localmente](#rodando-localmente)
- [Testes](#testes)
- [Implantação e operação](#implantação-e-operação)
- [Segurança](#segurança)
- [Estrutura do repositório](#estrutura-do-repositório)
- [Limitações conhecidas](#limitações-conhecidas)

---

## O que o painel faz

### Offboarding (desligados)

O fluxo principal tem quatro etapas:

| Etapa | O que acontece |
| --- | --- |
| **1. Importar** | Importa a planilha de desligados do RH (Google Sheets ou arquivo). |
| **2. Revisar** | Revisa os casos incertos: contas achadas só pelo nome, cargo diferente do RH ou sinais de pessoa errada (homônimos). Cada caso é confirmado (**É a pessoa**) ou descartado (**Não é**). |
| **3. Remover** | Desativa as contas confirmadas em lote: suspende no Google, desativa no M365, rebaixa a licença no DocuSign e suspende na Atlassian. Toda ação pode ser desfeita, e o botão **Pessoa errada** desfaz o casamento e reativa a conta. |
| **4. Verificar** | Mostra alertas de contas que voltaram a ficar ativas, o histórico completo de ações e o relatório dos desligados para devolver ao RH. |

O motor de casamento ([backend/offboarding.py](backend/offboarding.py)) liga o desligado à conta nesta ordem de confiança:

1. matrícula;
2. e-mail;
3. nome completo, com checagem de domínio da empresa e de cargo.

Casamentos só por nome sempre passam por revisão humana.

O painel começa em **modo simulação**: ele mostra o que faria, mas não altera nada. As ações reais só acontecem com o **Modo real** ligado.

### Visão geral e licenças

- Licenças contratadas x atribuídas por sistema, com alerta no Google Chat quando o uso chega perto do limite.
- Contas sem uso para liberar licença.
- Avisos de movimentação de usuários (entradas e saídas).

### Sistemas

Há uma tela por integração, com a lista de contas, os filtros e a sincronização manual:

- **Microsoft 365:** um ou mais tenants.
- **Google Workspace:** contas, último login e tipos de licença.
- **DocuSign:** uma ou mais contas, com o tipo real de licença e o uso por envelopes.
- **Atlassian:**
  - Jira e Confluence: uso por produto e suspensão de quem não usa.
  - **Bitbucket:** atividade por commit e PR, separação entre membro e colaborador, e **remoção guiada**, com histórico de quem saiu, as permissões que tinha e o último commit e PR, como justificativa.

---

## Arquitetura

```text
                ┌─────────────────────── servidor (Docker Compose) ───────────────────────┐
 navegador ──▶  │  web (nginx)  ──auth_request──▶  api (FastAPI)                         │
                │  SPA React + proxy /api/          ├── SQLite (volume persistente)       │
                │                                   └── APIs externas ────────────────────┼──▶ M365 · Google · DocuSign · Atlassian
                └─────────────────────────────────────────────────────────────────────────┘
                       agendador: sync diário das integrações  ·  backup diário do banco
```

| Camada | Tecnologia |
| --- | --- |
| Backend | Python 3, FastAPI, Uvicorn, SQLite, pandas, requests, PyJWT |
| Frontend | React 18, Vite, Recharts, lucide-react (CSS próprio) |
| Proxy e autenticação | nginx (`auth_request` em `/auth/check`) |
| Empacotamento | Docker e Docker Compose |

A aplicação é **portável**: roda em qualquer servidor Linux com Docker, seja uma VM local, a nuvem (AWS, Azure, GCP) ou on-premises. O repositório traz um **exemplo de infraestrutura como código para AWS** em [infra/aws/](infra/aws/), com Terraform, backup em object storage e alerta de custo. Ele serve de referência e é opcional.

---

## Integrações

Cada integração é independente. Se as variáveis dela ficarem vazias no `.env`, ela fica desligada.

| Sistema | Como conecta | Permissões necessárias |
| --- | --- | --- |
| **Microsoft 365** | Microsoft Graph, app registrado no Entra ID (client credentials) | Leitura: `User.Read.All`, `Organization.Read.All`. Para desativar contas: `User.EnableDisableAccount.All` e `User.RevokeSessions.All` (permissões de aplicação, com consentimento de admin) |
| **Google Workspace** | Google Apps Script publicado como Web App ([google_apps_script.gs](google_apps_script.gs)), executado por um admin | Admin SDK (Directory) e, para troca de licença, Enterprise License Manager |
| **DocuSign** | eSignature API e Admin API, via JWT Grant | `signature impersonation` e, para ler licenças, `organization_read user_read account_read` |
| **Atlassian (Jira/Confluence)** | Organizations API | API key da organização com leitura e suspensão de usuários |
| **Bitbucket** | API 2.0 com API token com escopos | `read:workspace`, `read:user`, `read:repository`, `read:pullrequest` |
| **Google Chat** | Webhook de entrada | Nenhuma: só a URL do webhook |

Use sempre o **menor escopo** que atende ao que você vai ligar. Por exemplo, sem o modo real, as permissões de leitura bastam.

---

## Requisitos de servidor

A aplicação é leve: uso interno, poucos usuários simultâneos e um banco de dezenas de MB. O que pesa são os **picos durante a sincronização**, quando milhares de contas são lidas e cruzadas, e o **build das imagens Docker**, quando é feito no próprio servidor.

| Perfil | CPU | RAM | Disco | Observação |
| --- | --- | --- | --- | --- |
| Mínimo (testes) | 1–2 vCPU | 1 GB + **2 GB de swap** | 20 GB | Funciona, mas sem folga: picos de sync ou um build podem estourar a memória. |
| **Recomendado (produção)** | **2 vCPU** | **2 GB** (+ 1–2 GB de swap) | **20–30 GB SSD** | Folga para sync, build e atualizações do sistema. |
| Organizações grandes (dezenas de milhares de contas) | 2–4 vCPU | 4 GB | 30–50 GB | Sync mais pesado e histórico maior. |

Referências em nuvem para o perfil recomendado:

| Provedor | Instância |
| --- | --- |
| AWS | `t3.small` ou `t4g.small` |
| Azure | `B2s` |
| GCP | `e2-small` |

Para disco, conte com cerca de 2 GB para as imagens Docker e logs, e o resto para o sistema e as atualizações. O banco em si costuma ficar abaixo de 100 MB.

---

## Configuração

Copie o modelo e preencha só as integrações que for usar:

```bash
cp .env.example .env
```

O [.env.example](.env.example) explica cada variável. Os grupos são:

| Grupo | Variáveis |
| --- | --- |
| DocuSign | `DS_INTEGRATION_KEY`, `DS_USER_ID`, `DS_RSA_KEY_PATH`, `DS_ACCOUNT_ID_n`, `DS_ACCOUNT_NAME_n`, `DS_BASE_URI_n` |
| Microsoft 365 | `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_NAME`, `MS_EXTRA_TENANTS` (e `MS_<CHAVE>_*` por tenant extra) |
| Google | `GOOGLE_APPS_SCRIPT_URL`, `GOOGLE_APPS_SCRIPT_TOKEN`, `GOOGLE_TROCAR_LICENCA_AO_DESLIGAR`, `GOOGLE_LICENCA_DESLIGADO` |
| Atlassian | `ATLASSIAN_ORG_ID`, `ATLASSIAN_API_KEY`, `ATLASSIAN_SEM_USO_DIAS`, `ATLASSIAN_IGNORAR` |
| Bitbucket | `BITBUCKET_WORKSPACE`, `BITBUCKET_EMAIL`, `BITBUCKET_API_TOKEN` |
| Offboarding | `OFFBOARDING_ACTIONS_ENABLED` (modo real), `OFFBOARDING_PROTECTED_EMAILS` (contas que nunca são tocadas), `DOCUSIGN_PROTECT_GROUP`, `DOCUSIGN_SEM_USO_LIMITE` |
| Alertas | `GOOGLE_CHAT_WEBHOOK_URL`, `ALERT_THRESHOLD_PCT`, `ALERT_INCLUDE_M365` |
| Painel | `PAINEL_USUARIO`, `PAINEL_URL`, `PAINEL_COOKIE_SECURE`, `PAINEL_DB`, `CORS_ALLOW_ORIGINS`, `INVENTARIO_TOKEN` |

Dois arquivos ajustam o painel à sua organização:

- [backend/company_domains.json](backend/company_domains.json): empresa do RH → domínios de e-mail. Evita casar contas de empresas diferentes.
- [backend/google_licencas.json](backend/google_licencas.json): quantidade contratada de cada licença Google.

> **Nunca versione `.env`, chaves privadas (`secrets/`) nem `frontend/.htpasswd`.** Os três já estão no `.gitignore`.

---

## Rodando localmente

Requisitos: Docker e Docker Compose.

```bash
cp .env.example .env              # preencha o que for usar
docker compose up -d --build
docker exec -it accessguard-api python auth.py definir-senha   # senha do painel
```

- Painel: <http://localhost:3000>
- API: <http://localhost:8000> (documentação interativa em `/docs`)

O banco é criado e migrado sozinho na primeira subida.

Para desenvolver o frontend com recarga automática:

```bash
cd frontend && npm install && npm start
```

---

## Testes

Os testes cobrem o motor de casamento do offboarding (matrícula, e-mail, nome, domínio, cargo, sinais de pessoa errada e decisões manuais):

```bash
cd backend
pip install -r requirements.txt pytest
python -m pytest -q tests
```

---

## Implantação e operação

Em qualquer servidor com Docker:

```bash
docker compose -f docker-compose.aws.yml up -d --build   # perfil de produção (nginx na porta 80)
```

Rotinas recomendadas, que podem ser agendadas via cron ou pelo agendador do provedor:

| Rotina | Script de referência | O que faz |
| --- | --- | --- |
| Sync diário | [infra/aws/daily_sync.sh](infra/aws/daily_sync.sh) | Sincroniza todas as integrações. Depois checa limites de licença e movimentações e avisa no Google Chat. |
| Backup diário | [infra/aws/backup_to_s3.sh.tpl](infra/aws/backup_to_s3.sh.tpl) | Copia o banco SQLite para um armazenamento externo. O exemplo usa S3, mas pode ser adaptado. |

Os scripts chamam a API por dentro do contêiner, então não precisam da senha do painel.

Para AWS, [infra/aws/](infra/aws/) traz o exemplo completo em Terraform, com instância, IP fixo, backup, horário de funcionamento e alerta de custo.

---

## Segurança

**O que já vem pronto:**

- **Login:** a senha fica guardada como hash PBKDF2-SHA256 com 600 mil iterações. A sessão vive num cookie HttpOnly e SameSite=Strict e expira com 8 h sem uso ou 12 h no total. Depois de 5 erros em 15 min, o login trava por 15 min. Detalhes em [backend/auth.py](backend/auth.py).
- **Toda chamada `/api/` passa pelo nginx**, que valida a sessão antes.
- **Modo simulação por padrão:** nada é alterado nos sistemas sem `OFFBOARDING_ACTIONS_ENABLED=true` e o Modo real ligado na tela.
- **Contas protegidas** (`OFFBOARDING_PROTECTED_EMAILS`) nunca são desativadas.
- **Atlassian:** o painel só suspende contas, nunca remove.
- **Auditoria:** toda ação fica registrada, com quem fez, quando, o resultado e como desfazer.

**Recomendado para produção:**

- **HTTPS obrigatório.** Use um domínio e um certificado (por exemplo, Let's Encrypt no nginx, ou um balanceador ou proxy com TLS) e ligue `PAINEL_COOKIE_SECURE=true`. Sem HTTPS, a senha e o cookie de sessão trafegam abertos na rede.
- **Restrinja quem alcança o painel:** VPN, lista de IPs liberados no firewall ou security group, ou acesso via proxy corporativo. O painel guarda credenciais com poder de desativar contas da empresa inteira.
- **Proteja os segredos:** deixe o `.env` legível só pelo usuário do serviço ou use o gerenciador de segredos do provedor. Faça rotação periódica dos tokens e das chaves.
- **Mantenha atualizado:** atualizações do sistema operacional e das imagens base.
- **Teste a restauração dos backups**, e não só a criação deles.

---

## Estrutura do repositório

```text
├── backend/
│   ├── main.py                    # API: rotas, sync das integrações, offboarding, alertas
│   ├── offboarding.py             # motor de casamento RH x contas (testado)
│   ├── auth.py                    # login e sessão
│   ├── graph_integration.py       # Microsoft 365 (Graph)
│   ├── docusign_integration.py    # DocuSign (eSignature + Admin API)
│   ├── atlassian_integration.py   # Atlassian e Bitbucket
│   └── tests/
├── frontend/
│   ├── src/pages/                 # Dashboard, Licenças, Sistemas, Login
│   ├── src/pages/offboarding/     # Importar, Revisar, Remover, Verificar
│   ├── src/components/            # componentes de interface e modais
│   └── nginx.conf                 # proxy + auth_request
├── infra/aws/                     # exemplo de infraestrutura (Terraform) e scripts de operação
├── google_apps_script.gs          # Web App do Google Workspace
├── docker-compose.yml             # ambiente local
└── docker-compose.aws.yml         # perfil de produção
```

---

## Limitações conhecidas

- **Bitbucket:** a API não remove membros do workspace, então a remoção é manual (guiada pelo painel). Quem tem permissão direta em repositório precisa ser removido também em cada repositório. O último commit só é encontrado quando o e-mail do commit está ligado à conta.
- **Microsoft 365 com AD local:** conta sincronizada do Active Directory é reativada pelo Entra Connect. Ela precisa ser desativada no AD; o painel gera um script PowerShell para isso.
- **Google:** a leitura depende do Apps Script publicado por um admin.
- **Acesso:** hoje há um único usuário de login. Usuários individuais e perfis de acesso estão no radar.
