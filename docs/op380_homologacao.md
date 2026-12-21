# OP380 · Homologação

> Registro histórico da implementação local anterior à integração 0.2.17.
> Para permissões, versão e deploy atuais, consultar `docs/nexus_agent_release_0218.md`.

O Nexus importa a planilha original, delega somente a consulta ao agente individual e armazena as prévias por unidade. O Access Center controla `ssw.manual.op380`. A confirmação registra a prévia autorizada para auditoria. Nenhum handler desta entrega envia `SRENV` ao SSW.

## Configuração local

O lançador OP380 usa exclusivamente `127.0.0.1:8038` e o banco `temp/op380-homologacao/agent.sqlite3`. Ele ativa as allowlists localmente e limita as permissões a `ssw.manual.op380`, `ssw.manual.op380.authorize`, `ssw.session.close` e `system.ping`. Os processos não iniciam agendadores nem oferecem outras automações. O agente reutiliza a leitura da configuração do proxy e o transporte autenticado existente, com sessão Chromium separada. O HTTP local fica restrito à interface de loopback. O acesso ao SSW continua no Chromium por HTTPS.

```powershell
# Uma vez, se o agente local ainda não estiver provisionado.
python -B -m scripts.homologar_op380 provisionar --usuario dhionata
# Para um agente de laboratório já provisionado, conceda a confirmação da prévia.
python -B -m scripts.homologar_op380 autorizar-previa
# Primeiro terminal
python -B -m scripts.homologar_op380 backend
# Segundo terminal
python -B -m scripts.homologar_op380 agent
```

Abra `http://127.0.0.1:8038/login` e inicie manualmente o login da identidade ROD provisionada. No catálogo, abra **OP380 · Orçamento**, selecione o exercício 2027 e as unidades e importe o XLSX original. Use **Importar e simular** para enfileirar automaticamente as consultas em sequência. Confira os identificadores de orçamento e filial, os avisos, o comparativo e o histórico. Se o SSW devolver outra unidade, a simulação para. Tente autenticar na unidade desejada se o portal usar a filial da sessão como padrão. O encerramento dos dois processos é feito por Ctrl+C.

Os registros usam o banco SQLite já configurado em `NEXUS_LOCAL_AGENT_DB`. O schema aditivo é criado no primeiro acesso autorizado. As tabelas `op380_imports`, `op380_units`, `op380_audit`, `op380_reservations` e `op380_confirmed` formam a migração. As tabelas existentes continuam disponíveis sem conversão. Os valores usados para simulação ficam no SQLite. O XLSX original não é armazenado nem enviado ao agente. A retirada da tarefa das três listas desabilita o acesso e mantém a auditoria existente.

## Evidências e limites

- A planilha original contém seis abas operacionais, cada uma com 125 eventos. Os 12 campos `PREV.` foram lidos com valores calculados. As colunas `REAL`, as bases e os consolidados ficam fora da importação. A fórmula sem cache em coluna operacional bloqueia a unidade.
- A planilha CWB tem três códigos ausentes no SSW, todos com doze valores previstos zerados. Eles agora geram avisos. Um evento ausente com acréscimo diferente de zero bloqueia a unidade. O único evento exclusivo da grade CWB permanece intacto.
- O JavaScript original e o modelo Python reproduziram offline os 3.355 bytes de cada POST histórico 41 e 51.
- A abertura precisa confirmar a unidade solicitada e o rótulo correspondente. A grade deve repetir a mesma sigla no cabeçalho e devolver exercício, orçamento e filial válidos. As seis unidades foram verificadas com fixtures; a captura real cobre CWB. O JavaScript externo de `getFilial` e o encoding de rótulos não ASCII aguardam homologação.
- A aceitação de uma célula materializada pelo servidor e o comportamento concorrente ainda exigem homologação controlada. A escrita permanece inacessível inclusive após a confirmação da prévia. O modelo de gravação com transporte simulado verifica reserva por orçamento, estado incerto e reconsulta integral.
- O bloqueio de resultados incertos sobrevive ao reinício. A resolução operacional desses resultados exigirá uma conferência e um fluxo de liberação antes de abrir a escrita real.

### Reconciliação da grade CWB

| Origem exclusiva | Código | Descrição | Janeiro a dezembro |
| --- | --- | --- | --- |
| Planilha | 5105 | FRETE ADTO COLETA/ENTREGA DE VEICULOS TERCEIROS - | 12 valores `0,00` |
| Planilha | 5128 | ESTADIA E DIARIAS, AGREGADOS TERCEIROS BRASLEVE | 12 valores `0,00` |
| Planilha | 5406 | DESPESAS COM MOTORISTAS DA FROTA | 12 valores `0,00` |
| SSW | 5137 | PRO LABORE | 12 posições vazias nas consultas 32 e 42 |

### JavaScript e serialização

O verificador executa os quatro JavaScripts originais sobre o HTML das consultas 32 e 42, no Chromium com origem fictícia, rede bloqueada e POST retido em memória.

- `sendXML` emite todos os eventos na ordem do XML com `f14` (SEQ) como identificador. A fixture contém `f0` diferente de `f14` e confirma que branco e zero explícito continuam distintos.
- `text_change` materializa uma célula vazia criando um nó de texto. `CurrencyEditControl` formata o valor editado. `fillTable2` recria os inputs apenas para a página visível de até 100 linhas. `ajaxEnvia` inclui um parâmetro anônimo por célula não vazia renderizada. Uma edição não materializa os outros onze meses.
- `calcula` vincula a edição inicial a `totaliza`, que recalcula o mês sem separador de milhar. O replay executa a edição de fevereiro que consta no `act` histórico e recalcula janeiro pela função nativa, sem alterar o valor dessa célula. O gesto original do operador em janeiro não está registrado. Março mantém o texto original.
- A segunda página recria os inputs sem reaplicar `calcula`. A edição pode deixar o total mensal desatualizado. `totaliza` também remove apenas o primeiro ponto, o que pode distorcer valores com dois separadores de milhar. O motor soma a grade inteira com Decimal independentemente da página editada. Antes de qualquer envio controlado, decodifica o corpo e confere os 12 totais, a grade serializada, os identificadores e os campos anônimos da página editada.

### Prévia financeira controlada de um evento

```powershell
$build = (Resolve-Path 'build/homologacao-0.2.12/source/build').Path
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $build 'playwright-browsers'
$python = Join-Path $build 'agent-venv/Scripts/python.exe'
& $python -B -m scripts.validar_op380_offline `
  --scripts 'diagnostics/op380/20261210-094741-881483/scripts-privados' `
  --captura 'diagnostics/op380/20261207-092856-135527' `
  --evento 5089 --mes JAN --acrescimo 0.01
```

O exemplo usa janeiro de um evento antes vazio na captura CWB. Compara todos os bytes do corpo simulado com o JavaScript original e imprime o SHA-256.

### Homologação local com efeito financeiro

Na conta Windows com o agente pareado, execute o comando abaixo a partir da raiz do repositório. Use o mesmo Python e a mesma configuração de Chromium do exemplo offline. Se o pareamento antigo não guardar a identidade, informe somente seu usuário ROD no terminal. O transporte confirma essa identidade no login manual do SSW.

```powershell
& $python -B -m scripts.homologar_op380_financeiro --verificar
```

A verificação reconcilia por leitura o registro existente de CWB/2027 e consulta CWB/2030, sem parâmetros de replicação. `CONFIRMADA` indica correspondência da grade inteira. `ALVO_CONFERE_GRADE_DIVERGENTE` indica que o evento, o SEQ e o valor previstos conferem, mas a grade ou os totais diferem. Esse estado não identifica o autor das diferenças. A verificação não modifica o registro DPAPI de 2027.

Quando o SSW grava um mês de um evento antes totalmente vazio, preenche os demais meses desse evento com zero. A conferência aplica essa regra ao estado esperado e identifica cada linha por código do evento e SEQ, independentemente da ordem devolvida. Fora do evento materializado, vazio e zero continuam distintos. Os registros antigos guardam a grade anterior e a previsão. A confirmação integral requer também a grade observada após a gravação.

Use o comando de envio apenas após o SSW confirmar o orçamento existente para CWB/2030 e apresentar sua prévia válida:

```powershell
& $python -B -m scripts.homologar_op380_financeiro --executar
```

O comando abre o Chromium para login manual em CWB. A operação aceita apenas CWB/2030, evento 5089, janeiro inicialmente vazio e acréscimo fixo de R$ 0,01. Orçamento, código da filial e SEQ vêm do SSW e aparecem na prévia. Confira-os e digite a frase apresentada no terminal. Após a confirmação, o comando consulta novamente a grade e só prossegue se os identificadores, a grade, os totais e o corpo preparado permanecerem idênticos. Antes do envio, grava uma reserva DPAPI exclusiva para 2030. A rotina faz um POST sem retry e sem seguir redirecionamentos. A reconsulta compara todas as células por evento e SEQ, além dos totais, mesmo se o SSW devolver as linhas em outra ordem. O registro impede nova tentativa na mesma conta Windows, inclusive após reinício.

Se houver interrupção ou resultado incerto, use somente a conferência de leitura e preserve o registro:

```powershell
& $python -B -m scripts.homologar_op380_financeiro --conferir
```

Faça a homologação a partir de uma única estação e durante uma janela sem edição concorrente no SSW. As consultas e a reserva local não constituem controle de versão no servidor entre a última leitura e o POST. A interface web, a fila do agente e o modo de planilha permanecem sem gravação.

### Planilha original completa sem rede

```powershell
$book = Join-Path $env:USERPROFILE 'Downloads/ROD - Orçamento 2027 - Unidades v4.xlsx'
& $python -B -m scripts.homologar_op380_financeiro --planilha $book `
  --captura 'diagnostics/op380/20261207-092856-135527'
```

O comando lê as seis abas originais, verifica a soma de cada mês e valida o corpo de todas as páginas. CWB usa a grade histórica capturada. MTZ, JOI, GRU, POA e FRT usam grades sintéticas, pois não há capturas locais dessas unidades.

## Atualização 0.2.21 · lançamento integral

O bloqueio de acréscimos em páginas distintas foi removido. O `sendXML` original percorre todos os registros do XML `srxml` ao montar `act`; `fillTable2(page)` só recria os inputs da página visível (`rpp=100`). Assim, um operador que edita a primeira e a segunda página e aciona Gravar envia um único POST com a grade inteira. O Nexus reproduz esse fluxo: um POST por unidade, células inalteradas com o texto devolvido pelo SSW, campos anônimos da última página editada e totais recalculados com Decimal. O Nexus não divide o envio, mas não presume atomicidade no servidor: a reconsulta integral decide o estado, aplicação parcial fica `DIVERGENTE`, a reserva por orçamento permanece e não há reenvio automático. A idempotência por importação continua impedindo uma nova soma da mesma planilha. A validação offline da planilha original executa o ciclo completo nas seis unidades (todas ocupam as duas páginas). O teste mínimo no SSW real está em `docs/release-0.2.21-op380-integral.md`.

## Atualização 0.2.20 · gravação financeira

A homologação controlada CWB/2030 descrita abaixo encerrou a tentativa do evento 5089. O evento 5091 foi alterado manualmente pelo operador e foi excluído da comparação automatizada somente mediante declaração documentada; não representa lançamento do Nexus. A gravação no Nexus agora exige `ssw.manual.op380.write` nas allowlists da VPS e do agente, concessão explícita no Access Center, confirmação anterior da prévia e uma segunda autorização digitada por unidade. Não há concessão automática do escopo financeiro. O agente 0.2.19 segue apto às outras tarefas, mas não anuncia a capacidade de gravação.

A escrita reconsulta grade e totais, rejeita alterações detectadas, usa um POST sem retry e confere o resultado por orçamento, filial, exercício, evento/SEQ, células e totais. Uma resposta incerta mantém a reserva até conferência. Acréscimos em páginas distintas da mesma unidade são bloqueados preventivamente: a homologação real comprovou o formulário de uma página, e não há prova de materialização segura para múltiplas páginas. As tabelas SQLite existentes são reutilizadas; nenhuma migration de schema é necessária. Consulte `docs/release-0.2.20-financeiro.md` para a atualização operacional.

## Histórico · Budget Center e agente 0.2.12

### Fechamento da tentativa financeira CWB/2030

Em 10/12/2026, a reconsulta real confirmou o acréscimo de R$ 0,01 em JAN no evento 5089/SEQ 5089. O evento 5091/SEQ 5091 também retornou R$ 0,01 em JAN e zeros nos outros meses. O operador confirmou que lançou 5091 manualmente para verificar a materialização dos zeros. A reconciliação aplicou somente essa intervenção externa conhecida à previsão da tentativa 5089; a grade inteira e os totais passaram sem outras divergências. O registro original da tentativa, a grade real e a declaração da intervenção permanecem em arquivos DPAPI distintos na estação. Esta homologação controlada de 2030 está encerrada.

O comparador financeiro produtivo continua exigindo identidade de orçamento, evento/SEQ, cada célula e todos os totais. A conclusão acima não autoriza escrita pela interface Nexus. `ssw.manual.op380.write` continua fora das allowlists e não há rota nem handler de gravação nesta release. A liberação produtiva exige autorização explícita e implementação/homologação próprias.

O upload identifica as abas do exercício, mantém a seleção de unidades e, ao confirmar, enfileira uma consulta por unidade. Todos os jobs da importação utilizam a mesma chave de concorrência da sessão SSW. O agente recebe um job por vez e confirma unidade e exercício na resposta. A fila permanece disponível se a aba do navegador for fechada. A OP380 tem até 15 minutos para iniciar cada consulta enfileirada e não recoloca automaticamente uma consulta com lease perdido. **Simular unidades pendentes** permite retomar as consultas elegíveis sem repetir as prévias válidas.

O comparativo lista acréscimos da planilha, inclusive valores sem contrapartida no SSW. A matriz contém todos os eventos da grade consultada, inclusive eventos sem acréscimo e eventos exclusivos do SSW. Os indicadores somam a grade de cada unidade disponível, com cobertura informada. Valores sem evento correspondente aparecem nas divergências e ficam fora do total final previsto. Célula vazia e zero explícito permanecem distintos na matriz e nas comparações de integridade. O gráfico mostra os valores finais previstos por mês. Nenhum valor calculado na tela é aceito do navegador para autorização.

### Permissões e compatibilidade

| Escopo | Uso | Configuração |
| --- | --- | --- |
| `ssw.manual.op380` | Importar, consultar, simular e exportar a própria auditoria | Acrescentar às três allowlists existentes e conceder individualmente no Access Center |
| `ssw.manual.op380.authorize` | Confirmar a prévia registrada na auditoria | Acrescentar apenas a `NEXUS_LOCAL_AGENT_ALLOWED_TASKS` e `NEXUS_LOCAL_AGENT_PAIRED_TASKS` e conceder individualmente |
| `ssw.manual.op380.write` | Escopo reservado para eventual gravação validada | Manter fora das allowlists. Não existe handler nem rota de gravação nesta release |

A versão 0.2.12 anuncia a capacidade de consulta OP380. Agentes anteriores sem a capacidade mantêm as outras operações e a tela indica que é preciso conferir o agente antes de retomar o lote. Os escopos de autorização e gravação não representam handlers do Windows. A autorização atual registra somente o hash da prévia e serve à auditoria. Uma versão com gravação terá de exigir nova autorização com escopo financeiro e habilitação explícita no backend e no agente. Não conceda leitura ou autorização sem verificar a identidade. Preserve todas as permissões de outras tarefas e a configuração homologada de proxy. O instalador mantém o perfil Windows e o DPAPI existentes.

### Diagnóstico passivo e homologação financeira bloqueada

Em uma estação autorizada, capture somente a navegação manual de consulta. Nenhuma etapa exige acionar Gravar na página online.

```powershell
$agentBuild = (Resolve-Path 'build/homologacao-0.2.12/source/build').Path
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $agentBuild 'playwright-browsers'
$python = Join-Path $agentBuild 'agent-venv/Scripts/python.exe'
& $python -B -m scripts.capturar_op380 --recursos-estaticos
```

O Chromium abre `https://tms.ssw.inf.br/bin/ssw0422`. Autentique-se manualmente, abra OP380 e consulte uma unidade e um exercício. Aguarde a confirmação das quatro famílias de scripts e feche o Chromium ou pressione Ctrl+C no terminal. Anote o diretório exibido em `Capturando em`. Na mesma conta Windows, extraia os scripts em seguida:

```powershell
$capture = 'diagnostics/op380/PASTA_EXIBIDA_NA_CAPTURA'
& $python -B -m scripts.capturar_op380 --extrair-scripts $capture
```

A coleta passiva observa somente respostas de scripts conhecidos, incluindo versões mais novas com o mesmo nome base, no domínio SSW. O modo ignora POSTs, formulários e cabeçalhos, inclusive durante o login. Os corpos JavaScript ficam protegidos por DPAPI. A extração local confere o SHA-256 e rejeita corpos conflitantes para o mesmo arquivo. Analise os scripts e uma fixture HTML/XML anonimizada em um Chromium sem acesso à rede, com nomes de unidades, códigos e valores sintéticos. Mantenha scripts brutos, corpos privados e dados reais na estação autorizada.

1. Identifique no JavaScript a rotina chamada pelo botão Gravar e o ponto de construção do corpo. Use o breakpoint no envio com a página estritamente local e rede indisponível. Inspecione o corpo preparado sem liberar a chamada.
2. Execute o verificador offline acima para repetir a comparação byte a byte e os casos de paginação, materialização e divergência de total.
3. Verifique se existe revisão da grade, ETag ou outro mecanismo de concorrência aceito pelo servidor. A captura atual não evidencia controle de versão ou atualização condicional. O bloqueio local não protege o intervalo entre a última leitura e uma edição externa no portal.
4. Só após esclarecer esses pontos, revisar o modo de gravação para uma unidade, um evento, um mês e um acréscimo autorizado. Compare grades inteiras antes e depois. Uma falha após o envio exige reconciliação por consulta, nunca uma nova soma. O modo financeiro está bloqueado até essa validação. Não autorize um lançamento manual como substituto desse teste offline.

### Dados e atualização na VPS

As tabelas OP380 são criadas por `CREATE TABLE IF NOT EXISTS` no SQLite existente. O XLSX não é armazenado. Valores da planilha, grades e auditoria ficam no SQLite persistente, incluindo os resultados da fila, e seguem a política de retenção definida pela área financeira. Restrinja acesso ao banco e ao backup, mantenha os CSVs e as capturas de diagnóstico em armazenamento privado e evite copiar snapshots para logs ou diretórios servidos por HTTP. A release não apaga o histórico nem define um prazo de retenção sem aprovação. O upload verifica extensão, 12 MiB de entrada compactada, estrutura ZIP e limites de expansão e de dimensões. Consultas de grade são transportadas no limite de resultado já configurado no backend. O limite local de 256 KiB cobre a homologação de seis grades individuais. O limite vigente da VPS deve comportar a maior grade esperada, nunca o lote inteiro em um resultado.

O artefato nexus-0.2.12-desde-b61b5f4.patch contém a OP380 sobre a revisão de release 0.2.11 (b61b5f4c905fbe9b9004f8b6f2a3a3c65d64b032), que inclui a correção de estabilidade. Aplique-o somente sobre essa revisão em checkout limpo. Se a VPS estiver em outra revisão, verifique o histórico e integre os commits aprovados antes de executar estes passos. Os caminhos abaixo seguem o serviço `ssw_web` documentado. Confirme no ambiente o caminho do checkout e o diretório do Release Center antes de transferir.

```powershell
$release = (Resolve-Path build/homologacao-0.2.12).Path
$installer = Join-Path $release 'NexusAgentSetup-0.2.12.exe'
Get-FileHash -Algorithm SHA256 -LiteralPath $installer
Get-AuthenticodeSignature -LiteralPath $installer
# Após aprovação e assinatura, se exigida pela política, use o SHA-256 do arquivo publicado.
$vps = 'automacao@HOST_DA_VPS'
ssh $vps 'install -d -m 0700 "$HOME/nexus-release-0212"'
scp $installer "$release/nexus-0.2.12-desde-b61b5f4.patch" "$release/CHANGELOG-0.2.12.md" "${vps}:nexus-release-0212/"
```

```bash
set -eu
cd /home/automacao/bots/ssw_tool
release="$HOME/nexus-release-0212"
python=/home/automacao/venv/bin/python
test "$(git rev-parse HEAD)" = b61b5f4c905fbe9b9004f8b6f2a3a3c65d64b032
test -z "$(git status --porcelain)"
git apply --check "$release/nexus-0.2.12-desde-b61b5f4.patch"
sudo cp -a /etc/nexus/local-agent.env /etc/nexus/local-agent.env.pre-op380
sudoedit /etc/nexus/local-agent.env
# Acrescente somente os escopos da tabela acima. Não substitua as allowlists.
# Aguarde a conclusão dos jobs antes da troca do backend.
sudo supervisorctl stop ssw_web
db=/var/lib/nexus/local-agent.sqlite3   # use o NEXUS_LOCAL_AGENT_DB efetivo
sudo test -f "$db"
sudo install -d -m 0700 /var/backups/nexus
sudo sqlite3 "$db" ".backup /var/backups/nexus/local-agent.pre-op380.sqlite3"
git apply "$release/nexus-0.2.12-desde-b61b5f4.patch"
sudo supervisorctl start ssw_web
sudo supervisorctl status ssw_web
# Somente após verificar o backend e homologar novamente a consulta:
cd /home/automacao/bots/ssw_tool
sha256sum "$release/NexusAgentSetup-0.2.12.exe"
"$python" -m scripts.nexus_agent_release --root /var/lib/nexus/agent-releases \
  publish "$release/NexusAgentSetup-0.2.12.exe" --version 0.2.12 --minimum-version 0.2.10 \
  --policy optional --changelog "$release/CHANGELOG-0.2.12.md" --sha256 SHA256_VALIDADO
```

Execute a publicação com o usuário que mantém o catálogo e defina `--root` igual ao `NEXUS_AGENT_RELEASE_DIR` efetivo. Confirme se a transferência e o manifesto apontam para o mesmo SHA-256. Para reverter o catálogo mantendo os arquivos anteriores, use `"$python" -m scripts.nexus_agent_release --root /var/lib/nexus/agent-releases activate 0.2.11`, ou a versão que estava ativa. Para reverter o backend depois de drenar a fila, execute `git apply -R --check` e `git apply -R` no mesmo patch e restaure o arquivo `/etc/nexus/local-agent.env.pre-op380` antes de reiniciar `ssw_web`. As tabelas aditivas podem permanecer. Não restaure automaticamente o backup SQLite, pois isso descartaria dados posteriores.

O processo de build existente, executado na árvore integrada, é:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build_windows_agent.ps1 -Version 0.2.12 -BuildLabel 0.2.12 -Iscc 'C:/Inno Setup 6/ISCC.exe'
```
