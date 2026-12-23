# Nexus 0.2.25 · OP380 em unidades sem orçamento criado

> Substituída pela [0.2.26](release-0.2.26-op380.md), que libera a primeira gravação. Use o guia novo.

Branch `fix/op930-resiliencia`. Backend e agente: commit `dea825eb2749b2453a8f525854ba8953f34c9385`. Deploy, publicação e lançamentos reais são manuais. Não há migration de schema.

## O que foi encontrado

Consulta real em 23/12/2026, somente leitura, com sessão BTR/MTZ e exercício 2027:

| | BTR/MTZ | BTR/GRU | BTR/MDZ |
| --- | --- | --- | --- |
| Unidade enviada no menu e na consulta | MTZ | GRU | MDZ |
| Unidade e domínio devolvidos | MTZ, BTR | GRU, BTR | MDZ, BTR |
| Exercício devolvido | 27 | 27 | 27 |
| Código da filial | 1 | 23 | 14 |
| Eventos e colunas | 114 × 15 | 114 × 15 | 114 × 15 |
| Número do orçamento | preenchido | `0` | `0` |
| Data de inclusão | presente | ausente | ausente |
| Meses | vazio, `,00` ou valor | `0` em todos | `0` em todos |

- GRU e MDZ ainda não têm orçamento de 2027 criado no SSW. A estrutura é a mesma; só o formato do zero muda.
- O leitor exigia duas casas decimais, como nas grades já criadas, e recusava a linha 1, em janeiro.
- A troca de filial pelo menu funciona. Sessão, filial, exercício, códigos e quantidade de eventos estavam corretos.
- O agente 0.2.24 descartava o motivo da recusa. Por isso a correção exige o agente 0.2.25.

## O que mudou

- Número de orçamento `0` com todos os meses em `0` é lido como saldo zero. Qualquer mistura continua recusada.
- Nessas unidades a simulação aparece com o aviso de orçamento não criado. Confirmação e gravação ficam bloqueadas no Nexus e no agente: gravar sem orçamento criado nunca foi homologado.
- Depois de criar o orçamento no SSW, **Simular unidades pendentes** ou a reimportação da mesma planilha consultam de novo só o que falta.
- Cada recusa mostra o motivo, por exemplo `linha 1, JAN: 99.9`. Dígitos viram 9 e letras viram A.
- Domínio, filial e exercício continuam conferidos como antes.

## Situação da planilha BTR 2027

| Unidade | Eventos no SSW | Acréscimos | Total | Pendência |
| --- | ---: | ---: | ---: | --- |
| MTZ | 114 | 327 | R$ 7.530.030,99 | Nenhuma na simulação |
| GRU | 114 | 57 | R$ 1.020.805,00 | Criar o orçamento; evento 5506 (CBS), R$ 40.500,00 em janeiro, não existe na grade |
| MDZ | 114 | 137 | R$ 23.284.722,67 | Criar o orçamento |

O evento 5506 precisa ser cadastrado no SSW ou corrigido na planilha por quem responde pelo orçamento. O Nexus não o descarta nem o redireciona.

## Diagnóstico somente leitura

Compara as respostas por filial em um Chromium próprio, com login humano. Os corpos ficam em `diagnostics/op380`, protegidos por DPAPI, e o relatório não traz cookies, credenciais ou valores do orçamento.

```powershell
.\build\agent-venv\Scripts\python.exe -B -m scripts.diagnosticar_op380 --dominio BTR --usuario SEU_USUARIO --unidade-sessao MTZ --unidades MTZ GRU MDZ --ano 2027
```

## Artefatos

| Arquivo | SHA256 | Bytes |
| --- | --- | ---: |
| `NexusAgentSetup-0.2.25.exe` | `2ecba607c767243b97eea005db5c57003dadbe192f00a15af3f7e3fd5395e7f5` | 270.218.977 |
| `NexusAgent.exe` (dentro do instalador) | `08aa9ec34e30f128ce0847565b8944273d873e26b88b7d9106e21228c5637b9e` | |

Sem assinatura Authenticode, como nas versões anteriores. Os instaladores anteriores não foram sobrescritos.

## Deploy do backend

**Implante o backend antes de instalar o agente 0.2.25.** O backend anterior não bloqueia a confirmação de uma unidade sem orçamento criado.

O bloco para se houver gravação OP380 ativa, alteração local ou versão em produção que não seja ancestral desta release.

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
REL=dea825eb2749b2453a8f525854ba8953f34c9385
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
echo "$OLD" | sudo tee "$BK/commit.pre-0225"
sudo cp -a "$ENV" "$BK/local-agent.env.pre-0225"
sudo "$PY" - "$DB" "$BK/local-agent.pre-0225.sqlite3" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
dst.close(); src.close()
print("backup íntegro:", sys.argv[2])
PY
sudo chmod 0600 "$BK/local-agent.pre-0225.sqlite3"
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
temporary = path + ".tmp-0225"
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

Transfira `NexusAgentSetup-0.2.25.exe` e `CHANGELOG-0.2.25.md` para `/home/automacao/nexus-release-0225/` e rode na VPS:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
R=/home/automacao/nexus-release-0225
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish "$R/NexusAgentSetup-0.2.25.exe" \
  --version 0.2.25 --minimum-version 0.2.7 --policy optional \
  --changelog "$R/CHANGELOG-0.2.25.md" \
  --sha256 2ecba607c767243b97eea005db5c57003dadbe192f00a15af3f7e3fd5395e7f5
```

## Conferência

1. Atualize o agente e entre no Nexus com BTR e a unidade `MTZ`.
2. Abra a importação da BTR e clique em **Simular unidades pendentes**. MTZ não é consultada de novo.
3. GRU e MDZ devem mostrar a grade com o aviso de orçamento não criado.
4. Crie os orçamentos no SSW e repita o passo 2. O aviso deve sumir.
5. Para conferir os jobs, sem alterar nada:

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

Volte primeiro o agente e depois o backend. Com o backend anterior e o agente 0.2.25, não confirme nem grave unidades sem orçamento criado.

Agente publicado:

```bash
cd /home/automacao/bots/ssw_tool
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases activate 0.2.24
```

Na estação, instale a 0.2.24 por cima. Perfis e pareamentos são mantidos.

Backend:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
BK=/var/backups/nexus
sudo supervisorctl stop ssw_web
git switch --detach "$(sudo cat "$BK/commit.pre-0225")"
sudo cp -a "$BK/local-agent.env.pre-0225" /etc/nexus/local-agent.env
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
```

Não restaure o banco: o schema é o mesmo, e isso apagaria auditorias e reservas.
