# Nexus 0.2.26 · primeira gravação de um orçamento OP380

Branch `fix/op930-resiliencia`. Backend: commit `b069e16ddf986ba1f69436537f2560455604e3f5`. Agente: gerado do commit `c6ae8dd887b94738ee67068e2bbb80341956161d`; o ajuste posterior é só do backend. Substitui a 0.2.25: não é preciso instalá-la antes. Deploy, publicação e lançamentos reais são manuais. Não há migration de schema.

## O que foi verificado no protocolo

Base: a página real de BTR/MDZ 2027, capturada em 23/12/2026, executada offline com o JavaScript original do SSW e o envio bloqueado.

- O botão ► da grade chama o mesmo `sendXML` dos orçamentos existentes. Não há outra rota nem outro formulário.
- O corpo é o mesmo `SRENV`, com `seq_orcamento=0`. Células intocadas voltam como `0`; a editada segue como `0,01`.
- O corpo montado pelo Nexus é idêntico ao do JavaScript, byte a byte, com edição na primeira e na segunda página.
- O total do mês é recalculado, como nos orçamentos existentes. Na página sem número, a tela do SSW deixa esse total em `0,00`, por um erro de script dela.

**Ponto de atenção:** as páginas de GRU e MDZ trazem um comando do SSW para desativar o elemento `1` da tela. A página da MTZ não traz. O elemento não existe, o comando falha e o botão ► continua ativo. Pode ser só um resíduo da tela ou um sinal de restrição para essas unidades. A resposta do servidor só será conhecida no teste controlado.

## Regras

| Situação | Resultado |
| --- | --- |
| Número `0` e todos os meses em `0` | Pode ser simulada, confirmada e gravada |
| Evento da planilha ausente na grade, como 5506 na GRU | Unidade inteira bloqueada, com o motivo no cartão |
| Agente anterior à 0.2.26 | Recusa antes de reservar ou enviar |
| Orçamento criado entre a prévia e o envio | Prévia expira, sem envio |

Depois do envio, o agente relê a grade e o backend confere de novo. Para `CONFIRMADA`, todos estes itens precisam bater: número novo maior que zero, mesma filial, mesmo exercício, mesmos eventos, SEQ e descrições, e o valor de todas as células.

**Duplicidade:** há um único envio por autorização. Se a resposta se perder, a releitura decide o estado. Se nem ela for possível, a unidade fica em `CONFERIR`, e a reserva feita com o número 0 bloqueia também o orçamento criado. Os mesmos valores já confirmados são recusados em nova importação, com qualquer um dos dois números.

O envio e a conferência dos orçamentos existentes não mudaram.

## Artefatos

| Arquivo | SHA256 | Bytes |
| --- | --- | ---: |
| `NexusAgentSetup-0.2.26.exe` | `e744c2bcdb0edb2ac969e0721a38474ddabc92a6665dba710a326019a583810a` | 270.224.449 |
| `NexusAgent.exe` (dentro do instalador) | `101178ea668a7ea239b8a4bb6d4712d4bd40dbb3ece06e793906671aaa0ba1da` | |

Sem assinatura Authenticode, como nas versões anteriores. Os instaladores anteriores não foram sobrescritos.

## Deploy do backend

**Implante o backend antes de instalar o agente 0.2.26.** Os backends anteriores não sabem conferir a mudança de número.

O bloco para se houver gravação OP380 ativa, alteração local ou versão em produção que não seja ancestral desta release.

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
REL=b069e16ddf986ba1f69436537f2560455604e3f5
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
echo "$OLD" | sudo tee "$BK/commit.pre-0226"
sudo cp -a "$ENV" "$BK/local-agent.env.pre-0226"
sudo "$PY" - "$DB" "$BK/local-agent.pre-0226.sqlite3" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
dst.close(); src.close()
print("backup íntegro:", sys.argv[2])
PY
sudo chmod 0600 "$BK/local-agent.pre-0226.sqlite3"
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
temporary = path + ".tmp-0226"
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

## Publicação do agente

Transfira `NexusAgentSetup-0.2.26.exe` e `CHANGELOG-0.2.26.md` para `/home/automacao/nexus-release-0226/` e rode na VPS:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
R=/home/automacao/nexus-release-0226
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish "$R/NexusAgentSetup-0.2.26.exe" \
  --version 0.2.26 --minimum-version 0.2.7 --policy optional \
  --changelog "$R/CHANGELOG-0.2.26.md" \
  --sha256 e744c2bcdb0edb2ac969e0721a38474ddabc92a6665dba710a326019a583810a
```

## Teste controlado: R$ 0,01 em BTR/MDZ 2027

É uma gravação real. **Só execute com autorização explícita do responsável, uma única vez.** Ela cria o orçamento de 2027 da MDZ.

**Lançamento:** evento `5092` (UNIFORMES E EPIS), janeiro, R$ 0,01. Esse evento está zerado na planilha oficial da MDZ, então o teste não se sobrepõe à carga definitiva.

Antes:

- Backend e agente 0.2.26 no ar, e permissão de gravação OP380 já concedida ao perfil BTR no Access Center.
- Ninguém com a OP380 de BTR/MDZ aberta no SSW.

1. Gere a planilha de teste:

   ```powershell
   python -B -m scripts.gerar_planilha_teste_op380 --dominio BTR --unidade MDZ --ano 2027 --primeira-gravacao --evento 5092 --mes JAN --valor 0.01 --saida "$env:USERPROFILE\Downloads\op380-primeira-gravacao-btr-mdz.xlsx"
   ```

2. Entre no Nexus com BTR e a unidade `MTZ`. Importe só essa planilha, exercício 2027, unidade MDZ.
3. Confira a prévia e **pare se algo diferir**: BTR/MDZ, filial 14, orçamento sem número, um acréscimo, 5092 em janeiro de 0,00 para 0,01, total R$ 0,01.
4. Clique em **Confirmar MDZ**.
5. Autorize digitando `GRAVAR MDZ`. Este passo faz o envio.
6. O esperado é **Gravação conferida**, com o número novo no cartão.
7. Confira na VPS, sem alterar nada:

   ```bash
   sudo /home/automacao/venv/bin/python - /var/lib/nexus/local-agent.sqlite3 <<'PY'
   import json, sqlite3, sys
   db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
   status, result = db.execute("SELECT status, result_json FROM local_agent_jobs WHERE task='ssw.manual.op380.write' ORDER BY created_at DESC LIMIT 1").fetchone()
   result = json.loads(result or "{}")
   grid = result.get("op380_grid", {})
   print(status, result.get("op380_write_state"), "http", result.get("op380_http_status"), "enviado", result.get("op380_post_attempted"))
   print("orcamento", grid.get("budget"), "filial", grid.get("branch"), "ano", grid.get("year"))
   for row in grid.get("rows", []):
       if any(value not in ("", "0", ",00", "0,00") for value in row[2:14]):
           print(row[0], row[2:14])
   PY
   ```

   O esperado é `SUCCEEDED CONFIRMADA http 200 enviado True`, um número de orçamento maior que zero, filial 14, ano 27 e apenas a linha 5092.

8. Abra a OP380 de BTR/MDZ no SSW e confira o valor, o número e a data de inclusão.

| Estado | O que significa | O que fazer |
| --- | --- | --- |
| `CONFIRMADA` | Primeira gravação homologada | Decidir sobre a carga definitiva |
| `NAO_CONFIRMADA` | O SSW respondeu, mas não gravou | Não repetir. Possível restrição da unidade |
| `DIVERGENTE` | O SSW gravou algo diferente da prévia | Não repetir. Conferir no SSW |
| `CONFERIR` | Resultado desconhecido | Não repetir nem lançar à mão. Conferir no SSW |
| `SIMULACAO_EXPIRADA` | O orçamento mudou antes do envio; nada foi enviado | Consultar de novo |

Nos três estados sem confirmação a unidade fica bloqueada para nova gravação. Envie a saída do passo 7.

O R$ 0,01 permanece no SSW. O Nexus só lança acréscimos: para retirá-lo, zere o campo no próprio SSW antes da carga definitiva.

## Depois do teste

- **MDZ:** abra a importação da planilha oficial e clique em **Simular unidades pendentes**. A prévia feita antes do teste é relida com o número novo; nada é autorizado nesse passo.
- **GRU:** continua bloqueada pelo evento 5506 (CBS), R$ 40.500,00 em janeiro. Cadastre o evento no SSW ou corrija a planilha.

Para acompanhar as unidades BTR, sem alterar nada:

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

## Rollback

Não volte a versão com gravação em andamento ou unidade em `CONFERIR`: os backends anteriores não relacionam a reserva do número 0 com o orçamento criado. Volte primeiro o agente e depois o backend.

Agente publicado:

```bash
cd /home/automacao/bots/ssw_tool
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases activate 0.2.24
```

Na estação, instale a versão anterior por cima. Perfis e pareamentos são mantidos.

Backend:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
BK=/var/backups/nexus
sudo supervisorctl stop ssw_web
git switch --detach "$(sudo cat "$BK/commit.pre-0226")"
sudo cp -a "$BK/local-agent.env.pre-0226" /etc/nexus/local-agent.env
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
```

Não restaure o banco: o schema é o mesmo, e isso apagaria auditorias e reservas.
