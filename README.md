# Painel de Licenças e Acessos

Painel interno do Grupo Comporte para **controlar quem tem acesso a quê** nas ferramentas corporativas e **tirar acesso e licença de quem saiu da empresa**.

O painel cruza a lista de desligados do RH com as contas reais de cada sistema (Microsoft 365, Google Workspace, DocuSign, Jira/Confluence e Bitbucket). Ele mostra o que ainda está ativo, sugere o que remover e executa a remoção onde a API permite. Tudo fica registrado em histórico para auditoria.

> Nome técnico do projeto (contêineres, Terraform, buckets): **AccessGuard**.

---

## Sumário

- [O que o painel faz](#o-que-o-painel-faz)
- [Arquitetura](#arquitetura)
- [Integrações](#integrações)
- [Configuração](#configuração)
- [Rodando localmente](#rodando-localmente)
- [Testes](#testes)
- [Deploy e operação](#deploy-e-operação)
- [Segurança](#segurança)
- [Estrutura do repositório](#estrutura-do-repositório)
- [Limitações conhecidas](#limitações-conhecidas)

---

## O que o painel faz

### Offboarding (desligados)

O fluxo principal tem quatro etapas:

| Etapa | O que acontece |
|---|---|
| **1. Importar** | Importa a planilha de desligados do RH (Google Sheets ou arquivo). |
| **2. Revisar** | Revisa os casos incertos: contas achadas só pelo nome, cargo diferente do RH ou sinais de pessoa errada (homônimos). Cada caso é confirmado (**É a pessoa**) ou descartado (**Não é**). |
| **3. Remover** | Desativa as contas confirmadas em lote: suspende no Google, desativa no M365, rebaixa a licença no DocuSign e suspende na Atlassian. Toda ação pode ser desfeita, e o botão **Pessoa errada** desfaz o casamento e reativa a conta. |
| **4. Verificar** | Mostra alertas de contas que voltaram a ficar ativas (por exemplo, AD local reativando pelo Entra Connect ou reativação manual no Google Admin). Também tem o histórico completo de ações e o relatório dos desligados para devolver ao RH. |

O motor de casamento ([backend/offboarding.py](backend/offboarding.py)) liga o desligado à conta nesta ordem de confiança:

1. matrícula;
2. e-mail;
3. nome completo, com checagem de domínio da empresa e de cargo.

Casamentos só por nome sempre passam por revisão humana.

O painel começa em **modo simulação**: ele mostra o que faria, mas não altera nada. As ações reais só acontecem com o **Modo real** ligado.

### Visão geral e licenças

- Licenças contratadas x atribuídas por sistema, com alertas no Google Chat quando o uso chega perto do limite.
- Contas sem uso (DocuSign, Atlassian, Bitbucket) para liberar licença.
- Movimentações de usuários (entradas e saídas) avisadas no Google Chat.

### Sistemas

Há uma tela por integração, com a lista de contas, os filtros e a sincronização manual:

- **Microsoft 365:** vários tenants. O principal é usado no offboarding; os outros são só leitura.
- **Google Workspace:** contas, último login e tipos de licença.
- **DocuSign:** quatro contas, com o tipo real de licença lido pela Admin API e o uso por envelopes.
- **Atlassian:**
  - Jira e Confluence: uso por produto e suspensão de quem não usa.
  - **Bitbucket:** atividade por commit e PR, separação entre membro e colaborador, e **remoção guiada**. A API não remove membros, então o painel guia a remoção manual e confirma no sync seguinte.
  - O **histórico dos removidos** guarda as permissões que a pessoa tinha e o último commit e PR dela, como justificativa.

---

## Arquitetura

```
                 ┌──────────────────────────── EC2 (Docker Compose) ───────────────────────────┐
 navegador ──▶   │  accessguard-web (nginx)  ──auth_request──▶  accessguard-api (FastAPI)     │
                 │   SPA React + proxy /api/                    │                             │
                 │                                              ├── SQLite (/data, volume)   │
                 │                                              └── APIs externas ────────────┼──▶ M365 / Google / DocuSign / Atlassian / Bitbucket
                 └──────────────────────────────────────────────────────────────────────────────┘
                        cron: sync diário das integrações  ·  backup diário do SQLite ▶ S3
```

| Camada | Tecnologia |
|---|---|
| Backend | Python 3, FastAPI, Uvicorn, SQLite, pandas, requests, PyJWT |
| Frontend | React 18, Vite, Recharts, lucide-react (CSS próprio, sem framework) |
| Proxy e autenticação | nginx (`auth_request` em `/auth/check`) |
| Infra | AWS EC2 + Elastic IP + S3 (backup) + Budgets/SNS, via Terraform ([infra/aws/](infra/aws/)) |

---

## Integrações

Cada integração é independente. Se as variáveis dela ficarem vazias no `.env`, ela fica desligada.

| Sistema | Como conecta | Permissões necessárias |
|---|---|---|
| **Microsoft 365** | Microsoft Graph, app registrado no Entra ID (client credentials) | Leitura: `User.Read.All`, `Organization.Read.All`. Para desativar contas: `User.EnableDisableAccount.All` e `User.RevokeSessions.All` (permissões de aplicação, com consentimento de admin) |
| **Google Workspace** | Google Apps Script publicado como Web App ([google_apps_script.gs](google_apps_script.gs)), executado por um admin | Admin SDK (Directory) e, para troca de licença, Enterprise License Manager |
| **DocuSign** | eSignature API e Admin API, via JWT Grant | Consentimento JWT do usuário admin; escopos `signature impersonation` e, para licenças, `organization_read user_read account_read` |
| **Atlassian (Jira/Confluence)** | Organizations API (admin.atlassian.com) | API key da organização com permissão de leitura e de suspensão de usuários |
| **Bitbucket** | API 2.0 com API token com escopos (Basic: e-mail + token) | `read:workspace`, `read:user`, `read:repository`, `read:pullrequest` |
| **Google Chat** | Webhook de entrada | Nenhuma: só a URL do webhook |

---

## Configuração

Copie o modelo e preencha só as integrações que for usar:

```bash
cp .env.example .env
```

O [.env.example](.env.example) explica cada variável. Os grupos são:

| Grupo | Variáveis |
|---|---|
| DocuSign | `DS_INTEGRATION_KEY`, `DS_USER_ID`, `DS_RSA_KEY_PATH`, `DS_ACCOUNT_ID_n`, `DS_ACCOUNT_NAME_n`, `DS_BASE_URI_n` (n = 1..4) |
| Microsoft 365 | `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_NAME`, `MS_EXTRA_TENANTS` (e `MS_<CHAVE>_*` por tenant extra) |
| Google | `GOOGLE_APPS_SCRIPT_URL`, `GOOGLE_APPS_SCRIPT_TOKEN`, `GOOGLE_TROCAR_LICENCA_AO_DESLIGAR`, `GOOGLE_LICENCA_DESLIGADO` |
| Atlassian | `ATLASSIAN_ORG_ID`, `ATLASSIAN_API_KEY`, `ATLASSIAN_SEM_USO_DIAS`, `ATLASSIAN_IGNORAR` |
| Bitbucket | `BITBUCKET_WORKSPACE`, `BITBUCKET_EMAIL`, `BITBUCKET_API_TOKEN` |
| Offboarding | `OFFBOARDING_ACTIONS_ENABLED` (modo real), `OFFBOARDING_PROTECTED_EMAILS` (contas que nunca são tocadas), `DOCUSIGN_PROTECT_GROUP`, `DOCUSIGN_SEM_USO_LIMITE` |
| Alertas | `GOOGLE_CHAT_WEBHOOK_URL`, `ALERT_THRESHOLD_PCT`, `ALERT_INCLUDE_M365` |
| Painel | `PAINEL_USUARIO`, `PAINEL_URL`, `PAINEL_COOKIE_SECURE`, `PAINEL_DB`, `CORS_ALLOW_ORIGINS`, `INVENTARIO_TOKEN` |

A chave RSA do DocuSign vai em `secrets/` e é montada no contêiner.

> **Nunca versione `.env`, `secrets/` nem `frontend/.htpasswd`.** Os três já estão no `.gitignore`.

Alguns arquivos de configuração ficam versionados por não conterem segredo:

- [backend/company_domains.json](backend/company_domains.json): empresa do RH → domínios de e-mail. Evita casar contas de empresas diferentes.
- [backend/google_licencas.json](backend/google_licencas.json): quantidade contratada de cada licença Google.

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

O banco SQLite fica no volume do Docker e é criado e migrado sozinho na primeira subida.

Para desenvolver o frontend com recarga automática:

```bash
cd frontend && npm install && npm start     # Vite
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

## Deploy e operação

A produção roda numa EC2 na AWS. A infraestrutura está toda em Terraform, e o passo a passo, os custos e o motivo da arquitetura estão em [infra/aws/README.md](infra/aws/README.md).

| Rotina | Onde | O que faz |
|---|---|---|
| Sync diário | [infra/aws/daily_sync.sh](infra/aws/daily_sync.sh) (cron) | Sincroniza DocuSign, M365, Google e Atlassian/Bitbucket. Depois checa limites de licença e movimentações e avisa no Google Chat. |
| Backup | [infra/aws/backup_to_s3.sh.tpl](infra/aws/backup_to_s3.sh.tpl) (cron) | Copia o SQLite para o S3 todo dia útil. |
| Liga/desliga | [infra/aws/scheduler.tf](infra/aws/scheduler.tf) | Liga a instância só no horário comercial, para economizar. |
| Alerta de custo | [infra/aws/budget.tf](infra/aws/budget.tf) | Avisa por e-mail se o gasto passar do orçamento. |

O deploy de código é feito com [infra/aws/deploy.sh](infra/aws/deploy.sh). Ele gera o build do frontend, envia o código por SSH sem tocar em `.env`, `secrets/` ou `data/`, e recria os contêineres.

---

## Segurança

- **Login:** um usuário com senha, guardada como hash PBKDF2-SHA256 com 600 mil iterações. A sessão vive num cookie HttpOnly e SameSite=Strict e expira com 8 h sem uso ou 12 h no total. Depois de 5 erros em 15 min, o login trava por 15 min. Detalhes em [backend/auth.py](backend/auth.py).
- **Toda chamada `/api/` passa pelo nginx**, que valida a sessão antes. Só as rotinas internas, como o sync e o backup, falam direto com a API, por dentro do contêiner.
- **Modo simulação por padrão:** nada é alterado nos sistemas sem `OFFBOARDING_ACTIONS_ENABLED=true` e o Modo real ligado na tela.
- **Contas protegidas** (`OFFBOARDING_PROTECTED_EMAILS`) nunca são desativadas.
- **Atlassian:** o painel só suspende contas, nunca remove.
- **Auditoria:** toda ação fica em `offboarding_actions`, com quem fez, quando, o resultado e como desfazer.

---

## Estrutura do repositório

```
├── backend/
│   ├── main.py                    # API FastAPI: rotas, sync das integrações, offboarding, alertas
│   ├── offboarding.py             # motor de casamento RH x contas (testado)
│   ├── auth.py                    # login e sessão
│   ├── graph_integration.py       # Microsoft 365 (Graph)
│   ├── docusign_integration.py    # DocuSign (eSignature + Admin API)
│   ├── atlassian_integration.py   # Atlassian e Bitbucket
│   ├── company_domains.json       # empresa → domínios
│   ├── google_licencas.json       # licenças Google contratadas
│   └── tests/
├── frontend/
│   ├── src/pages/                 # Dashboard, Licenças, Sistemas (M365, Google, DocuSign, Atlassian), Login
│   ├── src/pages/offboarding/     # Importar, Revisar, Remover, Verificar
│   ├── src/components/            # componentes de interface e modais
│   └── nginx.conf                 # proxy + auth_request
├── infra/aws/                     # Terraform e scripts de operação
├── google_apps_script.gs          # Web App do Google Workspace
├── docker-compose.yml             # ambiente local
└── docker-compose.aws.yml         # produção
```

---

## Limitações conhecidas

- **Bitbucket:** a API não remove membros do workspace, então a remoção é manual (guiada pelo painel). Quem tem permissão direta em repositório (colaborador) precisa ser removido também em cada repositório. O último commit só é encontrado quando o e-mail do commit está ligado à conta.
- **Microsoft 365 com AD local:** conta sincronizada do Active Directory é reativada pelo Entra Connect. Ela precisa ser desativada no AD; o painel gera um script PowerShell para isso.
- **Google:** a leitura depende do Apps Script publicado por um admin. Se o script cair, o sync do Google falha, mas os outros continuam.
- **Login único:** um usuário compartilhado. Ainda não há usuário por pessoa nem perfis de acesso.
