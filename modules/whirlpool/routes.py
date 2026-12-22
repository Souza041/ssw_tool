import secrets
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from web.templates_assets import Jinja2Templates

from modules.whirlpool.service import (
    UploadWhirlpoolInvalido,
    WhirlpoolService,
    owner_hash,
)
from modules.whirlpool.config import WhirlpoolPortalSettings, usuarios_autorizados
from modules.whirlpool.excel import CAMPOS_COMERCIAIS
from modules.whirlpool.smtp import EnvioWhirlpoolDesabilitado, WhirlpoolSMTP
from modules.whirlpool.portal_jobs import (
    PORTAL_JOBS,
    consumir_logs,
    criar_portal_job,
    executar_portal_job,
)
from ssw.domains import account_name
from web.session_store import obter_client
from web.jobs import executar_job, set_progress


ROOT = Path(__file__).resolve().parents[2]
router = APIRouter(prefix="/whirlpool", tags=["whirlpool"])
templates = Jinja2Templates(directory=[
    str(ROOT / "modules" / "whirlpool" / "templates"),
    str(ROOT / "web" / "templates"),
])


def _service() -> WhirlpoolService:
    return WhirlpoolService()


def _session_owner(request: Request) -> str | None:
    session_id = str(request.session.get("ssw_session_id") or "")
    client = obter_client(request) if session_id else None
    if client is None:
        request.session.clear()
        return None
    if _usuario(client) not in usuarios_autorizados():
        raise HTTPException(status_code=403, detail="Usuário não autorizado para Whirlpool.")
    return owner_hash(session_id)


def _usuario(client) -> str:
    return account_name(client).casefold()


def _csrf(request: Request, token: str) -> None:
    expected = str(request.session.get("whirlpool_csrf") or "")
    if not expected or not secrets.compare_digest(expected.encode("utf-8"), token.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Token CSRF inválido.")


@router.get("/emails", response_class=HTMLResponse)
def emails_page(request: Request, execucao: str | None = None):
    owner = _session_owner(request)
    if owner is None:
        return RedirectResponse("/login", status_code=303)
    csrf = request.session.setdefault("whirlpool_csrf", secrets.token_urlsafe(32))
    service = _service()
    selected = service.obter_do_usuario(execucao, owner) if execucao else None
    portal_available = portal_production = False
    try:
        portal_settings = WhirlpoolPortalSettings.from_env()
        portal_available = portal_settings.enabled and portal_settings.dry_run
        portal_production = portal_settings.enabled and not portal_settings.dry_run
    except ValueError:
        pass
    return templates.TemplateResponse(
        request,
        "whirlpool_emails.html",
        {
            "csrf_token": csrf,
            "execucao": selected,
            "historico": service.listar_do_usuario(owner),
            "portal_available": portal_available,
            "portal_production": portal_production,
            "smtp_enabled": portal_production and service.settings.smtp_enabled,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/emails/simular")
async def simular_emails(
    request: Request,
    arquivo: UploadFile = File(...),
    csrf_token: str = Form(...),
):
    owner = _session_owner(request)
    if owner is None:
        return RedirectResponse("/login", status_code=303)
    _csrf(request, csrf_token)

    service = _service()
    content = await arquivo.read(service.settings.max_upload_bytes + 1)
    try:
        record = service.simular(content, arquivo.filename or "whirlpool.xlsx", owner)
        run_id = record["id"]
    except UploadWhirlpoolInvalido as exc:
        if exc.run_id:
            run_id = exc.run_id
        else:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(
        f"/whirlpool/emails?execucao={run_id}", status_code=303,
    )


@router.get("/emails/execucoes/{run_id}")
def status_execucao(request: Request, run_id: str):
    owner = _session_owner(request)
    if owner is None:
        raise HTTPException(status_code=401, detail="Sessão expirada.")
    record = _service().obter_do_usuario(run_id, owner)
    if record is None:
        raise HTTPException(status_code=404, detail="Execução não encontrada.")
    return {
        "id": record["id"],
        "status": (record.get("envio") or {}).get("status", record["status"]),
        "progresso": record.get("progresso", 0),
        "total": record.get("total", 0),
        "envio_real": record.get("envio_real", False),
    }


@router.get("/emails/resultados/{run_id}")
def download_resultado(request: Request, run_id: str):
    owner = _session_owner(request)
    if owner is None:
        raise HTTPException(status_code=401, detail="Sessão expirada.")
    result = _service().resultado_do_usuario(run_id, owner)
    if result is None:
        raise HTTPException(status_code=404, detail="Resultado não encontrado.")
    return FileResponse(
        result,
        filename=f"whirlpool_resultado_{run_id[:8]}.xlsx",
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/emails/{run_id}/portal-dry-run")
def iniciar_portal_dry_run(
    request: Request,
    run_id: str,
    csrf_token: str = Form(...),
    confirmacao: str = Form(...),
):
    owner = _session_owner(request)
    client = obter_client(request)
    if owner is None or client is None:
        return RedirectResponse("/login", status_code=303)
    _csrf(request, csrf_token)
    if confirmacao.strip() != "HOMOLOGAR PORTAL SEM ENVIO":
        raise HTTPException(status_code=400, detail="Confirmação inválida.")
    if _service().obter_do_usuario(run_id, owner) is None:
        raise HTTPException(status_code=404, detail="Execução não encontrada.")

    try:
        portal_settings = WhirlpoolPortalSettings.from_env()
        portal_settings.validar_homologacao(str(getattr(client, "usuario", "")))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    run = criar_portal_job(owner, run_id)
    executar_portal_job(run, str(client.usuario))
    return RedirectResponse(
        f"/whirlpool/emails/portal-jobs/{run.job.id}", status_code=303,
    )


@router.post("/emails/{run_id}/previa")
def iniciar_previa(request: Request, run_id: str, csrf_token: str = Form(...)):
    owner = _session_owner(request)
    if owner is None:
        return RedirectResponse("/login", status_code=303)
    _csrf(request, csrf_token)
    service = _service()
    record = service.obter_do_usuario(run_id, owner)
    if record is None:
        raise HTTPException(404, "Execução não encontrada.")
    if record["status"] != "SIMULADO" or record.get("envio"):
        raise HTTPException(409, "Execução indisponível para uma nova prévia.")
    if any("campos_comerciais" not in item for item in record["resumo"]["operacoes"]):
        raise HTTPException(409, "Reenvie a planilha para preparar a prévia nesta versão.")
    usuario = _usuario(obter_client(request))
    try:
        WhirlpoolPortalSettings.from_env().validar_consulta(usuario, dry_run=False)
        WhirlpoolSMTP(service.settings).modelo(dict.fromkeys(CAMPOS_COMERCIAIS, ""))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    except PermissionError:
        raise HTTPException(403, "Usuário não autorizado para Whirlpool.") from None
    run = criar_portal_job(owner, run_id, "PREVIA")
    executar_portal_job(run, usuario, preparar=service.preparar_previa)
    return RedirectResponse(f"/whirlpool/emails/portal-jobs/{run.job.id}", status_code=303)


@router.post("/emails/{run_id}/enviar")
def enviar(request: Request, run_id: str, csrf_token: str = Form(...),
           preview_id: str = Form(...), confirmacao: str = Form(...)):
    owner = _session_owner(request)
    if owner is None:
        return RedirectResponse("/login", status_code=303)
    _csrf(request, csrf_token)
    if confirmacao.strip() != "CONFIRMAR ENVIO":
        raise HTTPException(400, "Confirmação inválida.")
    service = _service()
    if service.obter_do_usuario(run_id, owner) is None:
        raise HTTPException(404, "Execução não encontrada.")
    smtp = WhirlpoolSMTP(service.settings)
    try:
        WhirlpoolPortalSettings.from_env().validar_consulta(_usuario(obter_client(request)), dry_run=False)
        smtp.validar()
        record = service.repository.confirmar_previa(run_id, owner, preview_id)
    except (EnvioWhirlpoolDesabilitado, ValueError) as exc:
        raise HTTPException(409, str(exc)) from None
    except PermissionError:
        raise HTTPException(403, "Usuário não autorizado para Whirlpool.") from None
    run = criar_portal_job(owner, run_id, "ENVIO")

    def worker(job):
        try:
            service.enviar_previa(record, smtp, lambda done, total: set_progress(job, done, total))
        except Exception:
            current = service.repository.obter_execucao(run_id)["envio"]
            service.repository.atualizar_execucao(run_id, envio={**current, "status": "INTERROMPIDO"})
            raise RuntimeError("Envio interrompido. Confira os resultados antes de repetir.") from None

    executar_job(run.job, worker)
    return RedirectResponse(f"/whirlpool/emails/portal-jobs/{run.job.id}", status_code=303)


@router.get("/emails/{run_id}/previa/{preview_id}/anexos/{message_index}/{index}")
def download_anexo_previa(request: Request, run_id: str, preview_id: str, message_index: int, index: int):
    owner = _session_owner(request)
    if owner is None:
        raise HTTPException(401, "Sessão expirada.")
    service = _service()
    record = service.obter_do_usuario(run_id, owner)
    preview = (record or {}).get("previa", {})
    if preview.get("id") != preview_id or message_index < 0 or index < 0:
        raise HTTPException(404, "Documento não encontrado.")
    try:
        document = preview["mensagens"][message_index]["anexos"][index]
        path = service.anexo_da_previa(run_id, preview_id, document)
    except (IndexError, ValueError):
        raise HTTPException(404, "Documento não encontrado.") from None
    return FileResponse(path, filename=document["nome"], media_type="application/pdf",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/emails/{run_id}/relatorio-envio")
def download_envio(request: Request, run_id: str):
    owner = _session_owner(request)
    if owner is None:
        raise HTTPException(401, "Sessão expirada.")
    result = _service().resultado_do_usuario(run_id, owner, envio=True)
    if result is None:
        raise HTTPException(404, "Relatório não encontrado.")
    return FileResponse(result, filename="whirlpool_envio.xlsx", headers={"Cache-Control": "no-store"})


def _portal_job_do_usuario(request: Request, job_id: str):
    owner = _session_owner(request)
    if owner is None:
        raise HTTPException(status_code=401, detail="Sessão expirada.")
    run = PORTAL_JOBS.get(job_id)
    if run is None or run.owner_hash != owner:
        raise HTTPException(status_code=404, detail="Job não encontrado.")
    return run


@router.get("/emails/portal-jobs/{job_id}", response_class=HTMLResponse)
def portal_job_page(request: Request, job_id: str):
    run = _portal_job_do_usuario(request, job_id)
    return templates.TemplateResponse(
        request, "whirlpool_portal_job.html", {"job_id": job_id, "run_id": run.run_id, "modo": run.modo},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/emails/portal-jobs/{job_id}/estado")
def portal_job_status(request: Request, job_id: str):
    run = _portal_job_do_usuario(request, job_id)
    job = run.job
    record = _service().obter_do_usuario(run.run_id, run.owner_hash) if run.modo == "ENVIO" else None
    return {
        "status": job.status,
        "progress": job.progress,
        "total": job.total,
        "logs": consumir_logs(run),
        "error": job.error,
        "modo": run.modo,
        "smtp_executado": bool(record and record.get("envio_real")),
        "files": [
            {
                "name": item["name"],
                "transporte": item["transporte"],
                "url": (
                    f"/whirlpool/emails/portal-jobs/{job_id}/arquivos/{index}"
                ),
            }
            for index, item in enumerate(job.result_files)
        ],
    }


@router.get("/emails/portal-jobs/{job_id}/arquivos/{index}")
def download_documento_portal(request: Request, job_id: str, index: int):
    run = _portal_job_do_usuario(request, job_id)
    if index < 0 or index >= len(run.job.result_files):
        raise HTTPException(status_code=404, detail="Documento não encontrado.")
    item = run.job.result_files[index]
    path = Path(item["path"]).resolve()
    allowed = (
        _service().settings.data_dir / "files" / run.run_id / "portal" / job_id
    ).resolve()
    if allowed not in path.parents or not path.is_file() or path.suffix.lower() != ".pdf":
        raise HTTPException(status_code=404, detail="Documento não encontrado.")
    return FileResponse(
        path,
        filename=Path(item["name"]).name,
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
