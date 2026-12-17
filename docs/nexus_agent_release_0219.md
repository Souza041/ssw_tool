# Preparação OP930 / Nexus Local Agent 0.2.19

Instalador reconstruído: `dist/installer/0.2.19/NexusAgentSetup-0.2.19.exe`,
375.828.591 bytes, SHA256
`fc0eeaaee2b77eb40b89692b1a80510cde092d37dde18d52fc83aa46dcdafcc5`.
Assinatura Authenticode: `NotSigned`. Não foi instalado ou publicado.

## Evidência e retomada de 17/12/2026

No job iniciado às 14:03, o log local registra `HTTPError` 503 em `/bin/ssw0385`
às 14:40:05 e 14:40:49 e em `/bin/ssw0053` às 14:40:48 (`models.py:1024`).
O circuito anterior interrompia no terceiro CTRC distinto antes da segunda
passagem lógica. A origem exata do HTTP 503 dentro do SSW não está nos logs.

O diretório local contém 322 checkpoints OP101 gerados por volta de 14:40 em
um escopo e 329 da execução da manhã em outro escopo. Há 300 nomes de CTRC
em comum, mas o escopo não coincide; reutilizar o resultado da manhã sem
comprovar agente, identidade, unidade e período poderia ocultar uma ocorrência
efetiva nova. A validade de 24 horas não foi estendida e os arquivos não
foram apagados. O diretório temporário da extração de 14h já não está no
perfil do agente. O resultado parcial e o volume só podem ser retomados se o
arquivo de resultado daquele job estiver disponível no servidor ou em cópia
íntegra. A execução atual não foi retomada nem publicada nesta preparação.

Procedimento de recuperação, **sem repetir a extração OP930**:

1. Localizar o resultado do próprio job `b88deb40-2933-4dd1-87ce-5d2aaa2ee755`, baixar seu ZIP e verificar o digest registrado pelo backend. Extrair apenas `incidentes_op930_parcial.xlsx` e `volume_ctrcs_op930.xlsx` em diretório privado. Se o ZIP não estiver disponível, interromper este procedimento: os checkpoints OP101 sozinhos não recompõem as 1.436 linhas da extração e os 77.804 CTRCs de volume.
2. Verificar que a auditoria contém exatamente 1.436 linhas, o volume contém 77.804 CTRCs distintos e que os períodos e grupos do job correspondem aos arquivos. Preservar os originais e registrar SHA256 antes da retomada. Não substituir valores desconhecidos por zero.
3. No agente atualizado e autenticado na **mesma** identidade SSW, unidade e período do job, chamar `executar_incidentes_op930` com `resume_audit`, `resume_volume`, `expected_records=1436` e `expected_volume=77804`, além dos checkpoints OP101/XML do mesmo escopo. A função valida contagens, CTRCs presentes e unicidade do volume; pula a extração e copia os dois arquivos verificados sem regravar o volume. Ela consulta apenas CTRCs sem checkpoint válido e prossegue ao XML somente após concluir a OP101. Não usar checkpoints de outro escopo.
4. Antes de publicar, conferir o arquivo final contra os 1.436 registros de origem, o conjunto de CTRCs, os valores financeiros conhecidos e as pendências. Se a OP101 ou o XML interromperem por falha sistêmica, manter apenas o resultado parcial; se completar com falhas pontuais de XML, aplicar a regra de `CONCLUÍDO COM PENDÊNCIAS` existente.

Para execuções produzidas com o backend atualizado, a página do job parcial
mostra **Retomar processamento** se a extração terminou sem falhas e os dois
artefatos continuam disponíveis. O botão enfileira uma única retomada na
mesma sessão, agente, identidade, unidade e período. O agente baixa os arquivos
via lease e verifica SHA256 antes da OP101. O resultado original fica no
servidor por duas horas e está em memória temporária: reiniciar o backend ou
deixar esse prazo expirar torna o botão indisponível. A execução de 14h foi
produzida pela versão anterior, sem metadados persistidos de vínculo e período
para o botão; a atualização do backend não consegue comprovar esses campos
retroativamente. Para esse job, usar os arquivos previamente baixados e a
entrada controlada do passo 3. Não há recuperação segura da base original
apenas com os checkpoints disponíveis localmente.

## Compatibilidade

AppId e diretório por usuário permanecem os mesmos da 0.2.18. A atualização
substitui o executável e mantém configuração, identidade, token DPAPI, proxy,
checkpoints, agendamentos e arquivos do perfil. Não há alteração de schema,
allowlist ou dependência do backend. Atualizar o backend com a lógica de
apresentação cronológica antes de distribuir o agente; agentes 0.2.18
continuam aceitos durante a transição. Nenhuma migration é necessária.
