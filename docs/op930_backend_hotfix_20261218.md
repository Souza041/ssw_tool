# Hotfix backend OP930 — 18/12/2026

Base de código: `76cdf24343aeea5c3a1b18d631eb6bcc04fa1d45`.
Nenhum componente do agente 0.2.19 mudou; o instalador não precisa ser reconstruído.

## Atualização da VPS

1. Registrar o commit atual e fazer backup consistente do SQLite com `Connection.backup` enquanto o serviço está parado; conferir `PRAGMA integrity_check` no banco e no backup. Preservar a configuração privada e os relatórios existentes.
2. Avançar o checkout do backend até o commit deste hotfix. Não há migration de schema nem alteração nas allowlists. Preparar diretório privado para resultados OP930, por padrão ao lado do SQLite em `op930-results`, com dono do processo web e modo `0700`. Opcionalmente definir `NEXUS_OP930_RESULT_DIR` como caminho absoluto, `NEXUS_OP930_RESULT_RETENTION_HOURS=72` e `NEXUS_OP930_RESULT_STORE_MAX_MIB=1024`. O backend rejeita novos resultados parciais se o limite de espaço acabar; não apaga arquivos válidos antecipadamente para abrir espaço.
3. Iniciar o backend, conferir integridade do SQLite, heartbeat, lease e acesso restrito à página de um job parcial. O teto da OP930 é 12 horas a partir de `started_at`; `NEXUS_OP930_MAX_SECONDS` pode ajustá-lo entre 1 e 24 horas. O prazo de fila manual permanece inalterado. Agentes 0.2.19 continuam compatíveis.
4. Se um monitor web tiver sido interrompido por reinício, abrir `/jobs/remotos/<id-do-job-remoto>` estando autenticado na mesma identidade e no mesmo agente. Para resultados parciais persistidos por este hotfix, abrir `/jobs/<id-do-job-web>`; o botão **Retomar processamento** permanece disponível durante a retenção. O backend valida identidade, agente, unidade, período e SHA256 antes de entregar os arquivos ao lease da retomada.
5. Rollback do código: parar o serviço, retornar ao commit anterior e iniciar com o mesmo SQLite. O diretório privado pode ser preservado; o código anterior não o usa. Não há alteração de schema a desfazer.

## Job cancelado às 10:00 de 18/12

O job remoto `3d80971f-e9c8-4eab-a639-dc137178ba10` foi cancelado ainda no XML, antes de enviar um artefato final ao backend. Por isso, o botão de retomada por artefatos não pode recuperar **esse** job. O perfil local contém, sem alterações neste diagnóstico, 1.754 checkpoints OP101 e 992 checkpoints XML no escopo `6d7645e81c060497625e7a7c0b27133fabfb11c5882a1fbafd164f83ce32d58f`. Os primeiros foram gravados entre 08:12 e 09:48 e os XML entre 09:48 e 10:00. A validade original é de 24 horas por arquivo; não foi renovada.

Recuperação mais econômica: após atualizar o backend, iniciar uma nova OP930 com **o mesmo agente, domínio SSW, usuário, unidade, data inicial e data final**. Antes de iniciar, confirmar que o hash do escopo calculado por `OP101Checkpoint` para esses seis campos coincide com o diretório acima; se não coincidir, interromper e conferir os parâmetros. A extração OP930 e a base de volume precisam ser recriadas, pois o diretório temporário da execução cancelada não foi preservado. A OP101 reutilizará somente checkpoints íntegros e ainda válidos do escopo correspondente; o XML reutilizará somente ZIPs íntegros do mesmo CTRC e sequencial. Não misturar escopos nem usar checkpoints expirados. Conferir a auditoria e a cobertura antes de publicar.
