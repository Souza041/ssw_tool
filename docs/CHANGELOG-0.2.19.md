# Nexus Local Agent 0.2.19

- OP101 confirma uma sequência de três erros HTTP 503 com novas consultas limitadas antes de interromper; mantém o bloqueio para indisponibilidade persistente, HTTP 407, autenticação inválida e perda de lease.
- Preserva checkpoints expirados para auditoria sem reutilizá-los ou estender sua validade. Checkpoints válidos continuam isolados por agente, identidade, unidade e período.
- Permite retomar o fluxo OP930 a partir de auditoria parcial e volume íntegros, pulando a extração concluída; reaproveita os checkpoints OP101 do mesmo escopo.
- A página da execução parcial recuperável oferece **Retomar processamento** enquanto os artefatos originais estão disponíveis. O agente recebe os arquivos por lease, com vínculo de usuário, dispositivo, unidade, período e SHA256; extrações incompletas não recebem essa opção.
- Grava o Excel de volume em fluxo, preservando colunas e valores; na retomada, copia o arquivo verificado sem regravá-lo.
- A tela de processamento mostra etapa, progresso, contadores e tempo decorrido. Os horários exibidos dos logs usam o recebimento no servidor; o horário original do agente permanece na auditoria.
- Preserva AppId, diretório de instalação, tokens DPAPI, proxy, OC52, OP380, GCE, regras financeiras e publicação com pendências da 0.2.18.
