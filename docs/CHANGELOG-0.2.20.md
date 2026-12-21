# Nexus Local Agent 0.2.20

- OP930 conserva um workspace por job no perfil local, com extração, volume, base, resultado OP101, XMLs, auditoria e ZIP de entrega. Arquivos de etapa só são reutilizados após verificação de SHA256 e escopo; os checkpoints OP101/XML existentes permanecem intocados.
- Heartbeat e envio de logs usam conexões independentes do processamento e do upload. Falhas transitórias deixam a execução em reconexão ou pausa; a retomada exige reconciliação autenticada do mesmo job e rotação do lease. Cancelamento, revogação, HTTP 407 e teto de 12 horas continuam bloqueando a execução.
- Logs locais têm outbox persistente e identificadores deduplicados no backend. Progresso, token DPAPI, payload e confirmação final sobrevivem ao reinício. Uploads repetidos são verificados por SHA256; a conclusão só é enviada depois do aceite dos logs.
- O painel distingue execução, reconexão, pausa e retomada. Requisições lentas de agente e backend passam a compartilhar um identificador sanitizado para correlação com Nginx e fases do SQLite.
- A OP380 importa cada aba para a unidade identificada, soma acréscimos aos valores consultados no SSW e permite confirmar prévias individualmente ou em conjunto. A gravação exige permissão financeira própria no Access Center e uma segunda autorização explícita por unidade.
- Antes de gravar, o agente reconsulta a grade, orçamento, filial e totais. O formulário é validado e enviado uma única vez; a reconsulta posterior determina a confirmação. Reservas persistentes bloqueiam duplicidades e resultados incertos até conferência. As unidades de um mesmo lote são processadas em sequência pela fila da sessão SSW.
- Acréscimos de uma mesma unidade distribuídos por páginas distintas são bloqueados preventivamente até homologação desse formato de envio no SSW.
- Agentes 0.2.19 conservam o tratamento anterior de lease expirado durante a transição. AppId, diretório, proxy, tokens DPAPI, OC52, OP001, LG POD e GCE permanecem compatíveis.
