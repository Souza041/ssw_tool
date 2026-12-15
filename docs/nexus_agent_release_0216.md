# Preparação Nexus Local Agent 0.2.16

Fonte: `acf7df5` (produção) → `9c87748` (OP930/OP101 e upload) →
`4ef127f` (cadastro e conectividade) → commit desta preparação. O instalador
preserva `AppId`, instalação por usuário em `%LOCALAPPDATA%\Programs\Nexus Local
Agent` e dados locais fora da pasta do executável. Política prevista do catálogo:
`optional`, versão mínima `0.2.7`. A publicação não faz parte desta preparação.

Instalador de homologação: `NexusAgentSetup-0.2.16.exe`, 375.785.606 bytes,
SHA-256 `230758dffce8451debf55960ee2dd90012ee20984a4e81a7a12fc37e826036c8`.
Status Authenticode: **não assinado**. O pacote foi compilado com Inno Setup 6.7.3
e contém Qt Widgets/Network/Gui, Chromium do Playwright e driver Playwright.
O executável empacotado respondeu `--help` com código zero; a janela Qt abriu
em modo offscreen na estação Windows de build.

## Alterações e ordem

O backend deve ser atualizado antes de entregar o agente 0.2.16: ele fornece
`POST /api/local-agent/v1/register-device`, valida a chave, mantém o token novo
provisório e só o vincula depois da autenticação SSW. O contrato antigo de
agentes 0.2.10/0.2.15 continua aceito; a versão 0.2.10 pode permanecer no
catálogo enquanto a nova versão é homologada. Após configurar a chave, os
endpoints legados de novo pareamento retornam HTTP 410. Dispositivos já
pareados conservam token e permissões; revogações e bloqueios continuam ativos.

O esquema SQLite é inicializado pela aplicação ao abrir o repositório. Foram
acrescentadas apenas as tabelas `local_agent_registration_key`,
`local_agent_registration_attempts`, `local_agent_provisional_devices` e o índice
`idx_agent_registration_attempts`. Não há migração manual nem alteração de
tabelas existentes nesta release. As dependências Python são as mesmas listas
`requirements.txt` e `requirements-agent.txt`; não há novo serviço ou ajuste de
Nginx. Habilitar cadastro requer `NEXUS_LOCAL_AGENT_PAIRING_ENABLED=true` e
autenticação remota requer `NEXUS_SSW_REMOTE_AUTH_ENABLED=true`. Conserve as
allowlists e as demais variáveis privadas existentes. O teto operacional segue
`NEXUS_LOCAL_AGENT_ALLOWED_TASKS`, `NEXUS_LOCAL_AGENT_PAIRED_TASKS`,
`NEXUS_SSW_DELEGATION_ENABLED`, `NEXUS_SSW_DELEGATED_TASKS` e bloqueios por
ferramenta. `system.ping` também exige token vinculado, não provisório.

## Procedimento preparado para a VPS

Executar somente em janela autorizada, após disponibilizar o commit de release
à VPS e aguardar o término dos jobs. Confirmar nomes e caminhos no host antes de
executar. Os comandos abaixo não foram executados em produção.

```bash
set -eu
cd /home/automacao/bots/ssw_tool
test -z "$(git status --porcelain)"
test "$(git rev-parse HEAD)" = "$(git rev-parse acf7df5)"
git fetch origin fix/op930-resiliencia
release_commit=$(git rev-parse FETCH_HEAD)
git merge-base --is-ancestor 4ef127f "$release_commit"
supervisorctl stop ssw_web
mkdir -p /var/lib/nexus/backup
chmod 0700 /var/lib/nexus/backup
python=/home/automacao/venv/bin/python
"$python" - <<'PY'
import sqlite3
from pathlib import Path
source = Path('/var/lib/nexus/local-agent.sqlite3')
backup = Path('/var/lib/nexus/backup/local-agent-before-0216.sqlite3')
if not source.is_file():
    raise SystemExit('Banco de origem não encontrado.')
if backup.exists():
    raise SystemExit('Backup já existe; escolha uma janela distinta.')
with sqlite3.connect(source) as db, sqlite3.connect(backup) as out:
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    db.backup(out)
    assert out.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
backup.chmod(0o600)
PY
git merge --ff-only "$release_commit"
"$python" -m pip install -r requirements.txt
"$python" - <<'PY'
import sqlite3
from pathlib import Path
from modules.local_agent.config import load_server_settings
from modules.local_agent.private_env import load_private_environment
from modules.local_agent.repository import LocalAgentRepository
load_private_environment(Path('/etc/nexus/local-agent.env'), project_root=Path.cwd())
db_path = load_server_settings().database_path
LocalAgentRepository(db_path)
with sqlite3.connect(db_path) as db:
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    for name in ('local_agent_registration_key', 'local_agent_registration_attempts', 'local_agent_provisional_devices'):
        assert db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', name)).fetchone()
PY
supervisorctl start ssw_web
supervisorctl status ssw_web
```

O carregamento das configurações privadas pelo servidor deve permanecer igual
ao serviço atual. Confirmar o endpoint de saúde e os
logs sanitizados após o restart. Não colocar o segredo de cadastro em arquivo
`env`, comando, histórico de shell, instalador ou catálogo.

O administrador ativa a chave pelo Access Center → **Cadastro de dispositivos**
→ **Gerar nova chave corporativa**. A resposta autenticada, protegida por CSRF
e `Cache-Control: no-store`, exibe o valor uma única vez ao administrador. Ele
deve distribuí-lo por canal corporativo controlado. O banco guarda apenas
salt/hash scrypt. Repetir a ação rotaciona a chave sem invalidar tokens já
emitidos. A chave nunca integra respostas públicas da API. O script
`nexus_local_agent_admin.py --rotate-registration-key` existe para recuperação
administrativa local, mas sua saída padrão contém a chave e deve ser capturada
somente em sessão privada, sem logging.

## Rollback

Primeiro interromper o serviço e voltar o código ao commit `acf7df5`, sem
remover as tabelas aditivas nem os registros atuais. O backend antigo ignora as
tabelas novas, mantém agentes antigos e o catálogo 0.2.10. Suspender novas
inscrições 0.2.16 durante o rollback: o backend antigo não implementa a rota
de cadastro. Se houver corrupção verificada, restaurar o arquivo consistente
salvo antes da atualização com o serviço parado e preservar o banco atual para
análise. Essa restauração perde registros feitos depois do backup, inclusive
novos tokens; reconciliar esses dispositivos antes de reabrir o serviço. Não
apagar checkpoints locais OP101/XML nem dados DPAPI do perfil Windows.

## Limites de validação

Testes automatizados podem provar contrato, permissões, bloqueio, revogação,
proxy e persistência. Upgrade real, proxy corporativo autenticado, ausência de
internet, mudança física de rede, AppId em instalação real e assinatura do
instalador exigem estação Windows isolada e acesso ao ambiente apropriado.
Sem IdP ou validação SSW no servidor, o backend confia na confirmação assinada
pelo agente registrado; a chave corporativa é credencial privilegiada.
