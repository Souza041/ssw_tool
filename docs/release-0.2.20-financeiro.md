# Nexus 0.2.20 · atualização de OP930 e OP380

Destino: `fix/op930-resiliencia`. A VPS informada está em detached HEAD `920ef18`. Execute os comandos somente após conferir o commit final, o SHA256 do instalador e a ausência de jobs financeiros ativos. O deploy e lançamentos reais são manuais.

## Escopo e limites comprovados

- `d3b72ace` e `76198a91` são ancestrais da branch. OP930 e o layout do Budget Center permanecem incluídos.
- A homologação controlada CWB/2030 encerrou a tentativa do evento 5089. O lançamento do evento 5091 foi manual e sua exclusão da reconciliação foi documentada. O registro DPAPI de auditoria foi lido em modo somente leitura: seus hashes do diário original e da grade real conferem, `manual_event=5091` e `remaining_differences=0`. Nenhum lançamento foi repetido.
- Cada aba operacional é identificada pela sigla e exercício; o SSW precisa confirmar a unidade na abertura e na grade. O código numérico da filial vem do próprio SSW e é conferido antes, no formulário e depois do envio.
- O cálculo soma cada acréscimo aos valores existentes. A prévia pode ser confirmada individualmente ou em conjunto; a gravação exige `ssw.manual.op380.write` e uma segunda ação explícita por unidade. Nenhum grant financeiro é automático.
- O agente reconsulta grade e totais, envia uma vez e reconsulta. A reserva SQLite impede nova tentativa diante de resposta incerta. Acréscimos em mais de uma página da mesma unidade são bloqueados antes de enfileirar: o envio de múltiplas páginas não tem homologação real.
- As cinco tabelas OP380 já existem. Esta atualização não requer migration de schema. Preserve SQLite, checkpoints, DPAPI, proxy e `certs/`.

## Configuração

Depois de fazer backup de `/etc/nexus/local-agent.env`, adicione `ssw.manual.op380.write` a **cada uma** destas listas existentes, sem substituir as demais tarefas:

```text
NEXUS_SSW_DELEGATED_TASKS
NEXUS_LOCAL_AGENT_ALLOWED_TASKS
NEXUS_LOCAL_AGENT_PAIRED_TASKS
```

Mantenha `NEXUS_SSW_DELEGATION_ENABLED=true`. A capacidade só aparece após instalar o agente 0.2.20. No Access Center, conceda `OP380 · Gravação financeira` somente às identidades autorizadas. O perfil automático remove escopos financeiros legados sem grant auditado e nunca os concede por sincronização. `ssw.manual.op380` e `ssw.manual.op380.authorize` continuam separados. Confira os limites `NEXUS_LOCAL_AGENT_MAX_PAYLOAD_BYTES` e `NEXUS_LOCAL_AGENT_MAX_RESULT_BYTES` contra o tamanho das grades produtivas antes de habilitar o grant; a configuração padrão de 64 KiB pode ser insuficiente. Não registre valores, sessão ou credenciais em logs de deploy.

## Comandos para execução manual na VPS

Substitua `COMMIT_FINAL` e `SHA256_INSTALADOR` pelos valores entregues com a release. O checkout e caminhos abaixo são os documentados para `ssw_web`; confirme-os na VPS antes de executar.

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
test "$(git rev-parse HEAD)" = "$(git rev-parse 920ef18)"
test -z "$(git status --porcelain --untracked-files=no)"
git fetch origin fix/op930-resiliencia
git merge-base --is-ancestor 920ef18 COMMIT_FINAL
test "$(git rev-parse origin/fix/op930-resiliencia)" = "COMMIT_FINAL"
test -z "$(git ls-tree -r --name-only COMMIT_FINAL -- certs/)"
sudo install -d -m 0700 /var/backups/nexus
sudo cp -a /etc/nexus/local-agent.env /var/backups/nexus/local-agent.env.pre-0220
sudo tar -C /home/automacao/bots/ssw_tool -czf /var/backups/nexus/certs.pre-0220.tar.gz certs
db=/var/lib/nexus/local-agent.sqlite3
sudo test -f "$db"
sudo sqlite3 "$db" ".backup /var/backups/nexus/local-agent.pre-0220.sqlite3"
test "$(sudo sqlite3 /var/backups/nexus/local-agent.pre-0220.sqlite3 'PRAGMA integrity_check;')" = ok
# Aguarde ou pause jobs ativos antes da troca do backend.
sudo supervisorctl stop ssw_web
git switch --detach COMMIT_FINAL
sudoedit /etc/nexus/local-agent.env
# Acrescente a tarefa financeira às três listas descritas acima, sem remover permissões.
sudo supervisorctl start ssw_web
sudo supervisorctl status ssw_web
test "$(sudo sqlite3 "$db" 'PRAGMA integrity_check;')" = ok
# Use a URL local efetiva do Supervisor/Nginx; 200 ou redirect de login esperado.
curl -fsS -o /dev/null http://127.0.0.1:PORTA_REAL/login
```

Transfira o instalador e changelog para um diretório privado na VPS. Confirme o SHA256 antes de publicar no catálogo:

```bash
sha256sum /CAMINHO_PRIVADO/NexusAgentSetup-0.2.20.exe
test "$(sha256sum /CAMINHO_PRIVADO/NexusAgentSetup-0.2.20.exe | cut -d' ' -f1)" = SHA256_INSTALADOR
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish /CAMINHO_PRIVADO/NexusAgentSetup-0.2.20.exe \
  --version 0.2.20 --minimum-version 0.2.7 --policy optional \
  --changelog /CAMINHO_PRIVADO/CHANGELOG-0.2.20.md --sha256 SHA256_INSTALADOR
```

Atualize o backend antes de habilitar o grant financeiro e antes dos agentes. Agentes 0.2.19 mantêm as tarefas existentes e não anunciam o handler de gravação. Instale 0.2.20 somente depois de verificar o backend. A instalação conserva AppId, pasta, perfil Windows e tokens DPAPI.

## Rollback

Antes de qualquer gravação financeira nova, interrompa `ssw_web`, volte ao commit `920ef18` e restaure o arquivo de ambiente protegido. Reinicie e valide a integridade do SQLite. Depois de uma gravação, **não restaure automaticamente** o backup do SQLite: isso apagaria auditoria, reservas e confirmações. O backend anterior pode ser reativado com a tarefa financeira fora das três allowlists enquanto o banco e os lançamentos são reconciliados.

```bash
cd /home/automacao/bots/ssw_tool
sudo supervisorctl stop ssw_web
git switch --detach 920ef18
sudo cp -a /var/backups/nexus/local-agent.env.pre-0220 /etc/nexus/local-agent.env
sudo supervisorctl start ssw_web
sudo supervisorctl status ssw_web
sudo sqlite3 /var/lib/nexus/local-agent.sqlite3 'PRAGMA integrity_check;'
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases activate 0.2.19
```

O rollback do catálogo deve ativar a versão que estava publicada antes desta atualização; `0.2.19` acima é apenas o exemplo esperado e precisa ser confirmado no Release Center.
