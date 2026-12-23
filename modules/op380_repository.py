"""Execuções OP380 no SQLite já usado pela fila do Local Agent."""

import json
from uuid import uuid4

from modules.local_agent.config import OP380_WRITE, OP380_WRITE_MAX_PAYLOAD_BYTES
from modules.local_agent.repository import agent_version_at_least, utc_now, utc_text
from operations.op380 import (
    FORM_PAGE_SIZE, checked_grid, created_budget, digest, same_grid, saved_as_proposed, simulation,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS op380_imports (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, company TEXT NOT NULL, year INTEGER NOT NULL,
    file_hash TEXT NOT NULL, content_hash TEXT NOT NULL, created TEXT NOT NULL,
    UNIQUE (owner, year, content_hash)
);
CREATE TABLE IF NOT EXISTS op380_units (
    run TEXT NOT NULL REFERENCES op380_imports(id), unit TEXT NOT NULL,
    body TEXT NOT NULL, state TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
    job TEXT, agent TEXT, snapshot TEXT, preview TEXT, budget TEXT, confirmed TEXT,
    PRIMARY KEY (run, unit)
);
CREATE TABLE IF NOT EXISTS op380_audit (
    id INTEGER PRIMARY KEY, run TEXT NOT NULL, unit TEXT NOT NULL, owner TEXT NOT NULL,
    status TEXT NOT NULL, occurred TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS op380_reservations (
    company TEXT NOT NULL, year INTEGER NOT NULL, unit TEXT NOT NULL, budget TEXT NOT NULL,
    run TEXT NOT NULL, identity TEXT NOT NULL,
    PRIMARY KEY (company, year, unit, budget)
);
CREATE TABLE IF NOT EXISTS op380_confirmed (
    company TEXT NOT NULL, year INTEGER NOT NULL, unit TEXT NOT NULL, budget TEXT NOT NULL,
    identity TEXT NOT NULL, PRIMARY KEY (company, year, unit, budget, identity)
);
"""


# Identidade SSW (domínio, usuário, unidade, vínculo de sessão) acrescentada pela rota e
# metadados do resultado (estado, SHA256, páginas, HTTP). Margens folgadas sobre o medido.
OP380_IDENTITY_MARGIN = 1024
OP380_RESULT_MARGIN = 2048


MULTIPAGE_AGENT_VERSION = (0, 2, 21)
FIRST_WRITE_AGENT_VERSION = (0, 2, 26)


# Motivos informados pelo agente 0.2.25 ou superior (operations.op380.BudgetRejected).
REJECTIONS = {
    "campos_ausentes": "a página do SSW não trouxe todos os campos esperados",
    "campo_duplicado": "a página do SSW repetiu um campo",
    "rotulo_com_acento": "o nome da filial tem um caractere ainda não homologado; a grade não chegou a ser consultada",
    "exercicio_divergente": "o SSW devolveu outro exercício",
    "grade_ausente": "a resposta não trouxe uma única grade",
    "xml_invalido": "a grade veio com XML inválido",
    "estrutura_inesperada": "as colunas da grade mudaram",
    "identidade_invalida": "o número do orçamento, exercício ou filial é inválido",
    "quantidade_eventos": "a quantidade de eventos está fora do permitido",
    "linha_invalida": "há um campo fora do formato",
    "evento_repetido": "há evento ou SEQ repetido",
}


def rejection_issue(result):
    if not isinstance(result, dict):
        return "O agente não devolveu a grade desta consulta."
    if result.get("op380_error") == "unidade_divergente":
        return "A abertura ou a grade não confirmou a unidade solicitada. Nenhum outro orçamento foi selecionado."
    reason = REJECTIONS.get(str(result.get("op380_reason")))
    if reason:
        detail = "".join(c for c in str(result.get("op380_detail") or "")[:80] if c.isprintable())
        return f"O SSW respondeu, mas {reason}{f' ({detail})' if detail else ''}. A sessão está válida."
    if result.get("op380_error"):
        return ("O SSW respondeu, mas o agente recusou o conteúdo. O orçamento pode ainda não ter número neste "
                "exercício. O agente 0.2.25 ou superior mostra o motivo exato. A sessão está válida.")
    return "O SSW respondeu, mas a grade não veio no formato ou exercício esperado. A sessão está válida."


def dump(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


class BudgetRuns:
    def __init__(self, agent_repository):
        self.repo = agent_repository
        with self.repo._connect() as db:
            db.executescript(SCHEMA)

    @staticmethod
    def audit(db, run, unit, owner, state):
        db.execute("INSERT INTO op380_audit (run,unit,owner,status,occurred) VALUES (?,?,?,?,?)",
                   (run, unit, owner, state, utc_text(utc_now())))

    @staticmethod
    def unit_identity(records):
        return digest({code: vals[1:] for code, vals in records.items() if any(v != "0.00" for v in vals[1:])})

    def create(self, owner, company, year, file_hash, units):
        canonical = digest({unit: [self.unit_identity(data["records"]), data["errors"]] for unit, data in units.items()})
        with self.repo._transaction(immediate=True) as db:
            existing = db.execute("SELECT id FROM op380_imports WHERE owner=? AND year=? AND content_hash=?",
                                  (owner, year, canonical)).fetchone()
            if existing:
                return existing["id"]
            run = uuid4().hex
            db.execute("INSERT INTO op380_imports VALUES (?,?,?,?,?,?,?)",
                       (run, owner, company, year, file_hash, canonical, utc_text(utc_now())))
            for unit, data in units.items():
                state = "IMPEDIDA" if data["errors"] else "IMPORTADA"
                db.execute("INSERT INTO op380_units (run,unit,body,state) VALUES (?,?,?,?)",
                           (run, unit, dump(data), state))
                self.audit(db, run, unit, owner, state)
            return run

    def list(self, owner):
        with self.repo._connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM op380_imports WHERE owner=? ORDER BY created DESC LIMIT 50",
                                                   (owner,))]

    def history(self, run):
        with self.repo._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT unit,status,occurred FROM op380_audit WHERE run=? ORDER BY id DESC", (run,))]

    def get(self, run, owner):
        with self.repo._connect() as db:
            item = db.execute("SELECT * FROM op380_imports WHERE id=? AND owner=?", (run, owner)).fetchone()
            if item is None:
                raise LookupError
            result = dict(item)
            result["units"] = []
            for row in db.execute("""SELECT u.*, j.status AS job_status FROM op380_units u
                                     LEFT JOIN local_agent_jobs j ON j.id=u.job
                                     WHERE u.run=? ORDER BY u.unit""", (run,)):
                step = dict(row)
                for key in ("body", "snapshot", "confirmed"):
                    step[key] = json.loads(step[key]) if step[key] is not None else None
                result["units"].append(step)
        return result

    def overlaps(self, record):
        with self.repo._connect() as db:
            rows = db.execute("""SELECT u.unit,u.body FROM op380_units u JOIN op380_imports i ON i.id=u.run
                                 WHERE i.company=? AND i.year=? AND i.id<>?""",
                              (record["company"], record["year"], record["id"])).fetchall()
        targets = {u["unit"]: {(code, month) for code, fields in u["body"]["records"].items()
                               for month, value in enumerate(fields[1:]) if value != "0.00"}
                   for u in record["units"]}
        overlaps = set()
        for other in rows:
            unit = other["unit"]
            if unit in targets and any((code, month) in targets[unit]
                                       for code, fields in json.loads(other["body"])["records"].items()
                                       for month, value in enumerate(fields[1:]) if value != "0.00"):
                overlaps.add(unit)
        return sorted(overlaps)

    def queue(self, run, unit, owner, agent, enqueue):
        record = self.get(run, owner)
        with self.repo._transaction(immediate=True) as db:
            row = db.execute("SELECT * FROM op380_units WHERE run=? AND unit=?", (run, unit)).fetchone()
            # Prévia sem número pode ser relida: o orçamento pode ter sido criado depois dela.
            if row is None or not (row["state"] in ("IMPORTADA", "ERRO_CONSULTA", "DIVERGENCIAS",
                                                     "SIMULACAO_EXPIRADA", "AGUARDANDO_AGENTE")
                                   or (row["state"] == "SIMULADA" and row["budget"] == "0")):
                raise ValueError("A unidade já tem uma execução ou não pode ser simulada.")
            pending = row["state"] == "AGUARDANDO_AGENTE"
            if pending and row["job"]:
                if row["agent"] != agent:
                    raise ValueError("Retome a consulta no agente original.")
                return
            generation = row["generation"] + (not pending)
            if pending:
                # Lacuna entre a unidade e a fila: retoma o mesmo job, exceto se ele já terminou sem grade.
                job = db.execute("SELECT status,target_agent_id FROM local_agent_jobs WHERE idempotency_key=?",
                                 (f"op380:{run}:{unit}:{generation}",)).fetchone()
                same_agent = job is None or job["target_agent_id"] == agent
                if not same_agent and job["status"] in {"QUEUED", "LEASED"}:
                    raise ValueError("Retome a consulta no agente original.")
                if job is not None and not (same_agent and job["status"] in {"QUEUED", "LEASED", "SUCCEEDED"}):
                    generation += 1
            db.execute("""UPDATE op380_units SET state='AGUARDANDO_AGENTE', generation=?, job=NULL, agent=?,
                          snapshot=NULL, preview=NULL, budget=NULL WHERE run=? AND unit=?""",
                       (generation, agent, run, unit))
        # Se cair entre as duas bases lógicas, a mesma chave recupera a fila sem duplicar.
        key = f"op380:{run}:{unit}:{generation}"
        try:
            job = enqueue(record["year"], key)
        except (ValueError, RuntimeError) as exc:
            with self.repo._transaction(immediate=True) as db:
                existing = db.execute("""SELECT id FROM local_agent_jobs
                                         WHERE idempotency_key=? AND target_agent_id=? AND task='ssw.manual.op380'""",
                                      (key, agent)).fetchone()
                # Sem job, a unidade volta a aceitar nova consulta e guarda o motivo da recusa.
                if existing is None and db.execute(
                        """UPDATE op380_units SET state='ERRO_CONSULTA',snapshot=? WHERE run=? AND unit=?
                           AND generation=? AND state='AGUARDANDO_AGENTE' AND job IS NULL""",
                        (dump({"changes": [], "errors": [str(exc)]}), run, unit, generation)).rowcount:
                    self.audit(db, run, unit, owner, "ERRO_CONSULTA")
            if existing is None:
                raise
            job = existing["id"]
        with self.repo._transaction(immediate=True) as db:
            changed = db.execute("UPDATE op380_units SET job=? WHERE run=? AND unit=? AND generation=? AND job IS NULL",
                                 (job, run, unit, generation)).rowcount
            if changed:
                self.audit(db, run, unit, owner, "AGUARDANDO_AGENTE")

    def sync(self, record, lookup):
        for unit in record["units"]:
            if unit["state"] != "AGUARDANDO_AGENTE" or not unit["job"]:
                continue
            remote = lookup(unit)
            grid = None
            # A rota informa a causa identificada; sem ela, não se supõe falha de conexão.
            issue = (remote or {}).get("issue") or "Consulta não confirmada pelo agente. Consulte novamente."
            if remote and remote["status"] == "SUCCEEDED":
                result = remote["result"]
                try:
                    grid = checked_grid(result["op380_grid"])
                    if grid["year"] != f"{record['year'] % 100:02d}":
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    grid = None
                    issue = rejection_issue(result)
            elif remote and remote["status"] in {"QUEUED", "LEASED"}:
                continue
            if grid:
                snapshot = simulation(unit["body"]["records"], grid)
                state = "DIVERGENCIAS" if snapshot["errors"] else "SIMULADA"
                preview = digest([record["content_hash"], unit["unit"], snapshot])
            else:
                snapshot = {"changes": [], "errors": [issue]}
                state, preview = "ERRO_CONSULTA", None
            with self.repo._transaction(immediate=True) as db:
                changed = db.execute("""UPDATE op380_units SET state=?,snapshot=?,preview=?,budget=?
                                      WHERE run=? AND unit=? AND state='AGUARDANDO_AGENTE' AND job=?""",
                                     (state, dump(snapshot), preview, grid["budget"] if grid else None,
                                      record["id"], unit["unit"], unit["job"])).rowcount
                if changed:
                    self.audit(db, record["id"], unit["unit"], record["owner"], state)

    def authorize(self, run, unit, owner, preview):
        self.get(run, owner)
        with self.repo._transaction(immediate=True) as db:
            if db.execute("""UPDATE op380_units SET state='AUTORIZADA' WHERE run=? AND unit=?
                             AND state='SIMULADA' AND preview=?""", (run, unit, preview)).rowcount != 1:
                raise ValueError("Prévia inválida, expirada ou já autorizada.")
            self.audit(db, run, unit, owner, "AUTORIZADA")

    def queue_write(self, run, unit, owner, agent, preview, enqueue, *, max_payload_bytes=None, max_result_bytes=None,
                    agent_version=None):
        record = self.get(run, owner)
        step = next((item for item in record["units"] if item["unit"] == unit), None)
        if step is None or step["preview"] != preview or step["agent"] != agent:
            raise ValueError("Prévia, unidade ou agente divergente.")
        snapshot = step["snapshot"] or {}
        if (not snapshot.get("changes") or snapshot.get("errors") or not step["budget"]
                or step["state"] not in {"AUTORIZADA", "AGUARDANDO_GRAVACAO"}):
            raise ValueError("Confirme uma prévia íntegra antes de autorizar a gravação.")
        # Acréscimos em várias páginas seguem em um único POST com a grade completa (operations.op380.prepare_write).
        # Agentes anteriores a 0.2.21 recusam esse formato; a recusa ocorre aqui, antes de qualquer reserva.
        positions = {row[0]: index for index, row in enumerate(snapshot["before"]["rows"])}
        pages = {positions[change["event"]] // FORM_PAGE_SIZE for change in snapshot["changes"]
                 if change["event"] in positions}
        if len(pages) > 1 and agent_version is not None and not agent_version_at_least(agent_version, MULTIPAGE_AGENT_VERSION):
            raise ValueError("Acréscimos em mais de uma página exigem o agente 0.2.21 ou superior.")
        if (not created_budget(snapshot["before"]) and agent_version is not None
                and not agent_version_at_least(agent_version, FIRST_WRITE_AGENT_VERSION)):
            raise ValueError("A primeira gravação de um orçamento exige o agente 0.2.26 ou superior.")
        key = record["company"], record["year"], unit, step["budget"]
        identity = self.unit_identity(step["body"]["records"])
        payload = {"unidade_relatorio": unit, "ano": str(record["year"]), "run": run, "preview": preview,
                   "before": snapshot["before"], "expected": snapshot["expected"]}
        # Confere os limites antes de reservar: um job recusado por tamanho não pode prender a reserva,
        # e um resultado acima do limite só seria detectado depois do POST financeiro.
        needed_payload = len(dump(payload).encode()) + OP380_IDENTITY_MARGIN
        needed_result = len(dump(snapshot["expected"]).encode()) + OP380_RESULT_MARGIN
        if needed_payload > OP380_WRITE_MAX_PAYLOAD_BYTES:
            raise ValueError("A grade excede o limite próprio da gravação OP380.")
        if (max_payload_bytes is not None and needed_payload > max_payload_bytes) or (
                max_result_bytes is not None and needed_result > max_result_bytes):
            raise ValueError("NEXUS_LOCAL_AGENT_MAX_PAYLOAD_BYTES ou NEXUS_LOCAL_AGENT_MAX_RESULT_BYTES "
                             "é insuficiente para esta grade. Nada foi reservado nem enviado.")
        with self.repo._transaction(immediate=True) as db:
            current = db.execute("SELECT state,job FROM op380_units WHERE run=? AND unit=?", (run, unit)).fetchone()
            if current["state"] == "AGUARDANDO_GRAVACAO":
                if current["job"]:
                    return current["job"]
            elif current["state"] == "AUTORIZADA":
                if db.execute("SELECT 1 FROM op380_confirmed WHERE (company,year,unit,budget,identity)=(?,?,?,?,?)",
                              (*key, identity)).fetchone():
                    raise ValueError("Esta importação já foi confirmada no orçamento.")
                others = db.execute("""SELECT u.body FROM op380_units u JOIN op380_imports i ON i.id=u.run
                                       WHERE i.company=? AND i.year=? AND u.unit=? AND u.run<>?
                                         AND u.state='CONFIRMADA'""", (record["company"], record["year"], unit, run))
                targets = {(code, month) for code, fields in step["body"]["records"].items()
                           for month, value in enumerate(fields[1:]) if value != "0.00"}
                for other in others:
                    if any((code, month) in targets for code, fields in json.loads(other["body"])["records"].items()
                           for month, value in enumerate(fields[1:]) if value != "0.00"):
                        raise ValueError("Acréscimo sobreposto a uma importação já confirmada.")
                # O número muda na primeira gravação. Uma reserva com número 0 continua valendo para o
                # orçamento criado por ela, e vice-versa, mesmo que a resposta tenha se perdido.
                if db.execute("""SELECT 1 FROM op380_reservations WHERE (company,year,unit)=(?,?,?)
                                 AND budget<>? AND (budget='0' OR ?='0')""", (*key, step["budget"])).fetchone():
                    raise ValueError("Há uma gravação em andamento ou pendente de conferência nesta unidade.")
                if db.execute("INSERT OR IGNORE INTO op380_reservations VALUES (?,?,?,?,?,?)",
                              (*key, run, identity)).rowcount != 1:
                    raise ValueError("Há uma gravação em andamento ou pendente de conferência neste orçamento.")
                db.execute("UPDATE op380_units SET state='AGUARDANDO_GRAVACAO',job=NULL WHERE run=? AND unit=?",
                           (run, unit))
                self.audit(db, run, unit, owner, "GRAVACAO_AUTORIZADA")
            else:
                raise ValueError("A autorização financeira já foi utilizada.")
        job_key = f"op380-write:{run}:{unit}"
        try:
            job = enqueue(payload, job_key)
        except (RuntimeError, ValueError):
            with self.repo._connect() as db:
                existing = db.execute("""SELECT id FROM local_agent_jobs WHERE idempotency_key=?
                                         AND target_agent_id=? AND task=?""",
                                      (job_key, agent, OP380_WRITE)).fetchone()
            if existing is None:
                raise
            job = existing["id"]
        with self.repo._transaction(immediate=True) as db:
            if db.execute("""UPDATE op380_units SET job=? WHERE run=? AND unit=?
                             AND state='AGUARDANDO_GRAVACAO' AND job IS NULL""", (job, run, unit)).rowcount:
                self.audit(db, run, unit, owner, "AGUARDANDO_GRAVACAO")
        return job

    def sync_writes(self, record, lookup):
        for step in record["units"]:
            if step["state"] != "AGUARDANDO_GRAVACAO" or not step["job"]:
                continue
            job = lookup(step)
            if not job or job["status"] in {"QUEUED", "LEASED"}:
                continue
            result = job.get("result") if job["status"] == "SUCCEEDED" else None
            state = result.get("op380_write_state") if isinstance(result, dict) else None
            observed = result.get("op380_grid") if isinstance(result, dict) else None
            if state == "CONFIRMADA":
                try:
                    observed = checked_grid(observed)
                    if not saved_as_proposed(step["snapshot"]["before"], step["snapshot"]["expected"], observed):
                        state = "DIVERGENTE"
                except (TypeError, ValueError, KeyError):
                    state = "CONFERIR"
            if state not in {"CONFIRMADA", "SIMULACAO_EXPIRADA", "NAO_CONFIRMADA", "DIVERGENTE", "CONFERIR"}:
                state = "CONFERIR"
            key = record["company"], record["year"], step["unit"], step["budget"]
            with self.repo._transaction(immediate=True) as db:
                if db.execute("""UPDATE op380_units SET state=?,confirmed=? WHERE run=? AND unit=?
                                 AND state='AGUARDANDO_GRAVACAO' AND job=?""",
                              (state, dump(observed) if observed else None, record["id"], step["unit"],
                               step["job"])).rowcount:
                    if state == "CONFIRMADA":
                        identity = self.unit_identity(step["body"]["records"])
                        db.execute("INSERT INTO op380_confirmed VALUES (?,?,?,?,?)", (*key, identity))
                        if observed["budget"] != step["budget"]:
                            # Reimportar os mesmos valores também é recusado no número atribuído pelo SSW.
                            db.execute("INSERT INTO op380_confirmed VALUES (?,?,?,?,?)",
                                       (*key[:3], observed["budget"], identity))
                    if state in {"CONFIRMADA", "SIMULACAO_EXPIRADA"}:
                        db.execute("DELETE FROM op380_reservations WHERE (company,year,unit,budget)=(?,?,?,?)", key)
                    self.audit(db, record["id"], step["unit"], record["owner"], state)

    def apply_offline(self, run, unit, owner, read, write):
        """Teste integral com transporte simulado. Sem registro como handler Windows."""
        record = self.get(run, owner)
        step = next((item for item in record["units"] if item["unit"] == unit and item["state"] == "AUTORIZADA"), None)
        if step is None:
            raise ValueError("Autorização ausente ou já utilizada.")
        snapshot = step["snapshot"]
        key = record["company"], record["year"], unit, step["budget"]
        identity = self.unit_identity(step["body"]["records"])
        with self.repo._transaction(immediate=True) as db:
            if db.execute("SELECT 1 FROM op380_confirmed WHERE (company,year,unit,budget,identity)=(?,?,?,?,?)",
                          (*key, identity)).fetchone():
                raise ValueError("Importação já confirmada nesta unidade.")
            if db.execute("INSERT OR IGNORE INTO op380_reservations VALUES (?,?,?,?,?,?)",
                          (*key, run, identity)).rowcount != 1:
                raise ValueError("Há uma execução em andamento ou pendente de conferência.")
            if db.execute("UPDATE op380_units SET state='EM_ENVIO' WHERE run=? AND unit=? AND state='AUTORIZADA'",
                          (run, unit)).rowcount != 1:
                raise ValueError("A autorização já foi utilizada.")
            self.audit(db, run, unit, owner, "EM_ENVIO")
        observed = None
        try:
            current = checked_grid(read())
            if not same_grid(current, snapshot["before"]):
                state = "SIMULACAO_EXPIRADA"
            else:
                try:
                    write(snapshot["expected"])
                except Exception:
                    # A próxima operação só consulta. A tentativa de escrita é única.
                    pass
                observed = checked_grid(read())
                if saved_as_proposed(snapshot["before"], snapshot["expected"], observed):
                    state = "CONFIRMADA"
                elif same_grid(observed, snapshot["before"]):
                    state = "NAO_CONFIRMADA"
                else:
                    state = "DIVERGENTE"
        except Exception:
            state = "CONFERIR"
        with self.repo._transaction(immediate=True) as db:
            db.execute("UPDATE op380_units SET state=?,confirmed=? WHERE run=? AND unit=?",
                       (state, dump(observed) if observed else None, run, unit))
            if state == "CONFIRMADA":
                db.execute("INSERT INTO op380_confirmed VALUES (?,?,?,?,?)", (*key, identity))
            if state in {"CONFIRMADA", "SIMULACAO_EXPIRADA"}:
                db.execute("DELETE FROM op380_reservations WHERE (company,year,unit,budget)=(?,?,?,?)", key)
            self.audit(db, run, unit, owner, state)
        return state
