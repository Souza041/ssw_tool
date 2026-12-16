# Estabilização posterior à 0.2.16

## Incidente OP930 em produção

A aba `AUDITORIA` do arquivo entregue contém 1.801 linhas. Todas têm `STATUS_OP101=OK`.
O download XML terminou com 1.785 `OK`, 12 `ERRO` e 4 `ERRO_CACHE`. As 16 linhas
pendentes correspondem a 12 pares CTRC/sequencial distintos. O parser registrou
1.267 `OK`, 518 `CACHE` e 16 `IGNORADO_DOWNLOAD`; por isso o contador de erros de
leitura era zero. Todas as pendências têm `ERRO_DOWNLOAD_XML=Falha no download XML
(internal).` e valor de carga XML ausente. As chaves CTRC/sequencial passam a
validação local. Não há evidência de indisponibilidade legítima no SSW.

Os logs locais com `excecao`, `causa` e `origem` não estão disponíveis. O XLSX
não distingue resposta HTML/vazia, ZIP inválido e falha local. Essa causa interna
específica permanece indeterminada. A auditoria parcial não deve ser publicada.

## Cobertura e retomada

`COBERTURA_XML` diferencia processamento, ausência comprovada, não aplicável,
falha de comunicação, falha de parser e causa desconhecida. Somente HTTP 204
explícito do SSW comprova ausência. Ausências comprovadas permitem concluir a
execução quando OP101 e extração estão íntegros; qualquer falha técnica ou causa
desconhecida mantém o dashboard anterior. O valor total de carga é omitido quando
há XML comprovadamente indisponível, e o dashboard exibe a limitação de cobertura.

`operations.incidentes.recovery.recuperar_xmls_pendentes` lê uma auditoria
existente, reconsulta apenas linhas XML pendentes, conserva as outras linhas e
gera um novo XLSX sem alterar a origem. Aceita CTRCs repetidos, verifica o total
esperado e exige comprovação externa da integridade da extração original. Não
publica automaticamente. Um ensaio sem SSW sobre o arquivo real selecionou as
16 linhas, com 12 CTRCs distintos, e preservou as 1.801 linhas. A recuperação
efetiva depende de acesso autorizado ao SSW e do manifesto/log da extração para
liberar uma publicação segura. Os XMLs e checkpoints locais ainda podem acelerar
a retomada se estiverem no dispositivo original; o XLSX sozinho não os contém.

## Outros problemas

O GCE manual agora usa a mesma autorização operacional no botão e no endpoint.
O perfil operacional é sincronizado para dispositivos antigos ativos, preservando
remoções explícitas e bloqueios. A sessão remota Nexus é persistida no SQLite do
backend por hash do identificador de cookie, com expiração e revogação; o Chromium
SSW continua local. Logs carregam instantes de geração e recebimento e exibem um
único horário. O resultado OP930 informa publicação e cobertura.

## Implantação futura

Atualizar primeiro o backend: a inicialização de `LocalAgentRepository` cria a
tabela `nexus_web_remote_sessions` e acrescenta `event_at` à tabela de logs.
Usar backup consistente do SQLite antes dessa atualização. Agentes antigos podem
omitir `event_at` e continuam usando os contratos anteriores; a API permanece
compatível. A classificação de ausência HTTP 204, os logs na origem e a rotina de
recuperação XML ficam no código do agente Windows e exigem instalador posterior.
Este trabalho não gera instalador nem executa migração, publicação ou automação
em produção.
