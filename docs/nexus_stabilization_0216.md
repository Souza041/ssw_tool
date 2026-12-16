# Estabilização posterior à 0.2.16

## Incidente OP930 em produção

A aba `AUDITORIA` do arquivo entregue contém 1.801 linhas. Todas têm `STATUS_OP101=OK`.
O download XML terminou com 1.785 `OK`, 12 `ERRO` e 4 `ERRO_CACHE`. As 16 linhas
pendentes correspondem a 12 pares CTRC/sequencial distintos. O parser registrou
1.267 `OK`, 518 `CACHE` e 16 `IGNORADO_DOWNLOAD`; por isso o contador de erros de
leitura era zero. Todas as pendências têm `ERRO_DOWNLOAD_XML=Falha no download XML
(internal).` e valor de carga XML ausente. As chaves CTRC/sequencial passam a
validação local. Nas 16 linhas, `NRO_CTE=0`, série e chave CT-e estão ausentes;
nenhuma das 1.785 linhas processadas tem `NRO_CTE=0`. Isso é correlação, não prova
da resposta nem da exceção original do SSW.

O diagnóstico local citado no pedido ainda não está acessível. Os logs locais
com `excecao`, `causa` e `origem` também não estão disponíveis. O XLSX
não distingue resposta HTML/vazia, ZIP inválido e falha local. Essa causa interna
específica permanece indeterminada. A publicação da auditoria atual depende da
comprovação da extração e da planilha de volume da mesma execução.
O agente agora grava classe e origem sanitizadas da exceção na auditoria futura;
isso não recupera retroativamente a exceção do job de 16/12/2026.

## Cobertura e retomada

O commit `55941fd` introduziu o bloqueio por qualquer erro XML; antes dele,
falhas pontuais de download não impediam a publicação. A regra restaurada conclui
com pendências quando extração e OP101 estão completas, as linhas de origem são
preservadas, o loop XML chega ao fim e todas as pendências são de download.
Interrupção, falha de parser, sequencial ausente e inconsistência estrutural
bloqueiam. Não há percentual de tolerância. `COBERTURA_XML` distingue as causas,
e o dashboard omite o total financeiro quando há XML pendente ou indisponível.

`operations.incidentes.recovery.recuperar_xmls_pendentes` lê uma auditoria
existente, reconsulta apenas linhas XML pendentes, conserva as outras linhas e
gera um novo XLSX sem alterar a origem. Aceita CTRCs repetidos, verifica o total
esperado e exige comprovação externa da integridade da extração original. Não
publica automaticamente. Um ensaio sem SSW sobre o arquivo real selecionou as
16 linhas, com 12 CTRCs distintos, e preservou as 1.801 linhas. A recuperação
efetiva depende de acesso autorizado ao SSW e do manifesto/log da extração para
liberar uma publicação segura. Os XMLs e checkpoints locais ainda podem acelerar
a retomada se estiverem no dispositivo original; o XLSX sozinho não os contém.
`preparar_publicacao_existente` recria a auditoria com cobertura atualizada a
partir da auditoria e do volume da mesma execução, após comprovação de extração
e conclusão XML. A base OP930 inicial é opcional e permite comparar a identidade
das linhas; sua ausência não exige repetir a automação. A função não consulta
SSW nem publica.

A auditoria atual contém linhas de 11 dos 15 grupos configurados. Magazine,
Muller, Penske e Samsung podem estar sem dados ou ter falhado; o XLSX não permite
decidir. Faltam a planilha de volume e o manifesto/log de extração. A base OP930
inicial permitiria uma verificação adicional de identidade. Nenhum snapshot de
produção foi alterado.
Uma verificação somente leitura da auditoria atual mostra última linha XML `OK`,
1.801 OP101 `OK`, cobertura 1.785 processadas/16 pendentes e nenhuma pendência de
parser; portanto a regra XML de publicação é satisfeita **se** a extração dos
15 grupos for comprovada. Os 16 valores XML permanecem desconhecidos.

Procedimento para a execução de 16/12/2026, após obter essas evidências:

1. Preservar os arquivos originais e registrar seus SHA256. Conferir no log os
   15 resultados de grupo, com zero falhas de extração; para os quatro grupos sem
   linhas, conferir a resposta explícita `sem dados`. Confirmar o fim do loop XML
   e as contagens de 1.801 linhas em todas as etapas.
2. Passar os caminhos da auditoria e `volume_ctrcs_op930.xlsx` a
   `preparar_publicacao_existente` com `base_original=None` (ou a base inicial,
   se disponível),
   `expected_rows=1801`, `extraction_verified=True` e
   `download_finished_verified=True`. A função confere identidade das linhas,
   OP101, cobertura XML e volume, e gera cópia com indicadores corrigidos.
3. Após atualização do backend e revisão da cópia, usar o fluxo autorizado de
   publicação do par auditoria/volume. A rotina de preparação nunca publica.
4. Se for necessário completar os 12 XMLs depois, executar
   `recuperar_xmls_pendentes` com a auditoria preservada e sessão SSW autorizada.
   Só as 16 linhas são consultadas; os 1.785 resultados XML e 1.801 OP101 são
   reaproveitados. Checkpoints e diretórios temporários anteriores são opcionais.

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
