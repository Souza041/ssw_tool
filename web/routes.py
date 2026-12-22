import json
import re
import time
import os
import secrets
import base64

import uuid
import shutil

from tools.renomeador.service import processar_carrier_lg

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse
from web.templates_assets import Jinja2Templates
from fastapi import UploadFile, File

from operations.op103.report import OP103Report
from operations.op150.report import executar_op150_job
from operations.op455.report import executar_op455_job
from operations.op488.report import executar_op488_job
from operations.op001.coleta import OP001Coleta
from operations.op001.batch import processar_planilha_nfd
from operations.op535.workflow import executar_op535
from ssw.client import SSWClient
from ssw.settings import settings as ssw_settings

from operations.op001.batch_transporte import aviso_resultado_transporte, processar_planilha_transporte

from web.jobs import (
    JOBS, _expire_manual_results, add_log, criar_job, executar_job, set_progress,
    manual_result_file, manual_workbook, start_manual_ssw, await_manual_ssw,
    manual_resume_available,
    MonitoringDetached,
)
from modules.local_agent.config import MANUAL_SSW_ROUTES
from web.automation_metrics import snapshot
from modules.health_center.routes import dashboard_context, dependency_dashboard_context
from web.admin_access import is_admin
from fastapi import HTTPException, Query

from web.session_store import (
    RemoteAuthenticatedClient,
    criar_sessao,
    exigir_client,
    remover_sessao,
    obter_client,
)

from operations.op101.batch_comprovantes import executar_op101_comprovantes_job

from operations.incidentes.workflow import executar_incidentes_op930
from modules.ocorrencia_73.observabilidade import usuario_pode_observar
from ssw.domains import account_name, allowed_domains, client_domain, domain_allowed, normalize_domain

router = APIRouter()
templates = Jinja2Templates(directory="web/templates")
templates.context_processors.append(lambda request: {"is_admin": is_admin(request)})


def _remote_auth_enabled() -> bool:
    return os.getenv("NEXUS_SSW_REMOTE_AUTH_ENABLED", "false").strip().casefold() in {
        "1", "true", "yes", "sim", "on",
    }


def _use_manual_agent() -> bool:
    from modules.local_agent.delegation import delegation_enabled

    return _remote_auth_enabled() or delegation_enabled()

def validar_login(request: Request):
    if not request.session.get("ssw_session_id"):
        return RedirectResponse("/login", status_code=303)

    if not obter_client(request):
        return RedirectResponse("/login", status_code=303)

    return None

def criar_client_logado() -> SSWClient:
    client = SSWClient()
    client.login()
    client.open_menu()
    return client

@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    request.session["login_csrf"] = secrets.token_urlsafe(32)
    request.session["remote_auth_binding"] = secrets.token_urlsafe(48)
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "browser_auth": ssw_settings.auth_mode == "browser" or _remote_auth_enabled(),
            "login_csrf": request.session["login_csrf"],
            "domains": allowed_domains(),
        },
    )


@router.get("/api/ssw-session-status")
def ssw_session_status(request: Request):
    client = obter_client(request)
    if client is None:
        return {
            "state": "reauthentication_required",
            "message": "Sessao SSW ausente. Realize nova autenticacao humana.",
            "operation": "",
            "observed_unit": "",
        }
    status = getattr(client, "session_status", None)
    if not callable(status):
        return {
            "state": "authenticated",
            "message": "Sessao SSW autenticada.",
            "operation": "",
            "observed_unit": str(getattr(client, "unidade", "") or ""),
        }
    return status()


@router.post("/login")
def login_run(
    request: Request,
    dominio: str = Form(...),
    cpf: str = Form(""),
    usuario: str = Form(...),
    senha: str = Form(""),
    unidade: str = Form(...),
    agent_id: str = Form(""),
    login_csrf: str = Form(""),
):
    try:
        expected_csrf = str(request.session.get("login_csrf") or "")
        if not expected_csrf or not secrets.compare_digest(expected_csrf, login_csrf):
            raise ValueError("Sessao de login invalida. Recarregue a pagina.")
        dominio = normalize_domain(dominio)
        if not domain_allowed(dominio):
            raise PermissionError("Domínio SSW não autorizado neste Nexus.")
        cpf = "".join(ch for ch in cpf if ch.isdigit())
        if not _remote_auth_enabled() and ssw_settings.auth_mode != "browser" and len(cpf) != 11:
            raise ValueError("Informe um CPF com 11 dígitos.")

        if _remote_auth_enabled():
            from modules.local_agent.config import load_server_settings, remote_auth_agent_for
            from modules.local_agent.remote_auth import RemoteIdentity, broker
            from modules.local_agent.repository import LocalAgentRepository

            settings = load_server_settings()
            repository = LocalAgentRepository(
                settings.database_path,
                max_payload_bytes=settings.max_payload_bytes,
                max_result_bytes=settings.max_result_bytes,
                max_log_bytes=settings.max_log_bytes,
            )
            provisional = False
            eligible_agents = repository.bound_agents(dominio=dominio, usuario=usuario)
            if agent_id:
                provisional = repository.provisional_agent_id(agent_id)
                if agent_id not in eligible_agents and not provisional:
                    raise PermissionError("Agente de destino não pertence a esta identidade.")
            elif len(eligible_agents) == 1:
                agent_id = eligible_agents[0]
            elif len(eligible_agents) > 1:
                raise ValueError("Informe o identificador do agente de destino exibido no aplicativo.")
            else:
                agent_id = remote_auth_agent_for(
                    settings, dominio=dominio, usuario=usuario
                )
            if not repository.agent_online(
                agent_id, offline_seconds=settings.agent_offline_seconds
            ):
                raise ConnectionError(
                    f"O Nexus Local Agent deste computador está offline ou em outro perfil. "
                    f"Abra-o, selecione o perfil {dominio}/{usuario} e tente novamente."
                )
            binding = str(request.session.get("remote_auth_binding") or "")
            request_id = broker.create(
                RemoteIdentity(dominio, usuario, unidade, binding),
                session_binding=binding,
                ttl_seconds=settings.remote_auth_request_ttl_seconds,
                per_minute=settings.remote_auth_per_minute,
                max_pending=settings.remote_auth_max_pending,
                target_agent_id=agent_id,
            )
            result = broker.wait_and_consume(
                request_id,
                session_binding=binding,
                timeout_seconds=settings.remote_auth_timeout_seconds,
            )
            if not result.accepted:
                raise PermissionError("O agente Windows nao confirmou a autenticacao SSW.")
            if provisional:
                from modules.local_agent.delegation import individual_permission_ceiling
                if not repository.bind_provisional_agent(
                    agent_id=result.agent_id, token_identity=f"{result.dominio}/{result.usuario}",
                    ceiling=individual_permission_ceiling(settings),
                ):
                    raise PermissionError("Dispositivo não está disponível para vínculo.")
            client = RemoteAuthenticatedClient(
                dominio=result.dominio,
                usuario=result.usuario,
                unidade=result.unidade,
                session_binding=result.session_binding,
                agent_id=result.agent_id,
            )
        else:
            client = SSWClient(
                dominio=dominio,
                cpf=cpf,
                usuario=usuario,
                senha=senha,
                unidade=unidade,
            )
            client.login()
            client.open_menu()

        remover_sessao(request)
        session_id = criar_sessao(client)
        request.session["ssw_session_id"] = session_id
        request.session["ssw_dominio"] = client_domain(client)
        # Vínculo de uso único: voltar à página e entrar em outro domínio nunca repete o anterior.
        request.session["remote_auth_binding"] = secrets.token_urlsafe(48)
        request.session["oc73_observabilidade"] = usuario_pode_observar(
            account_name(client)
        )

        return RedirectResponse("/", status_code=303)

    except Exception as exc:
        if _remote_auth_enabled():
            safe_messages = (ValueError, LookupError, ConnectionError, PermissionError)
            error = str(exc) if isinstance(exc, safe_messages) else (
                "Nao foi possivel confirmar a autenticacao no agente Windows. "
                "Verifique se ele está conectado e tente novamente."
            )
        else:
            error = str(exc)
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": error,
                "browser_auth": ssw_settings.auth_mode == "browser" or _remote_auth_enabled(),
                "login_csrf": request.session.get("login_csrf", ""),
                "domains": allowed_domains(),
                "selected_domain": normalize_domain(dominio),
            },
        )


@router.get("/logout")
def logout(request: Request):
    remover_sessao(request)
    return RedirectResponse("/login", status_code=303)

@router.get("/", response_class=HTMLResponse)
def index(request: Request):
    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse("index.html", {"request": request, "is_admin": is_admin(request)})


@router.get("/admin/observabilidade", response_class=HTMLResponse)
def nexus_observabilidade(
    request: Request,
    dias: int = Query(7, ge=1, le=90),
    modulo: str = Query("", max_length=100),
    status: str = Query("", pattern="^(|done|error|running)$"),
    health_bot: str = Query("", pattern=r"^$|^[a-z][a-z0-9_]{0,99}$"),
    health_status: str = Query("", pattern=r"^$|^(PENDING|RUNNING|SUCCESS|PARTIAL|FAILED|CANCELLED|SKIPPED)$"),
    health_days: int = Query(7, ge=1, le=90),
    health_page: int = Query(1, ge=1, le=1000),
):
    if not obter_client(request):
        return RedirectResponse("/login", status_code=303)
    if not is_admin(request):
        raise HTTPException(status_code=403, detail="Acesso restrito a administradores.")
    return templates.TemplateResponse("admin_observabilidade.html", {
        "request": request, "is_admin": True, "metrics": snapshot(days=dias, module=modulo, status=status),
        "dias": dias, "modulo": modulo, "status": status,
        "health": dashboard_context(
            request, bot_id=health_bot or None, status=health_status or None,
            days=health_days, page=health_page,
        ),
        "health_bot": health_bot, "health_status": health_status,
        "health_days": health_days, "health_page": health_page,
        "dependencies": dependency_dashboard_context(request),
    })

@router.get("/op455", response_class=HTMLResponse)
def op455_form(request: Request):

    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse("op455.html", {"request": request})

@router.post("/op455")
def op455_run(
    request: Request,
    periodos: str = Form(...),
    timeout: int = Form(300),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {'periodos': periodos, 'timeout': timeout}, "OP455")

    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    job = criar_job('OP455')
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_op455_job,
        client,
        periodos,
        timeout,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )

@router.get("/op150", response_class=HTMLResponse)
def op150_form(request: Request):

    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse("op150.html", {"request": request})


@router.post("/op150")
def op150_run(
    request: Request,
    data_inicial: str = Form(...),
    data_final: str = Form(...),
    unidade: str = Form("CWB"),
    nome_unidade: str = Form("RODOBRAS TRANSP RODOVIARIOS"),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {'data_inicial': data_inicial, 'data_final': data_final,
                                       'unidade_relatorio': unidade, 'nome_unidade': nome_unidade}, "OP150")
    try:
        client = exigir_client(request)
    except RuntimeError:
            return RedirectResponse("/login", status_code=303)

    job = criar_job('OP150')
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_op150_job,
        client,
        data_inicial,
        data_final,
        unidade,
        nome_unidade,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )


@router.get("/op103", response_class=HTMLResponse)
def op103_form(request: Request):
    return templates.TemplateResponse("op103.html", {"request": request})


@router.post("/op103", response_class=HTMLResponse)
def op103_run(
    request: Request,
    data_inicial: str = Form(...),
    data_final: str = Form(...),
    unidade_base: str = Form("CWB"),
    unidade_coleta: str = Form("CWB"),
    unidade_destinataria: str = Form("CWB"),
    tipo_consulta: str = Form("coleta"),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {'data_inicial': data_inicial, 'data_final': data_final, 'unidade_base': unidade_base,
                                       'unidade_coleta': unidade_coleta, 'unidade_destinataria': unidade_destinataria,
                                       'tipo_consulta': tipo_consulta}, "OP103")
    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    op103 = OP103Report(client)

    arquivo = op103.gerar_e_baixar_devolucao(
        output_dir=Path("downloads"),
        data_inicial=data_inicial,
        data_final=data_final,
        unidade_base=unidade_base,
        unidade_coleta=unidade_coleta,
        unidade_destinataria=unidade_destinataria,
        tipo_consulta=tipo_consulta,
    )

    return templates.TemplateResponse(
        "op103.html",
        {
            "request": request,
            "success": True,
            "arquivo": arquivo,
            "download_url": f"/downloads/{arquivo.name}",
        },
    )


@router.get("/op488", response_class=HTMLResponse)
def op488_form(request: Request):

    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse("op488.html", {"request": request})

@router.post("/op488")
def op488_run(
    request: Request,
    unidade: str = Form("CWB"),
    cod_evento: str = Form(...),
    evento: str = Form(...),
    mes_comp: str = Form(...),
    sit_desp: str = Form("X"),
    sit_arq: str = Form("T"),
    timeout: int = Form(300),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {'unidade_relatorio': unidade, 'cod_evento': cod_evento, 'evento': evento,
                                       'mes_comp': mes_comp, 'sit_desp': sit_desp, 'sit_arq': sit_arq, 'timeout': timeout}, "OP488")
    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    job = criar_job('OP488')
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_op488_job,
        client,
        unidade,
        cod_evento,
        evento,
        mes_comp,
        sit_desp,
        sit_arq,
        timeout,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )

@router.get("/op535", response_class=HTMLResponse)
def op535_form(request: Request):
    redirect = validar_login(request)

    if redirect:
        return redirect

    return templates.TemplateResponse(
        "op535.html",
        {
            "request": request,
        },
    )


@router.post("/op535")
def op535_run(
    request: Request,
    timeout: int = Form(300),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {'timeout': timeout}, "OP535")
    try:
        client = exigir_client(request)

    except RuntimeError:
        return RedirectResponse(
            "/login",
            status_code=303,
        )

    job = criar_job('OP535')

    add_log(
        job,
        "Job OP535 criado.",
    )

    executar_job(
        job,
        executar_op535_job,
        client,
        timeout,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )


def executar_op535_job(
    job,
    client: SSWClient,
    timeout: int,
) -> list[dict]:
    add_log(
        job,
        "Sessão SSW carregada.",
    )

    add_log(
        job,
        "Iniciando consulta de regimes "
        "tributários OP535.",
    )

    arquivo_saida = executar_op535(
        client=client,
        output_dir=Path("downloads"),
        timeout_seconds=timeout,
        job=job,
    )

    arquivos = [{
        "name": arquivo_saida.name,
        "url": f"/downloads/{arquivo_saida.name}",
        "periodo": (
            "OP535 - Regime Tributário"
        ),
    }]

    job.result_files = arquivos

    return arquivos

@router.get("/debitos", response_class=HTMLResponse)
def debitos_form(request: Request):
    redirect = validar_login(request)
    if redirect:
        return redirect

    csrf = request.session.setdefault("debitos_csrf", secrets.token_urlsafe(32))
    return templates.TemplateResponse("debitos.html", {"request": request, "csrf_token": csrf})


@router.post("/debitos")
async def debitos_run(
    request: Request,
    arquivo_excel: UploadFile = File(...),
    modo: str = Form("completo"),
    csrf_token: str = Form(...),
):
    from modules.local_agent.delegation import delegation_enabled

    task = MANUAL_SSW_ROUTES["/debitos"]
    if not delegation_enabled(task):
        raise HTTPException(503, "Débitos aguarda homologação e habilitação explícita.")
    expected = request.session.get("debitos_csrf")
    if not expected or not secrets.compare_digest(csrf_token, expected):
        raise HTTPException(403, "Reabra a tela antes de executar.")
    return start_manual_ssw(request, task, {**await manual_workbook(arquivo_excel), "modo": modo}, "Débitos")


@router.get("/op001", response_class=HTMLResponse)
def op001_form(request: Request):

    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse("op001.html", {"request": request})


@router.post("/op001")
async def op001_run(
    request: Request,
    arquivo_excel: UploadFile = File(...),
):
    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    from modules.local_agent.delegation import delegation_enabled, enqueue_ssw_task
    content = await arquivo_excel.read()
    if delegation_enabled("ssw.op001.nfd"):
        identity = getattr(client, "identity_payload", None)
        if not callable(identity):
            raise HTTPException(status_code=409, detail="A OP001 remota exige uma sessão autenticada no agente Windows.")
        safe_name = Path(arquivo_excel.filename or "entrada.xlsx").name
        job = criar_job("OP001 NFD")
        try:
            remote_job_id = enqueue_ssw_task(
                "ssw.op001.nfd",
                {
                    "filename": safe_name,
                    "workbook_base64": base64.b64encode(content).decode("ascii"),
                    **identity(),
                },
                idempotency_key=None,
                concurrency_key=f"ssw.session:{client.session_binding}",
                priority=40,
                target_agent_id=client.agent_id,
            )
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        job.remote_id, job.agent_id, job.manual_task = remote_job_id, client.agent_id, "ssw.op001.nfd"
        job.manual_identity = client.identity_payload()
        executar_job(job, executar_job_remoto_op001, remote_job_id, "OP001 - Coletas NFD")
        return RedirectResponse(url=f"/jobs/{job.id}", status_code=303)

    uploads_dir = Path("uploads")
    uploads_dir.mkdir(exist_ok=True)

    input_file = uploads_dir / arquivo_excel.filename

    with input_file.open("wb") as f:
        f.write(content)

    output_file = Path("downloads") / f"processado_{arquivo_excel.filename}"

    job = criar_job('OP001 NFD')
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_op001_nfd_job,
        client,
        input_file,
        output_file,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )

@router.get("/op001-transporte", response_class=HTMLResponse)
def op001_transporte_form(request: Request):

    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse(
        "op001_transporte.html",
        {"request": request},
    )


@router.post("/op001-transporte")
async def op001_transporte_run(
    request: Request,
    arquivo_excel: UploadFile = File(...),
):
    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    from modules.local_agent.delegation import delegation_enabled, enqueue_ssw_task
    owner = request.session["ssw_session_id"]
    content = await arquivo_excel.read()
    safe_name = Path(str(arquivo_excel.filename or "entrada.xlsx").replace("\\", "/")).name
    if safe_name in {"", ".", ".."}:
        raise HTTPException(status_code=422, detail="Nome de arquivo OP001 inválido.")
    if delegation_enabled("ssw.op001.transporte"):
        identity = getattr(client, "identity_payload", None)
        if not callable(identity):
            raise HTTPException(status_code=409, detail="A OP001 remota exige uma sessão autenticada no agente Windows.")
        try:
            remote_job_id = enqueue_ssw_task(
                "ssw.op001.transporte",
                {
                    "filename": safe_name,
                    "workbook_base64": base64.b64encode(content).decode("ascii"),
                    **identity(),
                },
                idempotency_key=None,
                concurrency_key=f"ssw.session:{client.session_binding}",
                priority=40,
                target_agent_id=client.agent_id,
            )
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        job = criar_job("OP001 Transporte")
        job.owner = owner
        job.remote_id, job.agent_id, job.manual_task = remote_job_id, client.agent_id, "ssw.op001.transporte"
        job.manual_identity = client.identity_payload()
        executar_job(job, executar_job_remoto_op001, remote_job_id, "OP001 - Coletas Transporte")
        return RedirectResponse(url=f"/jobs/{job.id}", status_code=303)

    job = criar_job('OP001 Transporte')
    job.owner = owner
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_op001_transporte_job,
        client,
        safe_name,
        content,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )

@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_status(request: Request, job_id: str):
    _visible_web_job(request, job_id)
    return templates.TemplateResponse(
        "job_status.html",
        {
            "request": request,
            "job_id": job_id,
        },
    )

@router.get("/jobs/{job_id}/stream")
def job_stream(request: Request, job_id: str):
    _visible_web_job(request, job_id)

    def event_generator():
        job = JOBS.get(job_id)

        if not job:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Job não encontrado.'})}\n\n"
            return

        yield f"data: {json.dumps({'type':'log','message':'Conectado ao monitor.'})}\n\n"

        while True:
            while not job.logs.empty():
                mensagem = job.logs.get()
                yield f"data: {json.dumps({'type': 'log', 'message': mensagem})}\n\n"

                yield f"data: {json.dumps({'type': 'progress', 'progress': job.progress, 'total': job.total, 'started_at': job.started_at, 'server_now': datetime.now().astimezone().isoformat(), 'connection_state': job.connection_state})}\n\n"

            if job.status == "done":
                payload = {
                    "type": "done",
                    "files": job.result_files,
                    "progress": job.progress,
                    "total": job.total,
                    "finished_at": job.finished_at or datetime.now().astimezone().isoformat(),
                    "started_at": job.started_at,
                }
                if job.outcome:
                    payload["outcome"] = job.outcome
                if job.publication_status:
                    payload["publication_status"] = job.publication_status
                if job.xml_coverage:
                    payload["xml_coverage"] = job.xml_coverage
                if manual_resume_available(job):
                    payload["resume_available"] = True
                if (job.owner or job.module == "OP930") and job.error:
                    payload["warning"] = job.error

                yield f"data: {json.dumps(payload)}\n\n"
                return

            if job.status == "error":
                yield f"data: {json.dumps({'type': 'error', 'message': job.error or 'Erro desconhecido.', 'outcome': job.outcome or 'failed', 'publication_status': job.publication_status, 'started_at': job.started_at, 'finished_at': job.finished_at or datetime.now().astimezone().isoformat()})}\n\n"
                return
            if job.status == "detached":
                yield f"data: {json.dumps({'type': 'detached', 'remote_id': job.remote_id, 'message': job.error})}\n\n"
                return

            time.sleep(1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _visible_web_job(request: Request, job_id: str):
    from web.jobs import load_durable_op930

    job = JOBS.get(job_id) or load_durable_op930(job_id)
    if job is not None and job.result_dir is not None:
        client = obter_client(request)
        if (not isinstance(client, RemoteAuthenticatedClient)
                or client.agent_id != job.agent_id
                or any(client.identity_payload().get(key) != job.manual_identity.get(key)
                       for key in ("dominio", "usuario", "unidade"))):
            raise HTTPException(404, "Execução não encontrada.")
        job.owner = request.session.get("ssw_session_id")
        return job
    if job is not None and job.owner is not None:
        if not obter_client(request) or request.session.get("ssw_session_id") != job.owner:
            client = obter_client(request)
            if (not isinstance(client, RemoteAuthenticatedClient)
                    or client.agent_id != job.agent_id or not job.manual_identity
                    or any(client.identity_payload().get(key) != job.manual_identity.get(key)
                           for key in ("dominio", "usuario", "unidade"))):
                raise HTTPException(404, "Execução não encontrada.")
            job.owner = request.session.get("ssw_session_id")
    elif job is not None and job.remote_id is not None and job.manual_identity:
        client = obter_client(request)
        if (not isinstance(client, RemoteAuthenticatedClient)
                or client.agent_id != job.agent_id
                or any(client.identity_payload().get(key) != job.manual_identity.get(key)
                       for key in ("dominio", "usuario", "unidade"))):
            raise HTTPException(404, "Execução não encontrada.")
    return job


@router.get("/jobs/{job_id}/arquivos/{index}")
def job_download(request: Request, job_id: str, index: int):
    job = _visible_web_job(request, job_id)
    if job is None or job.owner is None:
        raise HTTPException(404, "Execução não encontrada.")
    return manual_result_file(job, index)


@router.post("/jobs/{job_id}/reconectar")
def reconnect_web_job(request: Request, job_id: str):
    job = _visible_web_job(request, job_id)
    client = obter_client(request)
    if (job is None or job.status != "detached" or not job.remote_id or not job.agent_id
            or not isinstance(client, RemoteAuthenticatedClient) or client.agent_id != job.agent_id):
        raise HTTPException(409, "Acompanhamento não está desconectado.")
    job.status = "running"
    job.error = None
    if job.manual_task in {"ssw.op001.nfd", "ssw.op001.transporte"}:
        executar_job(job, executar_job_remoto_op001, job.remote_id, job.module)
    else:
        executar_job(job, await_manual_ssw, job.manual_task, job.remote_id, job.agent_id)
    return RedirectResponse(f"/jobs/{job.id}", status_code=303)


@router.get("/jobs/remotos/{remote_id}")
def reconnect_remote_job(request: Request, remote_id: str):
    from modules.local_agent.config import load_server_settings
    from modules.local_agent.repository import LocalAgentRepository

    client = obter_client(request)
    if not isinstance(client, RemoteAuthenticatedClient):
        raise HTTPException(403, "Sessão remota necessária.")
    for existing in JOBS.values():
        if existing.remote_id == remote_id and existing.status == "running":
            _visible_web_job(request, existing.id)
            return RedirectResponse(f"/jobs/{existing.id}", status_code=303)
    settings = load_server_settings()
    remote = LocalAgentRepository(settings.database_path).get_job(remote_id)
    if (remote is None or remote["target_agent_id"] != client.agent_id
            or remote["status"] not in {"QUEUED", "LEASED"}
            or any(remote["payload"].get(key) != client.identity_payload().get(key)
                   for key in ("dominio", "usuario", "unidade"))):
        raise HTTPException(404, "Execução remota não encontrada para esta identidade.")
    task = remote["task"]
    if task not in set(MANUAL_SSW_ROUTES.values()) | {"ssw.op001.nfd", "ssw.op001.transporte"}:
        raise HTTPException(404, "Execução remota não acompanhável.")
    module = ("OP930" if task == MANUAL_SSW_ROUTES["/incidentes-op930"] else
              "OP001 Transporte" if task == "ssw.op001.transporte" else
              "OP001 NFD" if task == "ssw.op001.nfd" else task)
    job = criar_job(module)
    job.owner = request.session.get("ssw_session_id")
    job.remote_id, job.agent_id, job.manual_task = remote_id, client.agent_id, task
    if task in {"ssw.op001.nfd", "ssw.op001.transporte"}:
        executar_job(job, executar_job_remoto_op001, remote_id, module)
    else:
        executar_job(job, await_manual_ssw, task, remote_id, client.agent_id)
    return RedirectResponse(f"/jobs/{job.id}", status_code=303)


@router.post("/jobs/{job_id}/retomar")
def resume_op930(request: Request, job_id: str):
    job = _visible_web_job(request, job_id)
    client = obter_client(request)
    if (job is None or not manual_resume_available(job)
            or not isinstance(client, RemoteAuthenticatedClient)
            or client.agent_id != job.agent_id
            or request.session.get("ssw_session_id") != job.owner):
        raise HTTPException(409, "Execução OP930 não está disponível para retomada segura.")
    params = job.manual_params
    return start_manual_ssw(request, MANUAL_SSW_ROUTES["/incidentes-op930"],
                            {**params, "resume_source_id": job_id}, "OP930")


def executar_op001_nfd_job(
    job,
    client: SSWClient,
    input_file: Path,
    output_file: Path,
) -> list[dict]:
    add_log(job, "Sessão SSW carregada.")

    add_log(job, "Abrindo OP001...")
    op001 = OP001Coleta(client)
    op001.open(unidade="CWB")

    add_log(job, "Iniciando processamento da planilha NFD.")

    arquivo_saida = processar_planilha_nfd(
        op001=op001,
        input_file=input_file,
        output_file=output_file,
        job=job,
    )

    add_log(job, f"Planilha final gerada: {arquivo_saida.name}")

    arquivos = [{
        "name": arquivo_saida.name,
        "url": f"/downloads/{arquivo_saida.name}",
        "periodo": "OP001 - Coletas NFD",
    }]

    job.result_files = arquivos
    return arquivos


def executar_job_remoto_op001(job, remote_job_id: str, periodo: str) -> list[dict]:
    """Espelha progresso seguro da fila e materializa somente o artefato final na VPS."""
    from modules.local_agent.config import load_server_settings
    from modules.local_agent.repository import LocalAgentRepository, utc_now

    settings = load_server_settings()
    repository = LocalAgentRepository(
        settings.database_path,
        max_payload_bytes=settings.max_payload_bytes,
        max_result_bytes=settings.max_result_bytes,
        max_log_bytes=settings.max_log_bytes,
    )
    seen_logs = 0
    deadline = time.monotonic() + int(os.getenv("NEXUS_REMOTE_JOB_TIMEOUT_SECONDS", "7200"))
    while time.monotonic() < deadline:
        remote = repository.get_job(remote_job_id)
        if remote is None:
            raise RuntimeError("Execução remota não encontrada.")
        logs = remote.get("logs") or []
        for entry in logs[seen_logs:]:
            message = str(entry.get("message") or "")[:4000]

            message = re.sub(
                r"^\[\d{2}:\d{2}:\d{2}\]\s*",
                "",
                message,
                count=1,
            )

            add_log(job, message, event_at=entry.get("event_at"),
                    received_at=entry.get("created_at"))
        seen_logs = len(logs)
        set_progress(job, int(remote.get("progress_current") or 0), int(remote.get("progress_total") or 0))
        job.started_at = remote.get("started_at") or remote.get("created_at")
        job.finished_at = remote.get("finished_at")
        status = remote.get("status")
        if status == "SUCCEEDED":
            result = remote.get("result") or {}
            try:
                artifact = base64.b64decode(str(result["workbook_base64"]), validate=True)
            except Exception:
                raise RuntimeError("O agente retornou um artefato OP001 inválido.") from None
            maximum = int(os.getenv("NEXUS_OP001_MAX_UPLOAD_BYTES", "8388608")) * 2
            if not artifact or len(artifact) > maximum:
                raise RuntimeError("O artefato OP001 excede o limite permitido.")
            original_name = Path(str(result.get("filename") or "op001_processado.xlsx")).name
            if job.owner is not None:
                warning = result.get("operational_warning")
                if (job.module == "OP001 Transporte" and result.get("success") is False
                        and isinstance(warning, str) and warning):
                    job.error = warning[:4000]
                return _op001_transporte_result(job, original_name, artifact)
            filename = f"{job.id}_{original_name}"
            output = Path("downloads") / filename
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(artifact)
            files = [
                {
                    "name": original_name,
                    "url": f"/downloads/{filename}",
                    "periodo": periodo,
                }
            ]
            job.result_files = files
            return files
        if status in {"FAILED", "CANCELLED"}:
            if job.owner is not None and (remote.get("error_message") or "").startswith("SSWBrowserAuthenticationError:"):
                raise RuntimeError(
                    "Sessão SSW expirada ou indisponível. Entre novamente e confira o resultado no SSW antes de repetir."
                )
            raise RuntimeError(
                "A operação remota falhou ou ficou com resultado incerto; ela não será repetida automaticamente."
            )
        if (job.owner is not None and status == "LEASED"
                and datetime.fromisoformat(remote["lease_expires_at"]) < utc_now()):
            raise RuntimeError("O agente perdeu a conexão. Confira o resultado no SSW antes de repetir.")
        time.sleep(1)
    raise MonitoringDetached("Acompanhamento encerrado após duas horas. Reconecte ao mesmo job; a operação remota não foi cancelada.")

def executar_op001_transporte_job(
    job,
    client: SSWClient,
    filename: str,
    content: bytes,
) -> list[dict]:
    add_log(job, "Sessão SSW carregada.")

    add_log(job, "Abrindo OP001...")
    op001 = OP001Coleta(client)
    op001.open(unidade="CWB")

    add_log(job, "Iniciando processamento da planilha Transporte/Ordem Inversa.")

    with TemporaryDirectory(prefix="nexus-op001-transporte-") as temporary:
        root = Path(temporary)
        input_file = root / ("entrada" + Path(filename).suffix)
        input_file.write_bytes(content)
        output_name = f"transporte_processado_{filename}"
        resumo = {}
        arquivo_saida = processar_planilha_transporte(
            op001=op001,
            input_file=input_file,
            output_file=root / "resultado.xlsx",
            job=job,
            resumo=resumo,
        )
        job.error = aviso_resultado_transporte(resumo) or None
        add_log(job, f"Planilha final gerada: {output_name}")
        return _op001_transporte_result(job, output_name, arquivo_saida.read_bytes())


def _op001_transporte_result(job, filename: str, content: bytes) -> list[dict]:
    _expire_manual_results()
    directory = TemporaryDirectory(prefix="nexus-op001-resultado-")
    try:
        (Path(directory.name) / "0").write_bytes(content)
    except BaseException:
        directory.cleanup()
        raise
    job.results_expire_at = time.monotonic() + 7200
    job.result_files = [{
        "name": filename,
        "url": f"/jobs/{job.id}/arquivos/0",
        "periodo": "OP001 - Coletas Transporte",
    }]
    job.private_results = directory
    return job.result_files

@router.get("/op101-comprovantes", response_class=HTMLResponse)
def op101_comprovantes_form(request: Request):
    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse(
        "op101_comprovantes.html",
        {"request": request},
    )


@router.post("/op101-comprovantes")
async def op101_comprovantes_run(
    request: Request,
    arquivo_excel: UploadFile = File(...),
    data_ini: str = Form(...),
    data_fin: str = Form(...),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {**await manual_workbook(arquivo_excel), 'data_ini': data_ini, 'data_fin': data_fin}, "OP101")
    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    uploads_dir = Path("uploads")
    uploads_dir.mkdir(exist_ok=True)

    input_file = uploads_dir / arquivo_excel.filename

    with input_file.open("wb") as f:
        f.write(await arquivo_excel.read())

    output_file = Path("downloads") / f"comprovantes_processado_{arquivo_excel.filename}"

    job = criar_job('OP101')
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_op101_comprovantes_job,
        client,
        input_file,
        output_file,
        data_ini,
        data_fin,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )

def executar_incidentes_op930_job(
    job,
    client: SSWClient,
    data_inicial: str,
    data_final: str,
    timeout: int,
) -> list[dict]:

    add_log(job, "Sessão SSW carregada.")
    add_log(job, "Iniciando fluxo de Incidentes OP930.")

    arquivo_saida = executar_incidentes_op930(
        client=client,
        data_inicial=data_inicial,
        data_final=data_final,
        output_dir=Path("downloads"),
        timeout_seconds=timeout,
        job=job,
    )

    add_log(
        job,
        f"Arquivo final gerado: {arquivo_saida.name}",
    )

    caminho_relativo = arquivo_saida.relative_to(
        Path("downloads")
    )

    arquivos = [{
        "name": arquivo_saida.name,
        "url": f"/downloads/{caminho_relativo.as_posix()}",
        "periodo": f"{data_inicial} até {data_final}",
    }]

    job.result_file = None
    job.result_files = arquivos

    return arquivos

@router.get("/renomeador", response_class=HTMLResponse)
def renomeador_form(request: Request):
    return templates.TemplateResponse(
        "renomeador.html",
        {"request": request},
    )


@router.post("/renomeador")
async def renomeador_run(
    request: Request,
    arquivos: list[UploadFile] = File(...),
    base_planilha: UploadFile | None = File(None),
    email: str = Form("gce4@rodobrastransp.com.br"),
    observacao: str = Form(""),
):
    job = criar_job('Renomeador')
    add_log(job, "Job criado.")
    add_log(job, "Iniciando Carrier LG.")

    base_dir = Path("temp") / f"carrier_lg_{uuid.uuid4().hex}"
    input_dir = base_dir / "input"
    output_dir = base_dir / "output"

    input_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    for arquivo in arquivos:
        nome_seguro = Path(arquivo.filename).name
        destino = input_dir / nome_seguro

        arquivo.file.seek(0)

        with destino.open("wb") as f:
            shutil.copyfileobj(
                arquivo.file,
                f,
            )

        await arquivo.close()


    base_planilha_path = None

    if base_planilha and base_planilha.filename:
        nome_base_seguro = Path(base_planilha.filename).name
        base_planilha_path = base_dir / nome_base_seguro

        base_planilha.file.seek(0)

        with base_planilha_path.open("wb") as f:
            shutil.copyfileobj(
                base_planilha.file,
                f,
            )

        await base_planilha.close()


    zip_path = Path("downloads") / f"carrier_lg_{job.id}.zip"

    executar_job(
        job,
        executar_carrier_lg_job,
        input_dir,
        base_planilha_path,
        output_dir,
        zip_path,
        base_dir,
        email,
        observacao,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )


def executar_carrier_lg_job(
    job,
    input_dir: Path,
    base_planilha_path: Path | None,
    output_dir: Path,
    zip_path: Path,
    base_dir: Path,
    email: str,
    observacao: str,
) -> list[dict]:
    try:
        arquivo_zip = processar_carrier_lg(
            input_dir=input_dir,
            base_csv=base_planilha_path,
            output_dir=output_dir,
            zip_path=zip_path,
            email=email,
            observacao=observacao,
            job=job,
        )

        arquivos = [{
            "name": arquivo_zip.name,
            "url": f"/downloads/{arquivo_zip.name}",
            "periodo": "Carrier LG",
        }]

        job.result_files = arquivos
        return arquivos

    finally:
        if base_dir.exists():
            shutil.rmtree(base_dir, ignore_errors=True)

@router.get("/incidentes-op930", response_class=HTMLResponse)
def incidentes_op930_form(request: Request):
    redirect = validar_login(request)
    if redirect:
        return redirect

    return templates.TemplateResponse(
        "incidentes_op930.html",
        {"request": request},
    )


@router.post("/incidentes-op930")
def incidentes_op930_run(
    request: Request,
    data_inicial: str = Form(...),
    data_final: str = Form(...),
    timeout: int = Form(300),
):
    if _use_manual_agent():
        return start_manual_ssw(request, MANUAL_SSW_ROUTES[request.url.path],
                                {'data_inicial': data_inicial, 'data_final': data_final, 'timeout': timeout}, "OP930")
    redirect = validar_login(request)
    if redirect:
        return redirect

    try:
        client = exigir_client(request)
    except RuntimeError:
        return RedirectResponse("/login", status_code=303)

    job = criar_job('OP930')
    add_log(job, "Job criado.")

    executar_job(
        job,
        executar_incidentes_op930_job,
        client,
        data_inicial,
        data_final,
        timeout,
    )

    return RedirectResponse(
        url=f"/jobs/{job.id}",
        status_code=303,
    )
