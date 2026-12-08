# Nexus Local Agent 0.2.11

- A OP930 mantém o lote ativo durante falhas transitórias de comunicação enquanto o lease permite recuperação. O agente registra etapa, job, endpoint sanitizado, status HTTP e categoria da falha.
- As consultas de leitura da OP101 têm tentativas limitadas. Um relatório parcial é identificado na auditoria e não substitui o dashboard.
- A retomada da OP930 reaproveita as consultas OP101 registradas pelo mesmo agente para a mesma identidade, unidade e período. O checkpoint no Windows usa DPAPI e pode ser retomado por até 24 horas.
- O backend aplica tolerância limitada a bloqueios na configuração da conexão e no início de transações SQLite. Corpos de transação e commits não são repetidos automaticamente.

A atualização é opcional. O backend aceita o contrato da 0.2.10. O novo agente é necessário para os diagnósticos e a retomada local da OP930. A instalação mantém o pareamento, o proxy, as credenciais do Windows e as permissões existentes.
