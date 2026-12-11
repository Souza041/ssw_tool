import secrets

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse
from web.templates_assets import Jinja2Templates

from modules.metricas.auth import usuario_logado_id
from modules.metricas.service import MetricasService
from modules.local_agent.config import MANUAL_SSW_ROUTES
from web.jobs import await_manual_ssw, criar_job, enqueue_manual_ssw, executar_job

router = APIRouter()

templates = Jinja2Templates(directory="modules/metricas/templates")


@router.get("/metricas", response_class=HTMLResponse)
def metricas_page(request: Request):
    csrf = request.session.setdefault("metricas_csrf", secrets.token_urlsafe(32))
    return templates.TemplateResponse(
        request=request,
        name="dashboard_metricas_v34_base.html",
        context={"csrf_token": csrf}
    )


@router.get("/api/metricas/dashboard")
def metricas_dashboard():
    service = MetricasService()
    data = service.obter_dashboard()
    return JSONResponse(content=jsonable_encoder(data))


@router.post("/api/metricas/refresh")
def metricas_refresh(request: Request, csrf_token: str = Header("", alias="X-CSRF-Token")):
    expected = request.session.get("metricas_csrf")
    if not expected or not secrets.compare_digest(csrf_token, expected):
        raise HTTPException(403, "Reabra o painel antes de atualizar.")
    task = MANUAL_SSW_ROUTES["/api/metricas/refresh"]
    remote_id, agent_id, owner = enqueue_manual_ssw(request, task, {})
    job = criar_job("Métricas OP455")
    job.owner = owner
    job.triggered_user_id = usuario_logado_id(request)
    executar_job(job, await_manual_ssw, task, remote_id, agent_id)
    return JSONResponse(status_code=202, content={"success": True, "delegated": True, "job_id": job.id})
