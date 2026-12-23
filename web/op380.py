"""OP380 — prévia delegada ao agente individual e auditoria persistente."""

import csv
from datetime import date, timedelta
from io import StringIO
import logging
import re
import secrets

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from modules.local_agent.config import OP380_AUTHORIZE, OP380_QUEUE_SECONDS, OP380_WRITE, load_server_settings
from modules.local_agent.delegation import enqueue_ssw_task, individual_permission_ceiling
from modules.local_agent.repository import LocalAgentRepository, utc_now, utc_text
from modules.op380_repository import BudgetRuns
from operations.op380 import MAX_UPLOAD, MONTHS, TASK, UNCREATED_BUDGET, UNITS, WRITE_BLOCK, amount, created_budget, read_workbook
from ssw.domains import client_domain
from web.session_store import RemoteAuthenticatedClient, obter_client


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/op380")
templates = Jinja2Templates(directory="web/templates")
PRIVATE = {"Cache-Control": "private, no-store"}


def access(request, scope=TASK):
    client = obter_client(request)
    if not isinstance(client, RemoteAuthenticatedClient) or not request.session.get("ssw_session_id"):
        raise HTTPException(401, "Entre com uma sessão SSW do agente individual.")
    settings = load_server_settings()
    repo = LocalAgentRepository(settings.database_path)
    if (not settings.enabled or client.agent_id in settings.tokens
            or client.agent_id not in repo.bound_agents(dominio=client.dominio, usuario=client.usuario)):
        raise HTTPException(403, "Agente não vinculado à identidade.")
    state = repo.permission_state(client.agent_id, individual_permission_ceiling(settings))
    if not state or TASK not in state["permissions"]:
        raise HTTPException(403, "OP380 indisponível para este perfil ou dispositivo.")
    if scope not in state["permissions"]:
        raise HTTPException(403, "Permissão OP380 indisponível para este perfil.")
    request.state.op380_can_authorize = OP380_AUTHORIZE in state["permissions"]
    request.state.op380_can_write = OP380_WRITE in state["permissions"]
    request.state.op380_agent_version = state.get("version") or "0"
    return client, f"{client.dominio.casefold()}/{client.usuario.casefold()}", BudgetRuns(repo)


def validate_csrf(request, token):
    issued = request.session.get("op380_csrf", "")
    if not issued or not secrets.compare_digest(issued, token):
        raise HTTPException(403, "Reabra a tela da OP380 antes de continuar.")


def owned(runs, run, owner):
    try:
        return runs.get(run, owner)
    except LookupError:
        raise HTTPException(404, "Execução OP380 não encontrada.") from None


# Categorias que o agente registra em error_message: "Exceção: falha no handler (categoria)".
FAILURES = {
    "timeout": "O SSW não respondeu no prazo.",
    "connection": "A conexão com o SSW foi interrompida durante a consulta.",
    "dns": "O agente não localizou o endereço do SSW na rede.",
    "proxy": "O proxy recusou ou interrompeu o acesso ao SSW. Confira Configurar proxy no agente.",
    "tls": "O certificado da conexão com o SSW não foi aceito.",
    "http": "O SSW devolveu um erro HTTP.",
    "transport": "O Chromium do agente não concluiu a requisição ao SSW.",
}


AGENT_LOST = "O agente deixou de responder durante a consulta."
NOT_CLAIMED = f"O agente não buscou a tarefa em {OP380_QUEUE_SECONDS // 60} minutos."


def failure_issue(job, repo):
    """Causa de uma consulta malsucedida. O agente 0.2.24 chama toda recusa de sessão de session_expired."""
    message = job["error_message"] or ""
    if job["status"] == "CANCELLED":
        return NOT_CLAIMED if "expirou na fila" in message else "A consulta foi cancelada antes de terminar."
    if message.startswith("Lease expirado"):
        return AGENT_LOST
    found = re.search(r"\(([a-z_]+)\)\s*\Z", message)
    category = found[1] if found else ""
    if category != "session_expired":
        return FAILURES.get(category, "O agente encontrou um erro interno na consulta. Confira o log do agente.")
    if job["progress_total"]:
        return "O SSW pediu nova autenticação durante a consulta. Entre no Nexus novamente e repita a consulta."
    # O agente só informa progresso depois de conferir domínio, usuário, vínculo e unidade.
    sent = job["payload"].get("unidade")
    binding = (job["concurrency_key"] or "").removeprefix("ssw.session:")
    opened = repo.session_status(
        agent_id=job["target_agent_id"], session_binding=binding,
        offline_seconds=load_server_settings().agent_offline_seconds)["observed_unit"] if binding else ""
    if sent and opened and sent != opened:
        return (f"Unidade divergente: o SSW abriu em {opened}, mas a tarefa foi enviada com {sent}. "
                "O agente recusou antes de acessar o SSW. Repita a consulta.")
    return ("O agente recusou a identidade da tarefa antes de acessar o SSW: a sessão deste login não está mais "
            "aberta ou difere em domínio, usuário ou unidade. Faça novo login no Nexus e repita a consulta.")


def sync(record, runs):
    def lookup(unit):
        job = runs.repo.get_job(unit["job"], log_limit=0)
        if not job or job["target_agent_id"] != unit["agent"] or job["task"] != TASK:
            return {"status": "LOST", "issue": "A tarefa desta consulta não foi localizada na fila do agente."}
        if job["status"] == "LEASED" and job["lease_expires_at"] < utc_text(utc_now()):
            return {"status": "LOST", "issue": AGENT_LOST}
        if job["status"] == "QUEUED" and job["created_at"] < utc_text(utc_now() - timedelta(seconds=OP380_QUEUE_SECONDS)):
            runs.repo.request_cancel(unit["job"])
            return {"status": "LOST", "issue": NOT_CLAIMED}
        if job["status"] in {"FAILED", "CANCELLED"}:
            job["issue"] = failure_issue(job, runs.repo)
            logger.warning("OP380 consulta falhou job=%s filial=%s unidade_sessao=%s progresso=%s causa=%s",
                           job["id"], unit["unit"], job["payload"].get("unidade"), job["progress_total"], job["issue"])
        return job
    runs.sync(record, lookup)
    record = owned(runs, record["id"], record["owner"])
    def write_lookup(unit):
        job = runs.repo.get_job(unit["job"], log_limit=0)
        if not job or job["target_agent_id"] != unit["agent"] or job["task"] != OP380_WRITE:
            return None
        return job
    runs.sync_writes(record, write_lookup)
    return owned(runs, record["id"], record["owner"])


def session_identity(client, repo):
    """Identidade do job com a unidade em que o SSW abriu, e não a digitada no login do Nexus.

    A filial orçada segue à parte, em unidade_relatorio. O agente continua conferindo
    domínio, usuário, vínculo e unidade antes de qualquer requisição ao SSW.
    """
    identity = client.identity_payload()
    session = repo.session_status(agent_id=client.agent_id, session_binding=client.session_binding,
                                  offline_seconds=load_server_settings().agent_offline_seconds)
    if session["state"] in {"authenticated", "busy"} and session["observed_unit"]:
        identity["unidade"] = session["observed_unit"]
    return identity


def queue_units(client, owner, runs, record, selected=None):
    candidates = {"IMPORTADA", "ERRO_CONSULTA", "DIVERGENCIAS", "SIMULACAO_EXPIRADA"}
    errors = {}
    for unit in record["units"]:
        code = unit["unit"]
        if selected and code != selected:
            continue
        reread = unit["state"] == "SIMULADA" and unit["budget"] == "0"
        if unit["state"] not in candidates and not reread and not (unit["state"] == "AGUARDANDO_AGENTE" and not unit["job"]):
            continue
        try:
            runs.queue(record["id"], code, owner, client.agent_id, lambda year, key: enqueue_ssw_task(
                TASK, {**session_identity(client, runs.repo), "unidade_relatorio": code, "ano": str(year)},
                idempotency_key=key, concurrency_key=f"ssw.session:{client.session_binding}",
                target_agent_id=client.agent_id, priority=40))
        except (ValueError, RuntimeError) as exc:
            errors[code] = str(exc)
    return errors


def dashboard(record):
    def money(row):
        return [str(amount(value)) if value else None for value in row[2:14]]

    result = []
    for unit in record["units"]:
        snapshot = unit["snapshot"] or {}
        before = snapshot.get("before")
        after = snapshot.get("expected")
        rows = []
        if before and after:
            changes = {(c["event"], c["month"]): c["addition"] for c in snapshot["changes"]}
            for original, projected in zip(before["rows"], after["rows"], strict=True):
                rows.append({"event": original[0], "description": original[1],
                             "before": money(original), "after": money(projected),
                             "addition": [changes.get((original[0], m), "0.00") for m in MONTHS]})
        result.append({"unit": unit["unit"], "state": unit["state"],
                       "phase": ("EM_GRAVACAO" if unit["state"] == "AGUARDANDO_GRAVACAO" else "EM_CONSULTA")
                       if unit["job_status"] == "LEASED" else None,
                       "running": bool(unit["job"]) and
                       unit["state"] in {"AGUARDANDO_AGENTE", "AGUARDANDO_GRAVACAO"},
                       "write_retry": unit["state"] == "AGUARDANDO_GRAVACAO" and not unit["job"],
                       # Depois da primeira gravação conferida, vale o número atribuído pelo SSW.
                       "budget": (unit["confirmed"] or before)["budget"] if before else None,
                       "notice": UNCREATED_BUDGET if before and not created_budget(unit["confirmed"] or before) else None,
                       "branch": before["branch"] if before else None, "rows": rows,
                       "errors": unit["body"]["errors"] + snapshot.get("errors", []),
                       "warnings": snapshot.get("warnings", []), "exclusive": snapshot.get("exclusive", []),
                       "changes": snapshot.get("changes", []), "preview": unit["preview"]})
    return result


@router.get("")
def index(request: Request):
    client, owner, runs = access(request)
    return templates.TemplateResponse(request, "op380.html", {
        "csrf": request.session.setdefault("op380_csrf", secrets.token_urlsafe(32)),
        "units": UNITS, "domain": client_domain(client), "year": date.today().year + 1, "history": runs.list(owner),
    }, headers=PRIVATE)


@router.post("/importar")
async def upload(request: Request, csrf: str = Form(...), year: int = Form(...),
                 units: list[str] = Form(default=[]), workbook: UploadFile = File(...),
                 action: str = Form(default="import")):
    client, owner, runs = access(request)
    validate_csrf(request, csrf)
    if action not in {"inspect", "import"}:
        raise HTTPException(422, "Ação de importação inválida.")
    if action == "import" and (not units or len(units) != len(set(units)) or set(units) - set(UNITS)):
        raise HTTPException(422, "Escolha as unidades que fazem parte da importação.")
    if not (workbook.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(422, "Selecione a planilha original XLSX.")
    try:
        file_hash, data, ignored = await run_in_threadpool(
            read_workbook, await workbook.read(MAX_UPLOAD + 1), year, client_domain(client))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if action == "inspect":
        return JSONResponse({"year": year, "domain": client_domain(client), "units": list(data),
                             "ignored": ignored}, headers=PRIVATE)
    if any(unit not in data for unit in units):
        raise HTTPException(422, "Uma das unidades selecionadas está ausente da planilha.")
    run = runs.create(owner, client.dominio.upper(), year, file_hash,
                      {unit: {**data[unit], "ignored": ignored} for unit in units})
    # Importação idêntica reabre a mesma execução: consultas pendentes ou malsucedidas ganham novo job
    # na sessão atual. Prévias, autorizações e gravações existentes nunca são refeitas aqui.
    record = await run_in_threadpool(lambda: sync(owned(runs, run, owner), runs))
    record["units"] = [u for u in record["units"]
                       if u["state"] in {"IMPORTADA", "AGUARDANDO_AGENTE", "ERRO_CONSULTA"}
                       or (u["state"] in {"DIVERGENCIAS", "SIMULADA"} and u["budget"] == "0")]
    errors = await run_in_threadpool(queue_units, client, owner, runs, record)
    if errors:
        # Session storage carries only affected unit codes, never a transport exception.
        request.session["op380_dispatch"] = {"run": run, "units": list(errors)}
    return RedirectResponse(f"/op380/{run}", status_code=303)


@router.post("/simular")
def start(request: Request, csrf: str = Form(...), run: str = Form(...), unit: str = Form(default="")):
    client, owner, runs = access(request)
    validate_csrf(request, csrf)
    # Sem sincronizar, uma falha ainda não lida seria tratada como consulta em andamento.
    record = sync(owned(runs, run, owner), runs)
    if unit and unit not in {entry["unit"] for entry in record["units"]}:
        raise HTTPException(404, "Unidade não encontrada nesta importação.")
    errors = queue_units(client, owner, runs, record, unit)
    if request.headers.get("accept") == "application/json":
        return JSONResponse({"errors": errors}, status_code=202, headers=PRIVATE)
    if errors:
        request.session["op380_dispatch"] = {"run": run, "units": list(errors)}
    return RedirectResponse(f"/op380/{run}", status_code=303)


@router.get("/{run}")
def view(request: Request, run: str):
    _, owner, runs = access(request)
    record = sync(owned(runs, run, owner), runs)
    dispatch = request.session.get("op380_dispatch", {})
    if dispatch.get("run") == run:
        request.session.pop("op380_dispatch")
    return templates.TemplateResponse(request, "op380.html", {
        "csrf": request.session.setdefault("op380_csrf", secrets.token_urlsafe(32)),
        "run": record, "overlaps": runs.overlaps(record), "write_block": WRITE_BLOCK, "months": MONTHS,
        "dashboard": dashboard(record), "audit": runs.history(run),
        "ignored": next((unit["body"].get("ignored", []) for unit in record["units"]), []),
        "can_authorize": getattr(request.state, "op380_can_authorize", False),
        "can_write": getattr(request.state, "op380_can_write", False),
        "dispatch": dispatch.get("units", []) if dispatch.get("run") == run else [],
    }, headers=PRIVATE)


@router.get("/{run}/status")
def status(request: Request, run: str, details: bool = False):
    _, owner, runs = access(request)
    record = sync(owned(runs, run, owner), runs)
    if details:
        return JSONResponse({"units": dashboard(record), "audit": runs.history(run)}, headers=PRIVATE)
    return JSONResponse([{"unit": unit["unit"], "state": unit["state"],
                          "phase": ("EM_GRAVACAO" if unit["state"] == "AGUARDANDO_GRAVACAO" else "EM_CONSULTA")
                          if unit["job_status"] == "LEASED" else None,
                          "revision": [unit["generation"], unit["job_status"], unit["state"]]}
                         for unit in record["units"]], headers=PRIVATE)


@router.post("/{run}/autorizar")
def authorize(request: Request, run: str, csrf: str = Form(...), unit: str = Form(...), preview: str = Form(...)):
    validate_csrf(request, csrf)
    _, owner, runs = access(request, OP380_AUTHORIZE)
    owned(runs, run, owner)
    try:
        runs.authorize(run, unit, owner, preview)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if request.headers.get("accept") == "application/json":
        return JSONResponse({"unit": unit, "status": "AUTORIZADA"}, headers=PRIVATE)
    return RedirectResponse(f"/op380/{run}", status_code=303)


@router.post("/{run}/gravar")
def authorize_write(request: Request, run: str, csrf: str = Form(...), unit: str = Form(...),
                    preview: str = Form(...), confirmacao: str = Form(...)):
    validate_csrf(request, csrf)
    client, owner, runs = access(request, OP380_WRITE)
    if confirmacao != f"GRAVAR {unit}":
        raise HTTPException(422, "Digite GRAVAR e a sigla da unidade para autorizar a gravação.")
    owned(runs, run, owner)
    settings = load_server_settings()
    try:
        runs.queue_write(run, unit, owner, client.agent_id, preview,
                         lambda payload, key: enqueue_ssw_task(
                             OP380_WRITE, {**session_identity(client, runs.repo), **payload},
                             idempotency_key=key, concurrency_key=f"ssw.session:{client.session_binding}",
                             target_agent_id=client.agent_id, priority=40),
                         max_payload_bytes=settings.max_payload_bytes, max_result_bytes=settings.max_result_bytes,
                         agent_version=getattr(request.state, "op380_agent_version", None))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from None
    return RedirectResponse(f"/op380/{run}", status_code=303)


@router.get("/{run}/auditoria.csv")
def report(request: Request, run: str):
    _, owner, runs = access(request)
    record = sync(owned(runs, run, owner), runs)
    stream = StringIO()
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(["Usuário", "Exercício", "Unidade", "Evento", "Mês", "Anterior", "Acréscimo", "Esperado",
                     "Confirmado", "Estado", "Importado em"])
    timestamps = {row["unit"]: row["occurred"] for row in reversed(runs.history(run))}
    label = record["owner"]
    if label.startswith(("=", "-", "+", "@", "\t", "\r", "\n")):
        label = "'" + label
    for unit in record["units"]:
        changes = (unit["snapshot"] or {}).get("changes", [])
        confirmed = {row[0]: row for row in (unit["confirmed"] or {}).get("rows", [])}
        for change in changes or [{}]:
            row = confirmed.get(change.get("event"))
            value = str(amount(row[MONTHS.index(change["month"]) + 2])) if row else ""
            writer.writerow([label, record["year"], unit["unit"], change.get("event"), change.get("month"),
                             change.get("before"), change.get("addition"), change.get("expected"), value,
                             unit["state"], timestamps.get(unit["unit"], record["created"])])
    return Response("\ufeff" + stream.getvalue(), media_type="text/csv", headers={
        **PRIVATE, "Content-Disposition": 'attachment; filename="op380-auditoria.csv"',
    })
