# Nexus Local Agent 0.2.8 — atualização de autenticação

## Fluxo adotado

O Nexus continua usando o login SSW já existente. O navegador oficial SSW no computador
autorizado autentica as operações remotas. O backend não possui atestação independente de um
login SSW realizado por um agente ainda não confiável; por isso, o primeiro vínculo usa o
pareamento já existente, com decisão de um administrador autenticado. Informar o usuário SSW
no aplicativo cria apenas uma solicitação pendente e não concede acesso.

Na primeira abertura ou após expiração de um token emitido pela implementação Identity anterior,
o aplicativo pede o usuário SSW, mostra uma referência e aguarda autorização no Nexus Access
Center. Um administrador confirma a identidade com o solicitante e autoriza o computador.
Como alternativa operacional, a TI pode emitir um código temporário de uso único pelo comando
`scripts/nexus_local_agent_admin.py --pair DOMINIO/USUARIO`; o agente aceita esse código pela
opção `--server-url ... --pair-code ...`. Cada computador recebe identificador e token próprios,
com token protegido no Windows por DPAPI. Não há senha Nexus ou senha SSW armazenada no agente.

O pareamento aceita vários computadores da mesma identidade. As permissões continuam
centralizadas em `local_agent_identity_permissions`, limitadas pelas allowlists globais; novas
instalações herdam a política já existente, sem criar concessões adicionais. O login web SSW
exige seleção explícita do destino quando há mais de um agente. Jobs mantêm `target_agent_id`,
lease e isolamento existentes. Revogação impede novos claims; jobs já arrendados podem concluir
com o token de lease válido. As tabelas da experiência Identity anterior permanecem no banco
para preservar histórico, tokens e auditorias; seus endpoints de senha e PKCE foram removidos.

## Procedimento único de atualização da VPS

Os caminhos documentados no repositório são: checkout `/home/automacao/bots/ssw_tool`, serviço
Supervisor `ssw_web`, usuário `automacao`, ambiente `/etc/nexus/local-agent.env` e banco
`/var/lib/nexus/local-agent.sqlite3`. Confirme esses caminhos na VPS antes de executar.
Nenhum comando abaixo foi executado nesta entrega.

1. Aguarde os jobs `LEASED` terminarem e faça backup consistente do banco:

   ```bash
   sudo supervisorctl status ssw_web
   sudo -u automacao sqlite3 /var/lib/nexus/local-agent.sqlite3 \
     "SELECT COUNT(*) FROM local_agent_jobs WHERE status='LEASED';"
   sudo -u automacao sqlite3 /var/lib/nexus/local-agent.sqlite3 \
     ".backup '/var/lib/nexus/local-agent-pre-ssw-028.sqlite3'"
   ```

2. Disponibilize o código revisado no checkout. No arquivo privado, configure
   `NEXUS_LOCAL_AGENT_ENABLED=true` e `NEXUS_LOCAL_AGENT_PAIRING_ENABLED=true`.
   Remova `NEXUS_AGENT_IDENTITY_ENABLED` ou defina `false`; a variável antiga continua aceita
   para que o arquivo já implantado carregue durante a transição. Preserve tokens, vínculos,
   allowlists e segredos existentes. Confirme que `NEXUS_LOCAL_AGENT_PAIRED_TASKS` está contida
   em `NEXUS_LOCAL_AGENT_ALLOWED_TASKS`.

3. Pare o serviço, execute a migração idempotente e verifique conflitos de concessões:

   ```bash
   sudo supervisorctl stop ssw_web
   cd /home/automacao/bots/ssw_tool
   sudo -u automacao /home/automacao/venv/bin/python -c \
     "from modules.local_agent.repository import LocalAgentRepository; LocalAgentRepository('/var/lib/nexus/local-agent.sqlite3'); print('migration ok')"
   sudo -u automacao sqlite3 /var/lib/nexus/local-agent.sqlite3 \
     "SELECT identity_key,intersection_json FROM local_agent_permission_migration_conflicts;"
   sudo supervisorctl start ssw_web
   sudo supervisorctl status ssw_web
   ```

4. Valide um agente 0.2.7 existente, uma instalação nova com autorização no Access Center,
   dois computadores da mesma identidade, revogação e login SSW no navegador local. Publique
   o instalador de `dist/installer/0.2.8-ssw/` pelo Agent Release Center somente após a
   homologação. Confira o SHA-256 do manifesto antes da publicação.

Rollback de código: restaure o checkout anterior e reinicie `ssw_web`. Não restaure o backup
do banco após novos jobs ou pareamentos sem avaliar perda desses registros; as tabelas novas
podem permanecer. Não houve deploy, acesso ao banco de produção ou operação SSW real nesta
entrega.
