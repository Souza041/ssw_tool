# Nexus 0.2.23 · domínios SSW ROD e BTR

Branch `fix/op930-resiliencia`. Código da release: commit `70771f74d902434e31a9f9df7e3a004d805aae32`. O deploy, a publicação do instalador e qualquer lançamento real são manuais. Não há migration de schema nem alteração de dados existentes.

## Configuração

`NEXUS_SSW_ALLOWED_DOMAINS=ROD,BTR` em `/etc/nexus/local-agent.env`. Sem a variável, só ROD é aceito. Um valor malformado impede o serviço de iniciar. Retirar um domínio da lista encerra as sessões e bloqueia os agentes dele, sem apagar dados.

A lista vale no login (agente e direto), no pareamento por código, na solicitação de cadastro, no vínculo após o login, na autenticação do agente e no enfileiramento de tarefas.

## O que cada domínio pode usar

| Automação | ROD | BTR |
| --- | --- | --- |
| Login, pareamento, OP001, OP150, OP380, OP455, OP488, OP535 | Sem mudança | Só com o backend; agente atual serve |
| OP475/OP506 Débitos, OP101 Comprovantes, OP103 | Sem mudança | Exige o agente 0.2.23 |
| OP930 | Sem mudança | Exige o agente 0.2.23; gera as planilhas para download e não publica no dashboard |
| Métricas, Documentos GCE, Documentos LG, LG POD, consulta e dashboard de incidentes, Whirlpool, OC73 | Sem mudança | Bloqueados (HTTP 403) |

Os módulos da última linha leem ou gravam uma base central única, sem coluna de domínio. Liberá-los em BTR misturaria dados das duas empresas.

O agente antigo envia `ROD` fixo ao SSW nas automações que exigem a 0.2.23. Por isso o backend recusa a tarefa BTR antes de enfileirar.

## Isolamento

| Item | Separação |
| --- | --- |
| Identidade, permissões, bloqueio e auditoria | Chave `domínio/usuário`. `rod/ana` e `btr/ana` são contas distintas. |
| Agente | Vinculado a uma única identidade. Não atende o homônimo do outro domínio. |
| Sessão web e jobs | Conferidos por agente, domínio, usuário e unidade. |
| OP380 | Execuções por `domínio/usuário`; reservas, confirmações e sobreposição por empresa. |
| Administradores, OC73 e Whirlpool | Nomes sem domínio em `NEXUS_ADMIN_USERS`, `OC73_OBSERVABILIDADE_USUARIOS` e `WHIRLPOOL_PORTAL_AUTHORIZED_USERS` valem só em ROD. Para administrar com um usuário BTR, use `BTR/usuario`; esse administrador gerencia os dois domínios. |

Quem usa os dois domínios precisa de um dispositivo Nexus registrado para cada identidade. Para trocar a identidade de um computador, saia da conta no aplicativo e cadastre-o de novo com a chave corporativa.

## Access Center

O formulário de conceder e remover permissões havia sido retirado da tela no commit `4ef127f`; a rota continuou existindo sem nenhum botão. Cada usuário agora tem **Permissões financeiras**, com Conceder ou Revogar para `OP380 · Confirmar prévia` e `OP380 · Gravação financeira`. Se a tarefa estiver fora das allowlists do servidor, Conceder fica desabilitado e Revogar continua disponível.

A regra da 0.2.21 não mudou: a gravação só vale com a última decisão auditada igual a concessão.

## Artefatos

| Arquivo | SHA256 | Bytes |
| --- | --- | ---: |
| `NexusAgentSetup-0.2.23.exe` | `c8af2c0d79b2642aa44025848024f1036fffc371dddc651090f01a042cf8750c` | 270.195.517 |
| `NexusAgent.exe` (dentro do instalador) | `3ba12401b4a030e22f4aeb5136f480cd3a97302c122b26bb11ad64a1b9175853` | |

Sem assinatura Authenticode, como nas versões anteriores. A 0.2.23 contém a 0.2.22, que não precisa ser publicada. Os instaladores 0.2.21 e 0.2.22 não foram sobrescritos.

## Deploy do backend

Atende ROD e BTR de imediato, sem atualizar agentes. Rode na VPS como `automacao`. O bloco para se houver gravação OP380 ativa, alteração local ou uma versão em produção que não seja ancestral desta release.

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
REL=70771f74d902434e31a9f9df7e3a004d805aae32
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
echo "$OLD" | sudo tee "$BK/commit.pre-0223"
sudo cp -a "$ENV" "$BK/local-agent.env.pre-0223"
sudo "$PY" - "$DB" "$BK/local-agent.pre-0223.sqlite3" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
dst.close(); src.close()
print("backup íntegro:", sys.argv[2])
PY
sudo chmod 0600 "$BK/local-agent.pre-0223.sqlite3"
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
temporary = path + ".tmp-0223"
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

O último comando deve listar `ROD` e `BTR`. Os limites de payload e resultado são os da 0.2.21 e só mudam se estiverem menores.

## Publicação do agente

Necessária para Débitos, OP101, OP103 e OP930 em BTR, e recomendada a todos pela correção de desligamento. Transfira `NexusAgentSetup-0.2.23.exe` e `CHANGELOG-0.2.23.md` para `/home/automacao/nexus-release-0223/` e rode na VPS:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
R=/home/automacao/nexus-release-0223
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish "$R/NexusAgentSetup-0.2.23.exe" \
  --version 0.2.23 --minimum-version 0.2.7 --policy optional \
  --changelog "$R/CHANGELOG-0.2.23.md" \
  --sha256 c8af2c0d79b2642aa44025848024f1036fffc371dddc651090f01a042cf8750c
```

## Conferência em BTR

Ainda não houve teste com uma conta BTR real. Faça nesta ordem, sem lançamento financeiro:

1. Entre em ROD e confirme que as execuções anteriores da OP380 continuam listadas.
2. Cadastre um dispositivo com a chave corporativa e entre com o domínio BTR. O Access Center deve mostrar `Domínio · BTR`.
3. Rode uma consulta em BTR (OP535 ou OP488) e confira se os dados são da BTR.
4. Com o agente 0.2.23, rode OP103 e um período curto da OP930. Isso confirma que o SSW aceita `BTR` nos campos `FAMILIA` e `f2`, onde a ROD usa o próprio domínio. Se vier vazio ou com erro, suspenda essas automações em BTR.
5. OP380: importe e simule. As unidades aceitas são MTZ, CWB, JOI, GRU, POA e FRT; uma sigla inexistente em BTR falha na consulta, sem gravar.
6. Só conceda a gravação financeira e use Débitos em BTR após uma homologação própria. A homologação da ROD não vale para BTR.

## Rollback

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
BK=/var/backups/nexus
sudo supervisorctl stop ssw_web
git switch --detach "$(sudo cat "$BK/commit.pre-0223")"
sudo cp -a "$BK/local-agent.env.pre-0223" /etc/nexus/local-agent.env
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
```

Não restaure o banco: o schema é o mesmo, e isso apagaria auditorias e reservas. A versão anterior ignora as identidades BTR e bloqueia os agentes delas. Para desligar só o BTR, sem rollback, defina `NEXUS_SSW_ALLOWED_DOMAINS=ROD` e reinicie `ssw_web`. Para voltar o instalador, use `activate` com a versão publicada antes.
