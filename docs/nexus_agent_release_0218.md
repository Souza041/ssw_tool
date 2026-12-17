# Preparação Nexus Local Agent 0.2.18

Base: `a04fb261429964f381157e5446394f65c3e8eb05` (produção 0.2.17).
Artefato de homologação: `C:\Users\Dhionatas T.I\Desktop\ssw_tool_multiuser\build\homologacao-0.2.18\NexusAgentSetup-0.2.18.exe`.
Tamanho: 375.821.944 bytes. SHA256:
`bbe19cad95369abdd7dbbab24b5bdff88b4720f79a151f00c9db5cddf525865c`.
Assinatura Authenticode: `NotSigned`. O pacote contém QtNetwork, QtWidgets,
QtGui, Chromium headless, driver Playwright e componentes TLS. Não foi
publicado no catálogo nem instalado sobre o agente operacional.

## Compatibilidade

O AppId `{C80DEBF4-04D8-4D5D-961B-C6007B7F2CB2}` e o diretório por usuário
`{localappdata}\Programs\Nexus Local Agent` não mudam. O instalador substitui
somente o executável. Configuração, token DPAPI, proxy, identidade, agendamentos
e checkpoints ficam no perfil do usuário. O formato dos checkpoints 0.2.17
permanece aceito; a validade original de 24 horas não é estendida. Não há
migration de schema, dependência nova nem alteração das allowlists da 0.2.17.
Agentes antigos continuam compatíveis com o backend atualizado, mas não recebem
a tolerância ao ProxyError até a atualização do executável.

## Atualização preparada da VPS

1. Conferir que a revisão de produção é exatamente `a04fb261429964f381157e5446394f65c3e8eb05`, que ela é ancestral do commit aprovado e que a árvore está limpa. Drenar a fila e aguardar jobs com lease ativo. Não reiniciar um job OP930 incompleto automaticamente.
2. Parar `ssw_web`. Fazer backup consistente do banco SQLite com `sqlite3.Connection.backup` em diretório privado, modo `0600`; verificar `PRAGMA integrity_check` no original e na cópia e registrar SHA256. Manter backup e configuração privada fora do checkout. O procedimento da 0.2.17 em `docs/nexus_agent_release_0217.md` contém o exemplo de backup da VPS.
3. Avançar o checkout por fast forward até o commit aprovado. Instalar somente as dependências já travadas em `requirements.txt`, sem editar as allowlists, credenciais ou a chave corporativa. Não executar migration: o schema da 0.2.17 é o schema esperado. Verificar `PRAGMA integrity_check` e as tabelas/colunas existentes.
4. Iniciar `ssw_web`; verificar supervisor, endpoint de saúde, polling sem escrita quando permissões não mudam, heartbeat, logs, dashboard, revogação e um agente 0.2.17. Atualizar agentes para 0.2.18 somente após homologar o instalador e a compatibilidade do upgrade.
5. Rollback: parar serviço e fila, voltar o código ao commit `a04fb261429964f381157e5446394f65c3e8eb05` e iniciar com o mesmo SQLite, pois não houve alteração de schema. Em caso de corrupção, preservar cópia do banco posterior e restaurar o backup consistente, reconciliando jobs, tokens e sessões criados depois dele antes de reabrir a fila.

## Retomada da OP930 de 17/12/2026

O job `f4efe2d9-c004-4ab8-82b9-0b5684bc4002` parou na OP101. Há 329
checkpoints OP101 no escopo atualizado às 08:16, todos descriptografados e com
estrutura válida em verificação somente leitura. A base e o volume extraídos
estavam no diretório temporário removido no encerramento do handler. Não há
auditoria completa publicável nem recuperação integral sem nova extração OP930.
Preservar os checkpoints no perfil do usuário. Com conectividade/lease estáveis,
iniciar uma nova execução com o mesmo agente, domínio, usuário SSW, unidade e
período. A extração OP930 será refeita; as consultas OP101 com checkpoint válido
serão reutilizadas. Conferir o total de linhas, a identidade das ocorrências,
as métricas de cache e a cobertura XML antes de qualquer publicação. O código
expira checkpoints após 24 horas; após o prazo, não alegar reaproveitamento.
Não executar a retomada durante o preparo da release.

## Evidência e limite

No teste instrumentado, cinco ocorrências de dois CTRCs geraram seis chamadas
HTTP simuladas (GET, POST P1, POST O por CTRC), preservando as cinco linhas.
O diagnóstico Windows aponta `ProxyError` no heartbeat e o cancelamento local
subsequente. O diagnóstico da VPS desse job ainda é necessário para atribuir
eventual parcela causal à contenção SQLite e medir latências de GCE e dashboard
em produção. Benchmarks locais não substituem homologação na VPS e no Windows
operacional.

## Revisão funcional da OP930

Desde a implementação inicial `e9ac048`, `tratar_op930` filtra ocorrências
monitoradas antes da OP101. Esse filtro identifica apenas candidatos. A visão
anterior do dashboard continuava usando o código da linha original da OP930,
mesmo após a OP101 identificar um evento posterior. Agora o parser escolhe a
última ocorrência com código sobre o histórico completo, ordenado por horário
do evento, inclusão e ordem estável do SSW. Instruções sem código continuam no
histórico e não definem o estado operacional. As cinco colunas de histórico da
auditoria permanecem; checkpoints novos guardam todo o histórico consultado.

O dashboard exibe um CTRC uma vez quando a última ocorrência confirmada é
monitorada. A auditoria conserva todas as linhas originais e as regras de
débito continuam usando o código original do relatório. A carga conhecida é
somada uma vez por CTRC com valor coerente; conflito ou XML pendente é indicado
como cobertura parcial. Filtros de ocorrência, débito e tipo de operação
restringem o numerador. Período pela emissão, grupo, cliente, unidade e produto
restringem também o volume quando a dimensão existe; caso contrário o índice
fica indisponível com explicação na interface. Não foram eliminados downloads
XML de CTRCs fora da visão ativa, porque a auditoria e a análise financeira
ainda precisam desses dados.

Na auditoria local de 16/12, a leitura antiga por linha somava 1.801 registros,
1.279 CTRCs e R$ 6.121.857,98 de valores conhecidos. A visão operacional nova
identificou 217 CTRCs com última ocorrência monitorada e R$ 783.358,90 de
valores conhecidos por CTRC, com cobertura parcial. É uma comparação local,
sem publicação. A auditoria 0.2.17 e os 329 checkpoints antigos retêm somente
as primeiras cinco linhas OP101. Isso basta para reclassificar um CTRC quando
uma ocorrência efetiva aparece entre elas, mas não comprova a classificação
dos casos com cinco instruções recentes sem código ou código mal interpretado.
Esses casos exigem nova consulta OP101 para validação definitiva; não renovar
artificialmente checkpoints expirados nem alterar bases publicadas neste preparo.
