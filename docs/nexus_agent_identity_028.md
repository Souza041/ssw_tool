# Nexus Local Agent 0.2.8 — identidade e acesso

## Decisão de autenticação

O login web existente utiliza SSW. Em modo de autenticação remota, ele precisa de um agente já
vinculado. Uma afirmação local de sucesso no navegador SSW não constitui prova independente
para o backend: antes do registro, qualquer programa poderia enviar essa afirmação. Não há
no repositório endpoint SSW de atestação assinado pelo servidor, OAuth ou OIDC que remova essa
dependência circular. Por isso, o login inicial usa uma **conta Nexus administrada pela TI**,
independente da senha SSW. O fluxo SSW atual permanece para operações que exigem SSW.

A TI provisiona a conta `DOMINIO/USUARIO` no banco Nexus. A senha Nexus é derivada com scrypt,
salt aleatório e comparação em tempo constante. Ela é digitada somente no navegador HTTPS.
O desktop inicia um pedido com desafio PKCE, abre `/agent-login` e recebe um código temporário
de uso único por callback em `127.0.0.1`. O backend verifica a conta, o desafio e o código antes
de registrar agente e token próprios. O token é armazenado no desktop via DPAPI; não há senha
Nexus nem SSW no arquivo local. O código expira em cinco minutos, o token em trinta dias.
Há limites para início de login e tentativas de senha, CSRF no formulário e rejeição de replay.
`NEXUS_AGENT_IDENTITY_ENABLED=false` mantém o fluxo novo desligado até o deploy coordenado.

## Permissões e migração

A migração ocorre na inicialização de `LocalAgentRepository`, em transação SQLite. Ela cria
tabelas adicionais sem apagar vínculos, credenciais, jobs, logs ou auditorias existentes.
Permissões por identidade são iniciadas com a **interseção** das concessões de agentes ativos
da mesma identidade; divergências ficam em `local_agent_permission_migration_conflicts`.
Execuções novas consultam essa política no backend, limitada ainda pelas allowlists globais.
Mesmo com `NEXUS_LOCAL_AGENT_PAIRING_ENABLED=false`, as permissões Nexus continuam limitadas
por `NEXUS_LOCAL_AGENT_ALLOWED_TASKS` e `NEXUS_LOCAL_AGENT_PAIRED_TASKS`.
Alterações no Access Center atualizam também `tasks_json` dos agentes legados para transição
conservadora. Remoções cancelam jobs enfileirados da identidade; jobs com lease válido podem
enviar heartbeat e concluir com seu token de lease, sem obter novas tarefas.

O vínculo legado de 0.2.7 permanece. Novos dispositivos usam `local_agent_identity_agents`,
sem aprovação individual. A sessão web SSW remota conserva `target_agent_id`; com mais de um
agente, o usuário informa o identificador exibido no desktop e o servidor valida a associação
à identidade. Nenhuma operação incerta é redirecionada automaticamente. Logout e revogação
invalidam o token do agente. Conta desativada bloqueia novos logins e claims e invalida
sessões web remotas vinculadas ao agente.

## Procedimento para a VPS existente

O checkout documentado é `/home/automacao/bots/ssw_tool`, o serviço Supervisor é `ssw_web`,
o usuário de serviço é `automacao`, o ambiente é `/etc/nexus/local-agent.env` e o banco é
`/var/lib/nexus/local-agent.sqlite3`. Ajuste somente se a configuração real diferir.
Nenhum comando desta seção foi executado na VPS.

1. Verifique o estado do serviço e aguarde jobs com lease ativo terminarem:

   ```bash
   sudo supervisorctl status ssw_web
   sudo -u automacao sqlite3 /var/lib/nexus/local-agent.sqlite3 \
     "SELECT COUNT(*) FROM local_agent_jobs WHERE status='LEASED';"
   ```

2. Faça backup consistente antes de atualizar o código:

   ```bash
   sudo -u automacao sqlite3 /var/lib/nexus/local-agent.sqlite3 \
     ".backup '/var/lib/nexus/local-agent-pre-identity-028.sqlite3'"
   ```

3. Após disponibilizar o código revisado no checkout e com o serviço parado, execute a
   migração idempotente e confira os conflitos. Preserve o arquivo de ambiente existente:

   ```bash
   sudo supervisorctl stop ssw_web
   cd /home/automacao/bots/ssw_tool
   sudo -u automacao /home/automacao/venv/bin/python -c \
     "from modules.local_agent.repository import LocalAgentRepository; LocalAgentRepository('/var/lib/nexus/local-agent.sqlite3'); print('migration ok')"
   sudo -u automacao sqlite3 /var/lib/nexus/local-agent.sqlite3 \
     "SELECT identity_key,intersection_json FROM local_agent_permission_migration_conflicts;"
   ```

4. Configure `NEXUS_AGENT_IDENTITY_ENABLED=true` em `/etc/nexus/local-agent.env`, mantendo
   `NEXUS_LOCAL_AGENT_PAIRING_ENABLED` como estiver para compatibilidade 0.2.7. Inicie o
   serviço e valide `/agent-login`, `/admin/agent-manager` e os agentes legados:

   ```bash
   sudo supervisorctl start ssw_web
   sudo supervisorctl status ssw_web
   ```

5. A TI cria contas Nexus pelo terminal, com senha inserida via `getpass` (não em argumento
   de comando). Para usuários legados, as permissões migradas são preservadas; contas novas
   começam sem automações e recebem concessões pelo Access Center:

   ```bash
   cd /home/automacao/bots/ssw_tool
   sudo -u automacao /home/automacao/venv/bin/python -m scripts.nexus_agent_identity provision rod/usuario
   ```

   Para desativar: `python -m scripts.nexus_agent_identity disable rod/usuario` sob o mesmo
   usuário e Python. O painel também permite ativar/desativar contas já provisionadas.

6. Publique o instalador novo pelo Agent Release Center apenas após homologação. Use o
   manifesto e SHA-256 do build `dist/installer/0.2.8-identity/`. Não execute instalação
   silenciosa no desktop do usuário.

Para rollback do **código**, desligue `NEXUS_AGENT_IDENTITY_ENABLED`, restaure a versão anterior
do servidor e reinicie `ssw_web`. As novas tabelas podem permanecer; o banco anterior conhece
os vínculos e tokens legados. Restaurar o backup de banco só é seguro se não houve novos jobs,
contas ou sessões após a migração; caso contrário, perderia essas alterações. O instalador
0.2.8 anterior permanece no diretório isolado `dist/installer/0.2.8/`.

## Limites de validação

Os testes usam contas, tokens e dados sintéticos. Não houve autenticação SSW real, acesso ao
banco de produção, deploy ou publicação. A integração HTTPS do login em uma VPS de homologação
e o fluxo completo do navegador Windows ainda exigem validação operacional antes de habilitar
a flag em produção.
