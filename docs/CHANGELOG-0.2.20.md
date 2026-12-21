# Nexus Local Agent 0.2.20

- OP930 conserva um workspace por job no perfil local, com extração, volume, base, resultado OP101, XMLs, auditoria e ZIP de entrega. Arquivos de etapa só são reutilizados após verificação de SHA256 e escopo; os checkpoints OP101/XML existentes permanecem intocados.
- Heartbeat e envio de logs usam conexões independentes do processamento e do upload. Falhas transitórias deixam a execução em reconexão ou pausa; a retomada exige reconciliação autenticada do mesmo job e rotação do lease. Cancelamento, revogação, HTTP 407 e teto de 12 horas continuam bloqueando a execução.
- Logs locais têm outbox persistente e identificadores deduplicados no backend. Progresso, token DPAPI, payload e confirmação final sobrevivem ao reinício. Uploads repetidos são verificados por SHA256; a conclusão só é enviada depois do aceite dos logs.
- O painel distingue execução, reconexão, pausa e retomada. Requisições lentas de agente e backend passam a compartilhar um identificador sanitizado para correlação com Nginx e fases do SQLite.
- Agentes 0.2.19 conservam o tratamento anterior de lease expirado durante a transição. AppId, diretório, proxy, tokens DPAPI, permissões, OC52, OP380, OP001, LG POD, GCE e regras financeiras não mudam.
