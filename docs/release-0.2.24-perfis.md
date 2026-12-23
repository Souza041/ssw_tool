# Nexus 0.2.24 · vários perfis SSW no mesmo computador

Branch `fix/op930-resiliencia`. Backend: commit `fa47afda63cf6f2300985fe20d9ec40d1eba970c`. Agente 0.2.24: gerado do commit `456818e91970ebaeb86d139e26b304916269d969`; os ajustes posteriores são só do backend e não exigem outro instalador. Deploy, publicação e lançamentos reais são manuais. Não há migration de schema.

## Como funciona

Cada perfil é um dispositivo Nexus próprio, vinculado a uma identidade. Só um perfil fica conectado por vez.

| Dado | Perfil existente | Perfis novos |
| --- | --- | --- |
| Pasta em `%LOCALAPPDATA%\Nexus\Agent` | A própria raiz, sem mover arquivos | `profiles\<id>` |
| Token DPAPI, identificador e identidade | `config.json` | `config.json` da pasta |
| Histórico, log, checkpoints e retomada da OP930 | Na raiz | Na pasta do perfil |
| Permissões e auditoria no servidor | Por `domínio/usuário` e agente | Por `domínio/usuário` e agente |

São comuns ao computador: tema, inicialização automática, conexão e credenciais de proxy. O perfil escolhido fica em `profiles.json` e é lembrado ao reiniciar.

**Troca:** o agente confere no servidor se há tarefa em aberto, para de receber novas, fecha todo o Chromium e só então abre o outro perfil. Se o Chromium não confirmar o encerramento, o aplicativo fecha e o novo perfil abre em um processo novo. OP930 pausada também bloqueia a troca: conclua-a, ou cancele-a no Nexus.

**Login:** um perfil recusa o login de outra identidade antes de abrir o navegador. O vínculo da sessão web passa a ser de uso único.

## Uso

1. Atualize o agente. Da 0.2.21 ou anterior, use **Sair** na bandeja antes. O perfil atual continua conectado.
2. Em **Visão geral**, clique em **Adicionar perfil SSW** e informe a chave corporativa.
3. O agente muda para o perfil novo. Entre no Nexus com o domínio e o usuário dele, informando o identificador exibido no primeiro acesso.
4. Para voltar, escolha o perfil, clique em **Usar este perfil** e entre no Nexus com o outro usuário.

Gere a chave corporativa no Access Center **antes** de trocar, com o perfil administrador ainda conectado. Gerar uma chave nova invalida a anterior para novos cadastros.

## Recuperação administrativa pela VPS

Não depende de sessão web. Rode no diretório do projeto. O primeiro comando só consulta:

```bash
cd /home/automacao/bots/ssw_tool
sudo -u automacao /home/automacao/venv/bin/python scripts/nexus_local_agent_admin.py \
  --env-file /etc/nexus/local-agent.env --status ROD/usuario
```

```bash
cd /home/automacao/bots/ssw_tool
sudo -u automacao /home/automacao/venv/bin/python scripts/nexus_local_agent_admin.py \
  --env-file /etc/nexus/local-agent.env --recover ROD/usuario \
  --reason "descreva o motivo da recuperação"
```

O código vale uma vez, expira no prazo exibido e deve ser informado em **Adicionar perfil SSW**. Um código novo invalida o anterior da mesma identidade.

- A identidade precisa já ter usado este Nexus. As permissões voltam como estavam; nada é concedido.
- A lista `NEXUS_ADMIN_USERS` não muda. O comando não transforma ninguém em administrador.
- Uma identidade bloqueada só é liberada com `--unblock`, registrado à parte.
- Emissão, uso, desbloqueio e revogação ficam na auditoria do Access Center com o usuário que executou o comando e o motivo. O código nunca é registrado.

Se o perfil antigo do mesmo usuário ainda aparecer no computador, selecione-o e desvincule-o.

## OP380: unidade MDZ

O Budget Center aceita a MDZ junto das seis unidades atuais, ou uma planilha só com ela. A aba pode se chamar `ROD MDZ Orç 2027` ou `MDZ Orç 2027`. 

- O evento vem da coluna `EVENTO` (E na planilha da MDZ) e os valores, das 12 colunas `PREV.` do exercício. `REAL`, `VAR. %` e totais são ignorados.
- O código da filial vem da grade devolvida pelo SSW. Não há código fixo no Nexus.
- A consulta exige o agente 0.2.24. Com um agente anterior, o Nexus avisa e não cria a tarefa.
- Importar só consulta e simula. A gravação continua exigindo permissão financeira, confirmação da prévia e a digitação de `GRAVAR MDZ`.

Validação offline de `Orçamento Rod MDZ 2027.xlsx`: 128 eventos únicos, 502 acréscimos não zerados, total de R$ 9.374.129,00, nenhum erro de importação. A gravação foi simulada com grades fictícias de 128 eventos e duas páginas. A grade real da MDZ no SSW ainda não foi consultada: um evento com acréscimo que não exista lá bloqueará a simulação.

Para repetir a validação, sem acesso ao SSW:

```powershell
python -B -m scripts.homologar_op380_financeiro --planilha "$env:USERPROFILE\Downloads\Orçamento Rod MDZ 2027.xlsx"
```

## OP380: planilhas com vários domínios

O domínio de cada aba vem do nome (`BTR GRU Orç 2027`) ou do título na linha 1 (`BTR – Orçamento 2027`). Sem nenhum dos dois, a aba segue o modelo original e pertence à ROD.

| Aba de `BTR_Orcamento_2027.xlsx` | Destino | Eventos | Acréscimos | Total |
| --- | --- | ---: | ---: | ---: |
| `MDZ Orç 2027` | BTR/MDZ | 128 | 137 | R$ 23.284.722,67 |
| `MTZ Orç 2027` | BTR/MTZ | 128 | 327 | R$ 7.530.030,99 |
| `BTR GRU Orç 2027` | BTR/GRU | 128 | 57 | R$ 1.020.805,00 |
| **Total BTR** | | | **521** | **R$ 31.835.558,66** |
| `ROD MDZ Orç 2027` (oculta) | ROD/MDZ | 128 | 502 | R$ 9.374.129,00 |

- Só entram abas do domínio da sessão. As demais são ignoradas, com aviso na importação e na prévia.
- Bases históricas, consolidados e outros exercícios ficam fora.
- O título genérico do domínio e o filtro `<>GRU` são aceitos. Se o cabeçalho citar outro domínio ou outra unidade, ou excluir a própria unidade, o arquivo inteiro é bloqueado.
- A prévia, a confirmação e a autorização mostram domínio, unidade, exercício, orçamento e filial. Os dois últimos vêm da consulta ao SSW.
- As reservas e confirmações continuam separadas por domínio. BTR/MDZ e ROD/MDZ não se misturam.

O XLSX é lido em memória e nunca é alterado.

## OP380: consultas que falhavam em BTR

Eram duas causas, ambas no backend:

1. **Unidade da sessão.** O agente só executa a tarefa se a unidade recebida for a mesma em que o SSW abriu. O login sugeria `CWB`, e na BTR o SSW abre em `MTZ`. O agente recusava antes de acessar o SSW e registrava `session_expired`.
2. **Nova tentativa.** Importar de novo a mesma planilha reabria a execução antiga e ignorava as unidades com falha: nenhum job era criado, mesmo depois de um novo login.

O que mudou:

- A OP380 envia a unidade informada pelo agente para aquela sessão. A filial orçada segue em campo próprio. O agente continua conferindo domínio, usuário, vínculo e unidade.
- **Simular unidades pendentes** e a reimportação da mesma planilha criam jobs novos para as consultas com falha, na sessão atual. Prévias, autorizações e gravações nunca são refeitas por esse caminho.
- Se a tarefa não puder ser enfileirada, a unidade mostra o motivo e aceita outra tentativa.
- A tela informa a causa: unidade divergente, identidade recusada, nova autenticação, prazo, proxy, rede, agente sem resposta ou formato da grade.
- O login só sugere `CWB` em ROD. Nos outros domínios, informe a unidade em que o SSW abre: as demais automações ainda usam a unidade digitada.

| Unidades | Situação |
| --- | --- |
| BTR: GRU, MDZ e MTZ | Testadas com o SSW simulado; falta a consulta real |
| ROD: MTZ, CWB, JOI, GRU, POA e FRT | Fluxo homologado mantido; coberto por teste |
| ROD: MDZ | Coberta por teste |

**Popup em `about:blank`:** não participa dos jobs, que consultam o SSW sem abrir janela. O SSW abre `/blank.html` e só depois escreve a grade; enquanto essa página não carrega, o popup fica em branco. Isso foi reproduzido em laboratório no Chromium do agente. A demora no ambiente real ainda não foi medida. `scripts/capturar_op380.py` agora registra o estado HTTP e o tempo dessa página.

## Artefatos

| Arquivo | SHA256 | Bytes |
| --- | --- | ---: |
| `NexusAgentSetup-0.2.24.exe` | `129697a0e097ae149c7af7d3f59337dd5e4d059f900d1daba7446d794b86a04c` | 270.182.388 |
| `NexusAgent.exe` (dentro do instalador) | `1199190a7f85081c90ee27547d005935aed49b2dd8802a55f96b0652b6b84f85` | |

Sem assinatura Authenticode, como nas versões anteriores. Os instaladores anteriores não foram sobrescritos.

## Deploy do backend

Primeiro o backend, depois o agente. Também serve se a 0.2.23 ainda não foi implantada: o bloco define `NEXUS_SSW_ALLOWED_DOMAINS=ROD,BTR`. Ele para se houver gravação OP380 ativa, alteração local ou uma versão em produção que não seja ancestral desta release.

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
REL=fa47afda63cf6f2300985fe20d9ec40d1eba970c
PY=/home/automacao/venv/bin/python
DB=/var/lib/nexus/local-agent.sqlite3
ENV=/etc/nexus/local-agent.env
BK=/var/backups/nexus
test -z "$(git status --porcelain --untracked-files=no)"
git fetch origin fix/op930-resiliencia
OLD=$(git rev-parse HEAD)
git merge-base --is-ancestor "$OLD" "$REL"
git merge-base --is-ancestor "$REL" origin/fix/op930-resiliencia
sudo "$PY" - "$DB" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
active = db.execute("SELECT COUNT(*) FROM local_agent_jobs WHERE task='ssw.manual.op380.write' AND status IN ('QUEUED','LEASED')").fetchone()[0]
assert active == 0, f"{active} gravação(ões) OP380 ativas; aguarde antes do deploy"
print("sem gravações OP380 ativas")
PY
sudo install -d -m 0700 "$BK"
echo "$OLD" | sudo tee "$BK/commit.pre-0224-op380-btr"
sudo cp -a "$ENV" "$BK/local-agent.env.pre-0224-op380-btr"
sudo "$PY" - "$DB" "$BK/local-agent.pre-0224-op380-btr.sqlite3" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
dst.close(); src.close()
print("backup íntegro:", sys.argv[2])
PY
sudo chmod 0600 "$BK/local-agent.pre-0224-op380-btr.sqlite3"
sudo supervisorctl stop ssw_web
git switch --detach "$REL"
sudo "$PY" - "$ENV" <<'PY'
import os, re, sys
path = sys.argv[1]
lines = open(path, encoding="utf-8").read().splitlines()
def put(name, choose):
    index = next((i for i, line in enumerate(lines) if re.match(rf"\s*{name}\s*=", line)), None)
    current = lines[index].split("=", 1)[1].strip().strip("\"'") if index is not None else ""
    value = choose(current)
    if index is None:
        lines.append(f"{name}={value}")
    elif value != current:
        lines[index] = f"{name}={value}"
    print(f"{name}={value} (anterior: {current or 'ausente'})")
put("NEXUS_SSW_ALLOWED_DOMAINS", lambda _: "ROD,BTR")
for name in ("NEXUS_LOCAL_AGENT_MAX_PAYLOAD_BYTES", "NEXUS_LOCAL_AGENT_MAX_RESULT_BYTES"):
    put(name, lambda current: current if current.isdigit() and int(current) >= 262144 else "262144")
temporary = path + ".tmp-0224"
with open(temporary, "w", encoding="utf-8") as stream:
    stream.write("\n".join(lines) + "\n")
stat = os.stat(path)
os.chmod(temporary, stat.st_mode & 0o7777)
os.chown(temporary, stat.st_uid, stat.st_gid)
os.replace(temporary, path)
PY
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
curl -sS http://127.0.0.1:8000/login | grep -o '<option value="[A-Z]*"'
```

O último comando deve listar `ROD` e `BTR`. Agentes anteriores continuam funcionando.

### Conferência depois do deploy

1. Entre no Nexus com BTR, seu usuário e a unidade `MTZ`. Conclua o login no Chromium.
2. Abra a importação da BTR e clique em **Simular unidades pendentes**. Não é preciso importar de novo.
3. Na VPS, confira que há três jobs com UUID e horário novos. O comando só consulta:

```bash
sudo /home/automacao/venv/bin/python - /var/lib/nexus/local-agent.sqlite3 <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
for row in db.execute("""SELECT u.unit, u.state, u.generation, j.id, j.status, j.created_at, j.progress_total, j.error_message
                         FROM op380_units u JOIN op380_imports i ON i.id=u.run
                         LEFT JOIN local_agent_jobs j ON j.id=u.job
                         WHERE i.company='BTR' ORDER BY j.created_at DESC LIMIT 12"""):
    print(row)
PY
```

`progress_total` igual a 0 em um job com falha indica recusa antes de acessar o SSW; 1 indica falha durante a consulta. Não grave nada antes de conferir orçamento, filial e prévia de cada unidade.

## Publicação do agente

Transfira `NexusAgentSetup-0.2.24.exe` e `CHANGELOG-0.2.24.md` para `/home/automacao/nexus-release-0224/` e rode na VPS:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
R=/home/automacao/nexus-release-0224
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish "$R/NexusAgentSetup-0.2.24.exe" \
  --version 0.2.24 --minimum-version 0.2.7 --policy optional \
  --changelog "$R/CHANGELOG-0.2.24.md" \
  --sha256 129697a0e097ae149c7af7d3f59337dd5e4d059f900d1daba7446d794b86a04c
```

## Rollback

Backend:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
BK=/var/backups/nexus
sudo supervisorctl stop ssw_web
git switch --detach "$(sudo cat "$BK/commit.pre-0224-op380-btr")"
sudo cp -a "$BK/local-agent.env.pre-0224-op380-btr" /etc/nexus/local-agent.env
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
```

Não restaure o banco: o schema é o mesmo, e isso apagaria auditorias e reservas. O agente 0.2.24 continua funcionando com o backend 0.2.23, mas o código de recuperação e a unidade MDZ deixam de ser aceitos.

Agente publicado (troque pela versão que estava ativa):

```bash
cd /home/automacao/bots/ssw_tool
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases activate 0.2.23
```

Em uma estação, instale a versão anterior por cima. Ela usa o pareamento original; os perfis adicionados ficam guardados e voltam ao reinstalar a 0.2.24. Se o pareamento original foi desvinculado, ou se a primeira instalação já foi a 0.2.24, a versão anterior pede um novo cadastro.
