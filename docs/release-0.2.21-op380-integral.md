# Nexus 0.2.21 · lançamento integral do orçamento OP380

Branch `fix/op930-resiliencia`. Código da release: commit `64c7fdb439ae84f499ab3a716dccef10b71c17b6`. Este guia e o manifesto estão no commit seguinte, que só altera documentação. A produção atual é o backend `4dc3a36` (0.2.20), com o instalador 0.2.20 publicado. O instalador 0.2.20 não foi sobrescrito: a 0.2.21 fica em `dist/installer/0.2.21/`. Deploy, publicação e lançamentos reais são manuais.

## O que muda

| Tema | 0.2.21 |
| --- | --- |
| Acréscimos em páginas distintas | Liberados. Cada unidade recebe um único POST com a grade completa em `act`, igual ao `sendXML` original. O Nexus não divide o envio e não presume que o SSW o aplique de forma atômica. A confirmação vem só da reconsulta integral, por evento/SEQ, célula e total. Uma aplicação parcial fica `DIVERGENTE`, com a reserva mantida e sem reenvio automático. |
| Formato do `act` | As células inalteradas voltam com o texto devolvido pelo SSW, e só as editadas são formatadas, como no POST homologado em CWB/2030. Antes do envio, o corpo decodificado é conferido célula a célula. |
| Aba da planilha | Somente `<UNIDADE> Orç <EXERCÍCIO>` do exercício selecionado. |
| Limites | São conferidos antes da reserva. A grade financeira tem um teto próprio de 512 KiB. |
| Agente | O backend recusa lotes multipáginas para agentes anteriores a 0.2.21, antes da reserva. |
| Access Center | `ssw.manual.op380.write` só vale com a última decisão auditada igual a concessão. A tela mostra apenas esse estado efetivo, e escopos herdados não aparecem nem funcionam. |
| OP930 | O lease durável vale para qualquer agente a partir de 0.2.20, com comparação numérica de versão. |

Não há migration de schema.

## Artefatos

| Arquivo | SHA256 | Bytes |
| --- | --- | ---: |
| `NexusAgentSetup-0.2.21.exe` | `77fff653e4c7cb25fb6b2f2608af2391f9ac8a6d39e997f1813817127893c654` | 378.059.370 |
| `NexusAgent.exe` (dentro do instalador) | `04caa3075b3d6951fd25c239cd11c83b68859b873ef72d80866bc6ee9693a105` | |
| `NexusAgentSetup-0.2.20.exe` (inalterado) | `823731ea1dbe9d4ecbe1741081958f4860e5ce67dbcd555ec2e25bc97c98ec9e` | 375.860.461 |

Os instaladores não têm assinatura Authenticode, como nas versões anteriores. Manifesto: `docs/manifest-0.2.21.json`.

## Medições com a planilha original

Planilha `ROD - Orçamento 2027 - Unidades v4.xlsx` (SHA256 `39bc559a1ef4ebf58e793ae35f29826a6277b290c4288c166697f43343d3a298`), com seis abas de 125 eventos. O ciclo offline completo (prévia, POST único e reconsulta) termina `CONFIRMADA` nas seis unidades, todas nas duas páginas da grade. CWB usa a grade real capturada; as demais usam grades sintéticas e uma grade cheia para dimensionamento.

| Medida | Grade real CWB | Maior medida | Padrão |
| --- | ---: | ---: | ---: |
| Payload da gravação | 24.384 B | 57.667 B | 65.536 B |
| Resultado da gravação | 14.955 B | 29.308 B | 65.536 B |
| Resultado da consulta | 9.982 B | 28.228 B | 65.536 B |
| Corpo do POST ao SSW | 9.672 B | 32.795 B | n/a |

Valor configurado: **262144** bytes para os dois limites, cerca de 4,5 vezes o maior payload medido. Valores superiores já existentes são preservados, porque os limites são globais da fila.

## Deploy na VPS

A VPS não tem o executável `sqlite3`. Backups e conferências usam o módulo `sqlite3` do Python do venv. Rode como `automacao`, sem jobs de gravação OP380 ativos.

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
PY=/home/automacao/venv/bin/python
DB=/var/lib/nexus/local-agent.sqlite3
ENV=/etc/nexus/local-agent.env
BK=/var/backups/nexus
test "$(git rev-parse HEAD)" = 4dc3a36f30492ebca3f91b4f521ea354905ee01c
test -z "$(git status --porcelain --untracked-files=no)"
git fetch origin fix/op930-resiliencia
git merge-base --is-ancestor 4dc3a36f30492ebca3f91b4f521ea354905ee01c 64c7fdb439ae84f499ab3a716dccef10b71c17b6
git merge-base --is-ancestor 64c7fdb439ae84f499ab3a716dccef10b71c17b6 origin/fix/op930-resiliencia
test -z "$(git ls-tree -r --name-only 64c7fdb439ae84f499ab3a716dccef10b71c17b6 -- certs/)"
sudo test -f "$DB"
sudo "$PY" - "$DB" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
active = db.execute("SELECT COUNT(*) FROM local_agent_jobs WHERE task='ssw.manual.op380.write' AND status IN ('QUEUED','LEASED')").fetchone()[0]
assert active == 0, f"{active} gravação(ões) OP380 ativas; aguarde antes do deploy"
print("sem gravações OP380 ativas")
PY
sudo install -d -m 0700 "$BK"
sudo cp -a "$ENV" "$BK/local-agent.env.pre-0221"
sudo tar -C /home/automacao/bots/ssw_tool -czf "$BK/certs.pre-0221.tar.gz" certs
sudo "$PY" - "$DB" "$BK/local-agent.pre-0221.sqlite3" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
assert dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
dst.close(); src.close()
print("backup íntegro:", sys.argv[2])
PY
sudo chmod 0600 "$BK/local-agent.pre-0221.sqlite3"
sudo supervisorctl stop ssw_web
git switch --detach 64c7fdb439ae84f499ab3a716dccef10b71c17b6
sudo "$PY" - "$ENV" <<'PY'
import os, re, sys
path, minimum = sys.argv[1], 262144
lines = open(path, encoding="utf-8").read().splitlines()
for name in ("NEXUS_LOCAL_AGENT_MAX_PAYLOAD_BYTES", "NEXUS_LOCAL_AGENT_MAX_RESULT_BYTES"):
    index = next((i for i, line in enumerate(lines) if re.match(rf"\s*{name}\s*=", line)), None)
    current = lines[index].split("=", 1)[1].strip().strip('"\'') if index is not None else ""
    if current.isdigit() and int(current) >= minimum:
        print(f"{name}={current} (mantido)")
        continue
    if index is None:
        lines.append(f"{name}={minimum}")
    else:
        lines[index] = f"{name}={minimum}"
    print(f"{name}={minimum} (anterior: {current or 'padrão 65536'})")
temporary = path + ".tmp-0221"
with open(temporary, "w", encoding="utf-8") as stream:
    stream.write("\n".join(lines) + "\n")
stat = os.stat(path)
os.chmod(temporary, stat.st_mode & 0o7777)
os.chown(temporary, stat.st_uid, stat.st_gid)
os.replace(temporary, path)
PY
sudo "$PY" - "$ENV" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
def tasks(name):
    match = re.search(rf"^\s*{name}\s*=\s*(.*)$", text, re.M)
    return {item.strip().strip('"\'') for item in (match.group(1) if match else "").split(",") if item.strip()}
expected = {
    "NEXUS_SSW_DELEGATED_TASKS": {"ssw.manual.op380", "ssw.manual.op380.write"},
    "NEXUS_LOCAL_AGENT_ALLOWED_TASKS": {"ssw.manual.op380", "ssw.manual.op380.authorize", "ssw.manual.op380.write"},
    "NEXUS_LOCAL_AGENT_PAIRED_TASKS": {"ssw.manual.op380", "ssw.manual.op380.authorize", "ssw.manual.op380.write"},
}
for name, required in expected.items():
    missing = required - tasks(name)
    print(name, "ok" if not missing else f"FALTA {sorted(missing)}")
PY
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
sudo "$PY" - "$DB" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print("integridade:", db.execute("PRAGMA integrity_check").fetchone()[0])
PY
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/login
```

A conferência das allowlists só lê o arquivo. Se aparecer `FALTA`, as listas já estavam assim na 0.2.20 e a gravação fica desativada. Não acrescente nada sem decidir quem pode gravar. O `curl` deve responder 200 ou um redirect de login (302/303/307).

### Publicação do instalador

Transfira `NexusAgentSetup-0.2.21.exe` e `CHANGELOG-0.2.21.md` para `/home/automacao/nexus-release-0221/` (os comandos de transferência estão em `dist/installer/0.2.21/TRANSFERIR.txt` na estação de build). Depois, na VPS:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
R=/home/automacao/nexus-release-0221
test "$(sha256sum "$R/NexusAgentSetup-0.2.21.exe" | cut -d' ' -f1)" = 77fff653e4c7cb25fb6b2f2608af2391f9ac8a6d39e997f1813817127893c654
/home/automacao/venv/bin/python -m scripts.nexus_agent_release \
  --root /var/lib/nexus/agent-releases publish "$R/NexusAgentSetup-0.2.21.exe" \
  --version 0.2.21 --minimum-version 0.2.7 --policy optional \
  --changelog "$R/CHANGELOG-0.2.21.md" \
  --sha256 77fff653e4c7cb25fb6b2f2608af2391f9ac8a6d39e997f1813817127893c654
```

A ordem é: backend, verificação, publicação e, por fim, a atualização das estações que vão gravar. Agentes 0.2.20 continuam aceitos para consulta e para gravações de uma só página.

### Access Center

Depois do deploy, abra o Access Center e confira quem aparece com `OP380 · Gravação financeira`. A tela passa a mostrar só concessões auditadas. Quem tinha o escopo herdado deixa de aparecer e precisa de uma nova concessão explícita, se for o caso.

## Teste financeiro multipáginas · CWB/2030

O teste real verifica uma única coisa: se o SSW aplica o `act` inteiro quando os acréscimos estão nas duas páginas da grade, incluindo a materialização dos zeros na segunda página. Ele lança no total R$ 0,02 em CWB/2030, exercício já usado na homologação controlada, e é executado uma única vez.

**Eventos:** `5092` (UNIFORMES E EPIS), na posição 10 da grade CWB e portanto na página 1 do SSW, e `5428` (LIMPEZA E LUBRIFICACAO DE VEICULOS), na posição 113 e portanto na página 2. Na grade CWB capturada, os dois estão com os 12 meses vazios. **Mês:** FEV. **Valor:** R$ 0,01 em cada.

1. Na estação autorizada, instale o agente 0.2.21 e confirme no Access Center a versão 0.2.21 e a permissão de gravação. Faça o teste numa janela sem edição concorrente da OP380 CWB/2030 no SSW.
2. Gere a planilha na raiz do repositório, na estação:

   ```powershell
   python -B -m scripts.gerar_planilha_teste_op380 --unidade CWB --ano 2030 --evento 5092 --evento 5428 --mes FEV --valor 0.01 --saida "$env:USERPROFILE\Downloads\op380-multipagina-cwb-2030.xlsx"
   ```

   A saída esperada é `CWB/2030, 2 eventos, FEV +0.01.`

3. No Nexus, abra **OP380 · Orçamento**, selecione o exercício **2030** e só a unidade **CWB**, importe o arquivo e use **Importar e simular**.
4. Confira a prévia **antes de qualquer autorização**. Pare sem autorizar se algum item falhar:
   - a prévia lista exatamente 2 acréscimos: 5092/FEV +0,01 e 5428/FEV +0,01, sem erros;
   - na matriz, que mostra 25 linhas por página, o 5092 está nas páginas 1 a 4 e o 5428 na página 5 ou seguinte, ou seja, na posição 101 em diante;
   - os 12 meses dos dois eventos aparecem vazios em "antes";
   - o orçamento e a filial exibidos são os de CWB/2030.
5. Confirme a prévia, clique em autorizar a gravação e digite `GRAVAR CWB`.
6. Aguarde o estado final da unidade. O esperado é **CONFIRMADA**.
7. Confira o job na VPS:

   ```bash
   sudo /home/automacao/venv/bin/python - /var/lib/nexus/local-agent.sqlite3 <<'PY'
   import json, sqlite3, sys
   db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
   status, result = db.execute("SELECT status, result_json FROM local_agent_jobs WHERE task='ssw.manual.op380.write' ORDER BY created_at DESC LIMIT 1").fetchone()
   result = json.loads(result or "{}")
   print(status, result.get("op380_write_state"), result.get("op380_pages"), result.get("op380_changed_cells"), result.get("op380_http_status"))
   rows = {r[0]: r[2:14] for r in result.get("op380_grid", {}).get("rows", [])}
   for event in ("5092", "5428"):
       print(event, rows.get(event))
   PY
   ```

   O esperado é `SUCCEEDED CONFIRMADA [1, 2] 2 200`. Nos dois eventos, a linha deve trazer FEV = 0,01 e os outros onze meses materializados como zero. O formato exato do texto é o devolvido pelo SSW; a conferência compara valores.

**Se o estado não for CONFIRMADA:** não repita a gravação, não lance manualmente e preserve a reserva. `NAO_CONFIRMADA` indica que nada foi aplicado. `DIVERGENTE` indica aplicação parcial ou materialização diferente da prevista, e isso deve suspender a gravação multipáginas: retire `ssw.manual.op380.write` das três allowlists. `CONFERIR` indica resposta incerta. Em todos os casos, envie a saída do passo 7.

**Se a prévia do passo 4 não bater** (grade de 2030 com outra ordem, ou eventos já preenchidos): não autorize. Escolha na matriz de CWB/2030 outro evento com os 12 meses vazios em cada faixa (posições 1 a 100 e 101 em diante), gere a planilha com esses códigos e repita a partir do passo 3.

## Rollback

Para antes de qualquer gravação nova na 0.2.21:

```bash
set -euo pipefail
cd /home/automacao/bots/ssw_tool
PY=/home/automacao/venv/bin/python
sudo supervisorctl stop ssw_web
git switch --detach 4dc3a36f30492ebca3f91b4f521ea354905ee01c
sudo cp -a /var/backups/nexus/local-agent.env.pre-0221 /etc/nexus/local-agent.env
sudo supervisorctl start ssw_web
sleep 5
sudo supervisorctl status ssw_web
sudo "$PY" - /var/lib/nexus/local-agent.sqlite3 <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print("integridade:", db.execute("PRAGMA integrity_check").fetchone()[0])
PY
"$PY" -m scripts.nexus_agent_release --root /var/lib/nexus/agent-releases activate 0.2.20
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/login
```

O banco não é restaurado: o schema é o mesmo e restaurar apagaria auditoria, reservas e confirmações. Use `/var/backups/nexus/local-agent.pre-0221.sqlite3` somente com o serviço parado e para corrupção comprovada, nunca depois de gravações. Para suspender apenas a gravação, retire `ssw.manual.op380.write` das três allowlists e reinicie `ssw_web`. Agentes 0.2.21 continuam funcionando com o backend 0.2.20, que volta a bloquear acréscimos em páginas distintas antes de enfileirar.
