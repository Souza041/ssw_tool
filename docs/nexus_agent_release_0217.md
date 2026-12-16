# Preparação Nexus Local Agent 0.2.17

Instalador de homologação: `C:\Users\Dhionatas T.I\Desktop\ssw_tool_multiuser\build\homologacao-0.2.17\NexusAgentSetup-0.2.17.exe`.
Tamanho: 375.816.225 bytes. SHA256:
`84d0e2c04730782a4b68a7af7cc4c0021c58e258fe9d3a877112da30526cb53f`.
Assinatura Authenticode: `NotSigned`. O pacote foi criado com
`scripts/build_windows_agent.ps1`; o arquivo empacotado contém
`operations.op380`, PySide6 QtNetwork/QtWidgets/QtGui e Chromium do Playwright.
Não foi instalado sobre o agente operacional nem publicado no catálogo.

## Escopo e origem

A branch `fix/op930-resiliencia` descende de `7267308` e preserva `3727344`,
`b290317` e `65d1112`. A OP380 foi copiada dos arquivos locais ainda não
registrados do checkout principal `ssw_tool_multiuser`, com os ajustes de
integração da fila e do agente presentes naquele checkout. Os stashes não foram
aplicados nem removidos. A OP380 nesta release é de **consulta e prévia**;
`ssw.manual.op380.write` não é concedida nem tem endpoint ou handler no agente.

O diagnóstico de 16/12/2026 registra 12 `ValueError` em
`danfe_downloader.py:137` da revisão instalada. Nessa revisão a linha rejeita
HTML recebido no lugar do ZIP do CT-e. O corpo e a URL final da resposta não
estão disponíveis, portanto a razão pela qual o SSW enviou HTML não foi
comprovada. A proteção contra tratar HTML como XML válido permanece. A
recuperação seletiva e a publicação com pendências são descritas em
`docs/nexus_stabilization_0216.md`.

## Configuração e compatibilidade

Atualizar o **backend antes dos agentes**. Acrescentar `ssw.manual.op380` a
`NEXUS_SSW_DELEGATED_TASKS`, `NEXUS_LOCAL_AGENT_ALLOWED_TASKS` e
`NEXUS_LOCAL_AGENT_PAIRED_TASKS`. Acrescentar
`ssw.manual.op380.authorize` às duas últimas para a confirmação da prévia.
Manter `ssw.manual.op380.write` fora de todas as allowlists. O perfil
operacional sincroniza os grants automaticamente quando as allowlists permitem;
uma remoção explícita continua prevalecendo. Preservar as demais tarefas,
tokens, vínculos, proxy e chave corporativa existentes. Agentes antigos seguem
executando suas tarefas anteriores; a OP380 exige a capacidade da versão nova.

O SQLite recebe, no primeiro acesso à OP380, as tabelas aditivas
`op380_imports`, `op380_units`, `op380_audit`, `op380_reservations` e
`op380_confirmed`. O código também cria `nexus_web_remote_sessions` e acrescenta
`local_agent_logs.event_at` quando necessário. Não há conversão nem remoção de
tabelas antigas. Manter o banco e os backups restritos, pois as prévias contêm
valores orçamentários. O XLSX original não é persistido no servidor.

## Procedimento preparado para a VPS a partir de 7267308

1. Em janela aprovada, confirmar `git merge-base --is-ancestor 7267308 <commit-release>`
   e o hash do commit/artefato entregues. Drenar a fila: impedir novos jobs,
   aguardar todos os leases `LEASED` terminarem e registrar os `QUEUED`.
   Interromper `ssw_web` e processos do agente do serviço; não interromper uma
   gravação financeira, que não existe nesta release.
2. Com o serviço parado, fazer backup SQLite pela API `sqlite3.Connection.backup`
   para arquivo privado com modo `0600`. Verificar `PRAGMA integrity_check='ok'`
   no banco antes e no backup depois. Registrar SHA256, tamanho e permissões do
   backup. Preservar o banco anterior até validar a atualização.
3. Atualizar o checkout por avanço rápido até o commit aprovado. Instalar as
   dependências travadas de `requirements.txt` no ambiente Python do serviço.
   Configurar as três allowlists acima no arquivo privado já usado pelo serviço;
   não registrar a chave corporativa em comando ou log. Iniciar uma vez a
   inicialização de `LocalAgentRepository` e `BudgetRuns` no mesmo banco para
   criar somente o schema aditivo. Conferir as cinco tabelas OP380, a tabela de
   sessões e `event_at` por `sqlite_master`/`PRAGMA table_info`, depois executar
   `PRAGMA integrity_check` novamente.
4. Reiniciar `ssw_web`, conferir status do supervisor, endpoint HTTP de saúde,
   acesso de operador e administrador, sessão em duas abas, agentes antigos,
   revogação, página `/op380`, importação e consulta em ambiente simulado. Só
   então reabrir a fila. Não liberar lançamento financeiro: a interface OP380
   continua sem gravação.
5. Para rollback, parar serviço e fila, retornar ao commit `7267308` e manter
   as tabelas aditivas. O código antigo as ignora; novas prévias OP380 ficam
   preservadas, mas inacessíveis. Se houver corrupção, arquivar o banco atual
   para análise e restaurar o backup consistente com serviço parado; reconciliar
   sessões, tokens e jobs criados depois do backup antes de reabrir a fila.

Exemplo executável para o checkout e serviço documentados da VPS, **somente na
janela aprovada**. Substituir `COMMIT_APROVADO` pelo hash do commit final e
confirmar o caminho do Python e banco no host antes da execução:

```bash
set -eu
cd /home/automacao/bots/ssw_tool
release_commit=COMMIT_APROVADO
python=/home/automacao/venv/bin/python
git merge-base --is-ancestor 7267308 "$release_commit"
test "$(git rev-parse HEAD)" = "$(git rev-parse 7267308)"
test -z "$(git status --porcelain)"
supervisorctl stop ssw_web
mkdir -p /var/lib/nexus/backup
chmod 0700 /var/lib/nexus/backup
"$python" - <<'PY'
import sqlite3
from pathlib import Path
from modules.local_agent.private_env import load_private_environment
from modules.local_agent.config import load_server_settings
load_private_environment(Path('/etc/nexus/local-agent.env'), project_root=Path.cwd())
source = load_server_settings().database_path
target = Path('/var/lib/nexus/backup/local-agent-before-0217.sqlite3')
if target.exists():
    raise SystemExit('Backup já existe; selecionar nome de janela distinto.')
with sqlite3.connect(source) as db, sqlite3.connect(target) as copy:
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    db.backup(copy)
    assert copy.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
target.chmod(0o600)
print('Backup consistente:', target)
PY
git merge --ff-only "$release_commit"
"$python" -m pip install -r requirements.txt
"$python" - <<'PY'
import sqlite3
from pathlib import Path
from modules.local_agent.private_env import load_private_environment
from modules.local_agent.config import load_server_settings
from modules.local_agent.repository import LocalAgentRepository
from modules.op380_repository import BudgetRuns
load_private_environment(Path('/etc/nexus/local-agent.env'), project_root=Path.cwd())
source = load_server_settings().database_path
repo = LocalAgentRepository(source)
BudgetRuns(repo)
with sqlite3.connect(source) as db:
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'op380_imports','op380_units','op380_audit',
            'op380_reservations','op380_confirmed','nexus_web_remote_sessions'} <= names
    columns = {r[1] for r in db.execute('PRAGMA table_info(local_agent_logs)')}
    assert 'event_at' in columns
PY
supervisorctl start ssw_web
supervisorctl status ssw_web
```

O exemplo pressupõe banco, diretório de backup e ambiente virtual existentes.
Antes de parar o serviço, concluir a drenagem dos jobs e guardar o resultado
das consultas `QUEUED`/`LEASED`; após iniciar, validar HTTP e permissões com
contas de teste. O rollback de código usa `git checkout 7267308` apenas com o
serviço parado; se o banco for restaurado, preservar primeiro uma cópia do
banco pós-atualização e reconciliar os registros novos. A consulta e prévia
OP380 podem ser homologadas sem liberar a escrita.

Não executar esse procedimento sem validar caminho do checkout, serviço,
Python, banco SQLite e configuração privada reais da VPS. Não publicar no
catálogo antes da homologação do instalador. A liberação de escrita OP380 exige
uma implementação separada que reconcilie resultado incerto por leitura e
comprove controle de concorrência no SSW antes de qualquer retry.
