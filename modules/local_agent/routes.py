from __future__ import annotations

import hmac
import hashlib
import json
import secrets
import sqlite3
from datetime import datetime
from typing import Any

from fastapi import Form, APIRouter, Header, HTTPException, Path as ApiPath, Query, Request, UploadFile, File
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response, FileResponse
from modules.local_agent.releases import ReleaseStore

from modules.local_agent.bootstrap import (
    canonical_ping_body,
    sign_request,
    validate_freshness,
    validate_nonce,
    verify_signature,
)

from modules.local_agent.config import (
    AGENT_ID_RE,
    GCE_MAX_REPORT_BYTES,
    GCE_PIPELINE_TASK,
    GCE_QUERY_TASK,
    INDIVIDUAL_TASKS,
    OP380_AUTHORIZE,
    OP380_SCOPES,
    OP380_WRITE,
    MANUAL_ARTIFACT_KIND,
    MANUAL_SSW_TASKS,
    individual_task_grants,
    LocalAgentConfigurationError,
    ServerSettings,
    load_server_settings,
)
from modules.local_agent.delegation import individual_permission_ceiling, initial_individual_grants
from modules.local_agent.repository import (
    BootstrapRateLimitError,
    BootstrapReplayError,
    LocalAgentRepository,
)
from modules.local_agent.remote_auth import RemoteAuthConflict, broker
from ssw.domains import DEFAULT_DOMAIN
from web.admin_access import is_admin
from web.session_store import obter_client


router = APIRouter(tags=["Nexus Local Agent"])


@router.get("/api/local-agent/v1/release")
def public_agent_release():
    """Public metadata for login page and old agents; no filesystem path is exposed."""
    release = ReleaseStore().current()
    if release is None:
        return {"available": False}
    return {key: release[key] for key in ("version", "sha256", "size", "published_at",
                                           "changelog", "policy", "minimum_version", "platform")} | {
        "available": True, "download_url": "/api/local-agent/v1/release/download"}


@router.get("/api/local-agent/v1/release/download")
def download_agent_release():
    release = ReleaseStore().current()
    if release is None:
        raise HTTPException(404, "Release indisponível.")
    try:
        path = ReleaseStore().installer(release["version"])
    except LookupError:
        raise HTTPException(404, "Instalador indisponível.") from None
    return FileResponse(path, filename=f"NexusAgentSetup-{release['version']}.exe",
                        media_type="application/octet-stream")


class AgentSessionReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_binding: str = Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")
    state: str = Field(pattern=r"^(authenticated|busy|reauthentication_required)$")
    operation: str = Field(default="", max_length=120)
    observed_unit: str = Field(default="", pattern=r"^$|^[A-Z0-9]{3,16}$")


class ClaimRequest(BaseModel):
    capabilities: list[str] = Field(min_length=1, max_length=100)
    sessions: list[AgentSessionReport] = Field(default_factory=list, max_length=20)
    agent_version: str | None = Field(default=None, pattern=r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$")
    permission_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class LeaseRequest(BaseModel):
    job_id: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
    lease_token: str = Field(min_length=32, max_length=512)


class HeartbeatRequest(LeaseRequest):
    progress_current: int = Field(default=0, ge=0)
    progress_total: int = Field(default=0, ge=0)


class OP930ReconcileRequest(LeaseRequest):
    session_binding: str = Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")


class LogEntry(BaseModel):
    level: str = Field(default="INFO", max_length=10)
    message: str = Field(min_length=1)
    event_at: datetime | None = None
    event_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class LogsRequest(LeaseRequest):
    entries: list[LogEntry] = Field(min_length=1, max_length=100)


class CompleteRequest(LeaseRequest):
    succeeded: bool
    result: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = Field(default=None, max_length=2048)


class RemoteAuthCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=32, max_length=128)
    lease_token: str = Field(min_length=32, max_length=128)
    accepted: bool
    identity_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    proof: str = Field(pattern=r"^[0-9a-f]{64}$")


class EnqueueRequest(BaseModel):
    task: str = Field(pattern=r"^[a-z][a-z0-9_.-]{2,99}$")
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=100, ge=0, le=1000)
    max_attempts: int = Field(default=3, ge=1, le=10)


class BootstrapPingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(default="homologacao", min_length=1, max_length=200)


class PairingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dominio: str = Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")
    usuario: str = Field(pattern=r"^[A-Za-z0-9._-]{1,80}$")


class PairingRedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[0-9A-Fa-f]{12}-[0-9A-Fa-f]{12}$")
    machine_name: str = Field(min_length=1, max_length=64)


class DeviceRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=32, max_length=512)
    machine_name: str = Field(min_length=1, max_length=64)


def _settings() -> ServerSettings:
    try:
        settings = load_server_settings()
    except LocalAgentConfigurationError:
        raise HTTPException(status_code=503, detail="Local Agent com configuração inválida.") from None
    if not settings.enabled:
        raise HTTPException(status_code=503, detail="Nexus Local Agent desativado.")
    return settings


def _repository(settings: ServerSettings) -> LocalAgentRepository:
    return LocalAgentRepository(
        settings.database_path,
        max_payload_bytes=settings.max_payload_bytes,
        max_result_bytes=settings.max_result_bytes,
        max_log_bytes=settings.max_log_bytes,
    )


def _agent(
    settings: ServerSettings,
    repository: LocalAgentRepository,
    agent_id: str,
    authorization: str,
) -> tuple[str, frozenset[str]]:
    if not AGENT_ID_RE.fullmatch(agent_id):
        raise HTTPException(status_code=401, detail="Credenciais do agente inválidas.")
    prefix = "Bearer "
    token = authorization[len(prefix):] if authorization.startswith(prefix) else ""
    expected = settings.tokens.get(agent_id, "")
    if token and expected and hmac.compare_digest(token, expected):
        tasks = settings.agent_tasks.get(agent_id, frozenset())
        central_only = agent_id == settings.remote_auth_agent_id
        tasks = tasks - {GCE_QUERY_TASK if central_only else GCE_PIPELINE_TASK}
        return agent_id, tasks - MANUAL_SSW_TASKS
    dynamic_tasks = repository.authenticate_dynamic_agent(agent_id=agent_id, token=token)
    if not token or dynamic_tasks is None:
        if repository.agent_revoked_or_disabled(agent_id=agent_id, token=token):
            raise HTTPException(status_code=403, detail="Acesso do agente revogado.")
        raise HTTPException(status_code=401, detail="Credenciais do agente inválidas ou revogadas.")
    repository.sync_operational_profile(agent_id, individual_permission_ceiling(settings))
    dynamic_tasks = repository.authenticate_dynamic_agent(agent_id=agent_id, token=token)
    if dynamic_tasks is None:
        raise HTTPException(status_code=403, detail="Acesso do agente revogado.")
    return agent_id, individual_task_grants(dynamic_tasks) & individual_permission_ceiling(settings)


def _authenticated_repository(settings, agent_id, authorization):
    repository = _repository(settings)
    authenticated_id, tasks = _agent(settings, repository, agent_id, authorization)
    return repository, authenticated_id, tasks


def _agent_context(
    agent_id: str,
    authorization: str,
) -> tuple[ServerSettings, LocalAgentRepository, str, frozenset[str]]:
    settings = _settings()
    repository, authenticated_id, tasks = _lease_error(
        lambda: _authenticated_repository(settings, agent_id, authorization)
    )
    return settings, repository, authenticated_id, tasks


def _lease_agent_context(agent_id: str, authorization: str,
                         job_id: str, lease_token: str):
    try:
        return _agent_context(agent_id, authorization)
    except HTTPException as exc:
        if exc.status_code not in (401, 403) or not AGENT_ID_RE.fullmatch(agent_id):
            raise
        settings = _settings()
        repo = _repository(settings)
        token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
        if not repo.authenticate_existing_lease(agent_id=agent_id, token=token,
                                                job_id=job_id, lease_token=lease_token):
            raise
        return settings, repo, agent_id, frozenset()


def _bootstrap_context(request: Request):
    settings = _settings()
    if not settings.bootstrap_enabled:
        raise HTTPException(status_code=503, detail="Bootstrap operacional desativado.")
    remote = str(request.client.host if request.client else "unknown")[:128]
    return settings, _repository(settings), remote


def _safe_bootstrap_identity(value: str, fallback: str) -> str:
    if 1 <= len(value) <= 128 and value.isascii():
        return value
    return f"{fallback}-{hashlib.sha256(value.encode('utf-8', 'ignore')).hexdigest()[:24]}"


def _audit_bootstrap_rejection(
    repository: LocalAgentRepository,
    settings: ServerSettings,
    *,
    key_id: str,
    nonce: str,
    remote: str,
    outcome: str,
) -> None:
    recorded = repository.audit_bootstrap_rejection(
        key_id=_safe_bootstrap_identity(key_id, "invalid-key"),
        nonce=_safe_bootstrap_identity(nonce, "invalid-nonce"),
        remote_address=remote,
        outcome=outcome,
        per_minute=settings.bootstrap_per_minute,
        per_hour=settings.bootstrap_per_hour,
    )
    if recorded == "RATE_LIMITED":
        raise HTTPException(status_code=429, detail="Limite do bootstrap excedido.")
    if recorded == "REPLAY":
        raise HTTPException(status_code=409, detail="Requisição de bootstrap repetida.")


def _verify_bootstrap(
    repository: LocalAgentRepository,
    settings: ServerSettings,
    *,
    key_id: str,
    timestamp: str,
    nonce: str,
    signature: str,
    method: str,
    path: str,
    body: bytes,
    remote: str,
) -> None:
    try:
        validate_freshness(
            timestamp, max_skew_seconds=settings.bootstrap_max_skew_seconds
        )
        validate_nonce(nonce)
    except ValueError:
        _audit_bootstrap_rejection(
            repository, settings, key_id=key_id, nonce=nonce,
            remote=remote, outcome="INVALID_REQUEST",
        )
        raise HTTPException(status_code=401, detail="Autenticação do bootstrap inválida.") from None
    expected = sign_request(
        settings.bootstrap_secret,
        method=method,
        path=path,
        timestamp=timestamp,
        nonce=nonce,
        body=body,
    )
    if key_id != settings.bootstrap_key_id or not verify_signature(expected, signature):
        _audit_bootstrap_rejection(
            repository, settings, key_id=key_id, nonce=nonce,
            remote=remote, outcome="INVALID_SIGNATURE",
        )
        raise HTTPException(status_code=401, detail="Autenticação do bootstrap inválida.")


def _admin(request: Request) -> tuple[ServerSettings, LocalAgentRepository]:
    if obter_client(request) is None:
        raise HTTPException(status_code=401, detail="Autenticação necessária.")
    if not is_admin(request):
        raise HTTPException(status_code=403, detail="Acesso restrito a administradores.")
    settings = _settings()
    return settings, _repository(settings)


def _csrf(request: Request, supplied: str) -> None:
    expected = str(request.session.get("local_agent_csrf") or "")
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="Token CSRF inválido.")


def _lease_error(call):
    try:
        return call()
    except LookupError:
        raise HTTPException(status_code=409, detail="Lease inexistente, expirado ou substituído.") from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise HTTPException(503, "Fila Local Agent temporariamente ocupada.") from None
        raise


@router.post("/api/local-agent/v1/claim")
def claim(
    body: ClaimRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    settings, repository, agent_id, authorized_tasks = _agent_context(x_nexus_agent_id, authorization)
    release = ReleaseStore().current()
    if (release and release["policy"] == "required" and body.agent_version
            and tuple(map(int, body.agent_version.split(".")))
            < tuple(map(int, release["minimum_version"].split(".")))):
        raise HTTPException(status_code=426, detail="Atualização do agente necessária antes de novos jobs.")
    paired = agent_id not in settings.tokens
    capabilities = (
        set(body.capabilities)
        & set(settings.allowed_tasks)
        & set(authorized_tasks)
    )
    if not capabilities and (not paired or body.agent_version is None):
        raise HTTPException(status_code=422, detail="Executor sem capacidades autorizadas.")
    gce_lease = None
    if GCE_PIPELINE_TASK in capabilities:
        from modules.documentos.services.daily_pipeline import acquire_execution_lock

        try:
            gce_lease = acquire_execution_lock()
        except RuntimeError:
            pass
    try:
        response = _lease_error(lambda: repository.poll(
            agent_id=agent_id,
            capabilities=set(body.capabilities) if paired else capabilities,
            lease_seconds=settings.lease_seconds,
            claim_gce_pipeline=gce_lease is not None,
            sessions=[item.model_dump() for item in body.sessions],
            paired_ceiling=individual_permission_ceiling(settings) if paired else None,
            agent_version=body.agent_version if paired else None,
            revision_ack=body.permission_revision,
            idle_refresh_seconds=min(15, settings.agent_offline_seconds // 2),
        ))
    finally:
        if gce_lease is not None:
            gce_lease.release()
    return {**response, "lease_seconds": settings.lease_seconds}


@router.put("/api/local-agent/v1/gce-reports/{job_id}/{kind}", status_code=204)
async def upload_gce_report(
    request: Request,
    job_id: str = ApiPath(pattern=r"^[0-9a-f-]{36}$"),
    kind: str = ApiPath(pattern=r"^(op455|op930|resultado)$"),
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
    lease: str = Header(alias="X-Nexus-Lease", min_length=32, max_length=128),
    digest: str = Header(alias="X-Nexus-SHA256", pattern=r"^[a-f0-9]{64}$"),
):
    _, repository, agent_id, _ = await run_in_threadpool(
        _lease_agent_context, x_nexus_agent_id, authorization, job_id, lease
    )
    if kind == MANUAL_ARTIFACT_KIND:
        await run_in_threadpool(lambda: _lease_error(lambda: repository.check_manual_artifact_lease(
            job_id=job_id, agent_id=agent_id, lease_token=lease,
        )))
    # O lease já emitido autoriza o upload mesmo após remoção do grant.
    # O repositório ainda exige tarefa GCE, destino, token de lease e estado válidos.
    size = request.headers.get("content-length", "")
    if size.isdecimal() and int(size) > GCE_MAX_REPORT_BYTES:
        raise HTTPException(413, "Relatório GCE acima do limite permitido.")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > GCE_MAX_REPORT_BYTES:
            raise HTTPException(413, "Relatório GCE acima do limite permitido.")
        content.extend(chunk)
    await run_in_threadpool(lambda: _lease_error(lambda: repository.store_gce_report(
        job_id=job_id, agent_id=agent_id, lease_token=lease, kind=kind,
        digest=digest, content=bytes(content),
    )))
    return Response(status_code=204)


@router.get("/api/local-agent/v1/op930-resume/{job_id}/{source_id}/{kind}")
def op930_resume_file(
    job_id: str = ApiPath(pattern=r"^[0-9a-f-]{36}$"),
    source_id: str = ApiPath(pattern=r"^[0-9a-f-]{36}$"),
    kind: str = ApiPath(pattern=r"^(audit|volume)$"),
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
    lease: str = Header(alias="X-Nexus-Lease", min_length=32, max_length=128),
):
    from pathlib import Path
    from web.jobs import JOBS, _expire_manual_results, load_durable_op930

    _, repository, agent_id, _ = _lease_agent_context(x_nexus_agent_id, authorization, job_id, lease)
    _lease_error(lambda: repository.check_manual_artifact_lease(
        job_id=job_id, agent_id=agent_id, lease_token=lease))
    target = repository.get_job(job_id)
    _expire_manual_results()
    source = JOBS.get(source_id) or load_durable_op930(source_id)
    receiver = next((item for item in JOBS.values() if item.remote_id == job_id), None)
    if (source is None or receiver is None or source is receiver
            or source.module != "OP930" or receiver.module != "OP930"
            or source.outcome != "partial" or
            (source.private_results is None and source.result_dir is None)
            or (source.result_dir is None and (source.owner is None or source.owner != receiver.owner))
            or source.agent_id != agent_id or receiver.agent_id != agent_id
            or target is None or target["task"] != "ssw.manual.incidentes_op930"
            or target["payload"].get("resume_source_id") != source_id):
        raise HTTPException(404, "Recuperação OP930 indisponível.")
    original = repository.get_job(source.remote_id) if source.remote_id else None
    if (original is None or original["status"] != "SUCCEEDED" or not original["result"]
            or original["result"].get("op930_partial") is not True
            or original["result"].get("op930_recoverable") is not True):
        raise HTTPException(404, "Execução original indisponível.")
    fields = ("dominio", "usuario", "unidade")
    if (source.manual_identity is None or source.manual_params is None
            or any(source.manual_identity.get(key) != target["payload"].get(key) for key in fields)
            or any(source.manual_params.get(key) != target["payload"].get(key)
                   for key in ("data_inicial", "data_final"))):
        raise HTTPException(403, "Identidade ou período da recuperação divergente.")
    index = 0 if kind == "audit" else 1
    if (len(source.result_files) != 2 or
            source.result_files[index].get("name") !=
            ("incidentes_op930_parcial.xlsx" if index == 0 else "volume_ctrcs_op930.xlsx")):
        raise HTTPException(404, "Arquivos originais incompletos.")
    path = (source.result_dir or Path(source.private_results.name)) / str(index)
    if not path.is_file() or path.stat().st_size > GCE_MAX_REPORT_BYTES:
        raise HTTPException(404, "Arquivo original expirado.")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if not secrets.compare_digest(digest, source.result_file_digests[index]):
        raise HTTPException(409, "Integridade do arquivo original alterada.")
    return FileResponse(path, headers={"Cache-Control": "private, no-store", "X-Nexus-SHA256": digest})


@router.post("/api/local-agent/v1/heartbeat")
def heartbeat(
    body: HeartbeatRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    settings, repository, agent_id, _ = _lease_agent_context(x_nexus_agent_id, authorization,
                                                              body.job_id, body.lease_token)
    return _lease_error(lambda: repository.heartbeat(
        job_id=body.job_id,
        agent_id=agent_id,
        lease_token=body.lease_token,
        lease_seconds=settings.lease_seconds,
        progress_current=body.progress_current,
        progress_total=body.progress_total,
    ))


@router.post("/api/local-agent/v1/op930-reconcile")
def op930_reconcile(
    body: OP930ReconcileRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    # Exige autenticação e grant ATUAIS: o fallback de lease anterior aceita
    # agentes cujo grant foi removido e por isso não cabe nesta rota.
    settings, repository, agent_id, tasks = _agent_context(x_nexus_agent_id, authorization)
    if "ssw.manual.incidentes_op930" not in tasks:
        raise HTTPException(403, "OP930 não autorizada para este agente.")
    result = _lease_error(lambda: repository.reconcile_op930(
        job_id=body.job_id, agent_id=agent_id, lease_token=body.lease_token,
        session_binding=body.session_binding, lease_seconds=settings.lease_seconds,
    ))
    return {**result, "lease_seconds": settings.lease_seconds}


@router.post("/api/local-agent/v1/logs")
def logs(
    body: LogsRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    settings, repository, agent_id, _ = _lease_agent_context(x_nexus_agent_id, authorization,
                                                              body.job_id, body.lease_token)
    accepted = _lease_error(lambda: repository.append_logs(
        job_id=body.job_id,
        agent_id=agent_id,
        lease_token=body.lease_token,
        entries=[entry.model_dump() for entry in body.entries],
    ))
    return {"accepted": accepted}


@router.post("/api/local-agent/v1/complete")
def complete(
    body: CompleteRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    settings, repository, agent_id, _ = _lease_agent_context(x_nexus_agent_id, authorization,
                                                              body.job_id, body.lease_token)
    status = _lease_error(lambda: repository.complete(
        job_id=body.job_id,
        agent_id=agent_id,
        lease_token=body.lease_token,
        succeeded=body.succeeded,
        result=body.result,
        error_message=body.error_message,
    ))
    return {"status": status}


def _remote_auth_agent(
    x_nexus_agent_id: str,
    authorization: str,
) -> tuple[ServerSettings, str, str]:
    settings = _settings()
    if not settings.remote_auth_enabled:
        raise HTTPException(status_code=503, detail="Autenticação remota desativada.")
    repository = _repository(settings)
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if repository.provisional_agent(agent_id=x_nexus_agent_id, token=token):
        secret = repository.dynamic_agent_proof_secret(x_nexus_agent_id)
        return settings, x_nexus_agent_id, secret
    agent_id, _ = _agent(settings, repository, x_nexus_agent_id, authorization)
    static_authorized = set(settings.remote_auth_bindings.values())
    if settings.remote_auth_agent_id:
        static_authorized.add(settings.remote_auth_agent_id)
    if agent_id in settings.tokens and agent_id not in static_authorized:
        raise HTTPException(status_code=403, detail="Agente não autorizado para autenticação.")
    proof_secret = settings.tokens.get(agent_id) or repository.dynamic_agent_proof_secret(agent_id)
    if not proof_secret:
        raise HTTPException(status_code=401, detail="Credenciais do agente inválidas ou revogadas.")
    return settings, agent_id, proof_secret


def _remote_auth_claim_impl(
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    settings, agent_id, _ = _remote_auth_agent(x_nexus_agent_id, authorization)
    repository = _repository(settings)
    provisional = repository.provisional_agent_id(agent_id)
    if provisional:
        repository.touch_provisional_agent(agent_id)
    return {"request": broker.claim(agent_id=agent_id, require_target=provisional)}


@router.post("/api/local-agent/v1/remote-auth/claim")
async def remote_auth_claim(
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    return await run_in_threadpool(
        lambda: _lease_error(lambda: _remote_auth_claim_impl(x_nexus_agent_id, authorization))
    )


def _remote_auth_complete_impl(
    body: RemoteAuthCompleteRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    _, agent_id, secret = _remote_auth_agent(x_nexus_agent_id, authorization)
    try:
        broker.complete(
            request_id=body.request_id,
            lease_token=body.lease_token,
            agent_id=agent_id,
            accepted=body.accepted,
            identity=body.identity_fingerprint,
            proof=body.proof,
            secret=secret,
        )
    except RemoteAuthConflict:
        raise HTTPException(
            status_code=409,
            detail="Solicitação de autenticação inexistente, expirada ou consumida.",
        ) from None
    return {"accepted": True}


@router.post("/api/local-agent/v1/remote-auth/complete")
async def remote_auth_complete(
    body: RemoteAuthCompleteRequest,
    x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
    authorization: str = Header("", alias="Authorization"),
):
    return await run_in_threadpool(
        lambda: _lease_error(lambda: _remote_auth_complete_impl(body, x_nexus_agent_id, authorization))
    )


@router.post("/api/local-agent/v1/pair", status_code=201)
def redeem_pairing(body: PairingRedeemRequest):
    settings = _settings()
    if not settings.pairing_enabled:
        raise HTTPException(status_code=503, detail="Pareamento de agentes desativado.")
    # Com a chave corporativa ativa, só os códigos de recuperação emitidos na VPS são aceitos.
    recovery_only = _repository(settings).registration_key_configured()
    try:
        result = _repository(settings).redeem_pairing(
            recovery_only=recovery_only,
            code=body.code,
            machine_name=body.machine_name,
            grant_ceiling=initial_individual_grants(settings),
        )
    except LookupError as exc:
        if recovery_only:
            raise HTTPException(status_code=410, detail="Use a chave corporativa de cadastro.") from None
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return result


@router.post("/api/local-agent/v1/register-device", status_code=201)
def register_device(body: DeviceRegistrationRequest, request: Request):
    settings = _settings()
    if not settings.pairing_enabled:
        raise HTTPException(503, "Cadastro de dispositivos desativado.")
    try:
        result = _repository(settings).register_device(
            key=body.key, machine_name=body.machine_name,
            source=request.client.host if request.client else "unknown",
        )
    except BootstrapRateLimitError:
        raise HTTPException(429, "Limite temporário de cadastro atingido.") from None
    except PermissionError:
        raise HTTPException(401, "Chave de cadastro inválida.") from None
    return Response(content=json.dumps(result), media_type="application/json",
                    status_code=201, headers={"Cache-Control": "no-store"})


@router.post("/api/local-agent/v1/bootstrap/system-ping", status_code=202)
def bootstrap_system_ping(
    request: Request,
    body: BootstrapPingRequest,
    x_nexus_bootstrap_key_id: str = Header("", alias="X-Nexus-Bootstrap-Key-Id"),
    x_nexus_bootstrap_timestamp: str = Header("", alias="X-Nexus-Bootstrap-Timestamp"),
    x_nexus_bootstrap_nonce: str = Header("", alias="X-Nexus-Bootstrap-Nonce"),
    x_nexus_bootstrap_signature: str = Header("", alias="X-Nexus-Bootstrap-Signature"),
):
    settings, repository, remote = _bootstrap_context(request)
    path = "/api/local-agent/v1/bootstrap/system-ping"
    _verify_bootstrap(
        repository,
        settings,
        key_id=x_nexus_bootstrap_key_id,
        timestamp=x_nexus_bootstrap_timestamp,
        nonce=x_nexus_bootstrap_nonce,
        signature=x_nexus_bootstrap_signature,
        method="POST",
        path=path,
        body=canonical_ping_body(body.message),
        remote=remote,
    )
    try:
        job_id = repository.bootstrap_enqueue_ping(
            key_id=x_nexus_bootstrap_key_id,
            nonce=x_nexus_bootstrap_nonce,
            remote_address=remote,
            message=body.message,
            per_minute=settings.bootstrap_per_minute,
            per_hour=settings.bootstrap_per_hour,
        )
    except BootstrapReplayError:
        raise HTTPException(status_code=409, detail="Requisição de bootstrap repetida.") from None
    except BootstrapRateLimitError:
        raise HTTPException(status_code=429, detail="Limite do bootstrap excedido.") from None
    return {"accepted": True, "job_id": job_id, "task": "system.ping"}


@router.post("/api/local-agent/v1/bootstrap/system-ping/{job_id}/status")
def bootstrap_system_ping_status(
    request: Request,
    job_id: str = ApiPath(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    ),
    x_nexus_bootstrap_key_id: str = Header("", alias="X-Nexus-Bootstrap-Key-Id"),
    x_nexus_bootstrap_timestamp: str = Header("", alias="X-Nexus-Bootstrap-Timestamp"),
    x_nexus_bootstrap_nonce: str = Header("", alias="X-Nexus-Bootstrap-Nonce"),
    x_nexus_bootstrap_signature: str = Header("", alias="X-Nexus-Bootstrap-Signature"),
):
    settings, repository, remote = _bootstrap_context(request)
    path = f"/api/local-agent/v1/bootstrap/system-ping/{job_id}/status"
    _verify_bootstrap(
        repository,
        settings,
        key_id=x_nexus_bootstrap_key_id,
        timestamp=x_nexus_bootstrap_timestamp,
        nonce=x_nexus_bootstrap_nonce,
        signature=x_nexus_bootstrap_signature,
        method="POST",
        path=path,
        body=b"",
        remote=remote,
    )
    try:
        result = repository.bootstrap_authorize_status(
            key_id=x_nexus_bootstrap_key_id,
            nonce=x_nexus_bootstrap_nonce,
            remote_address=remote,
            job_id=job_id,
            per_minute=settings.bootstrap_per_minute,
            per_hour=settings.bootstrap_per_hour,
        )
    except BootstrapReplayError:
        raise HTTPException(status_code=409, detail="Requisição de bootstrap repetida.") from None
    except BootstrapRateLimitError:
        raise HTTPException(status_code=429, detail="Limite do bootstrap excedido.") from None
    if result is None:
        raise HTTPException(status_code=404, detail="Ping de bootstrap não encontrado.")
    return result


@router.get("/admin/local-agent")
def admin_overview(request: Request, limit: int = Query(50, ge=1, le=200)):
    settings, repository = _admin(request)
    csrf_token = request.session.setdefault("local_agent_csrf", secrets.token_urlsafe(32))
    return {
        "enabled": settings.enabled,
        "allowed_tasks": sorted(settings.allowed_tasks),
        "bootstrap_enabled": settings.bootstrap_enabled,
        "jobs": repository.list_jobs(limit=limit),
        "agents": repository.list_agents(),
        "bootstrap_audit": repository.list_bootstrap_audit(limit=100),
        "csrf_token": csrf_token,
    }


@router.post("/admin/local-agent/pairings", status_code=201)
def admin_create_pairing(
    request: Request,
    body: PairingCreateRequest,
    x_csrf_token: str = Header("", alias="X-CSRF-Token"),
):
    settings, repository = _admin(request)
    _csrf(request, x_csrf_token)
    if not settings.pairing_enabled:
        raise HTTPException(status_code=503, detail="Pareamento de agentes desativado.")
    client = obter_client(request)
    try:
        code = repository.create_pairing(
            identity_key=f"{body.dominio}/{body.usuario}",
            tasks=initial_individual_grants(settings),
            created_by=str(getattr(client, "usuario", "admin") or "admin"),
            ttl_seconds=settings.pairing_ttl_seconds,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"code": code, "expires_in_seconds": settings.pairing_ttl_seconds}


@router.post("/admin/local-agent/agents/{agent_id}/revoke")
def admin_revoke_agent(
    request: Request,
    agent_id: str = ApiPath(pattern=r"^[a-z][a-z0-9_-]{2,63}$"),
    x_csrf_token: str = Header("", alias="X-CSRF-Token"),
):
    _, repository = _admin(request)
    _csrf(request, x_csrf_token)
    if not repository.revoke_agent(agent_id):
        raise HTTPException(status_code=404, detail="Agente dinâmico ativo não encontrado.")
    return {"revoked": True, "agent_id": agent_id}


@router.post("/admin/local-agent/jobs", status_code=202)
def admin_enqueue(
    request: Request,
    body: EnqueueRequest,
    x_csrf_token: str = Header("", alias="X-CSRF-Token"),
):
    settings, repository = _admin(request)
    _csrf(request, x_csrf_token)
    if body.task not in settings.allowed_tasks:
        raise HTTPException(status_code=422, detail="Tarefa fora da allowlist do servidor.")
    if body.task in MANUAL_SSW_TASKS:
        raise HTTPException(422, "Use a interface da automação com uma sessão SSW vinculada.")
    if body.task in {GCE_PIPELINE_TASK, GCE_QUERY_TASK}:
        raise HTTPException(422, "Use a interface Documentos GCE ou o agendamento autorizado.")
    try:
        job_id = repository.enqueue(
            task=body.task,
            payload=body.payload,
            priority=body.priority,
            max_attempts=body.max_attempts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"accepted": True, "job_id": job_id, "status": "QUEUED"}


@router.get("/admin/local-agent/jobs/{job_id}")
def admin_job(
    request: Request,
    job_id: str = ApiPath(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    ),
):
    _, repository = _admin(request)
    job = repository.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Tarefa não encontrada.")
    if job["task"] in MANUAL_SSW_TASKS:
        job.pop("payload", None)
    return job


@router.post("/admin/local-agent/jobs/{job_id}/cancel")
def admin_cancel(
    request: Request,
    job_id: str = ApiPath(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    ),
    x_csrf_token: str = Header("", alias="X-CSRF-Token"),
):
    _, repository = _admin(request)
    _csrf(request, x_csrf_token)
    try:
        status = repository.request_cancel(job_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="Tarefa não encontrada.") from None
    return {"job_id": job_id, "status": status}


class EnrollmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dominio: str = Field(default=DEFAULT_DOMAIN, pattern=r"^[A-Za-z0-9_-]{1,32}$")
    usuario: str = Field(pattern=r"^[A-Za-z0-9._-]{1,80}$")
    machine_name: str = Field(min_length=1,max_length=64)
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{64}$")

class EnrollmentPoll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{64}$")


@router.post("/api/local-agent/v1/logout", status_code=204)
def nexus_agent_logout(x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
                       authorization: str = Header("", alias="Authorization")):
    settings, repo, agent_id, _ = _agent_context(x_nexus_agent_id, authorization)
    if agent_id in settings.tokens:
        raise HTTPException(403, "Logout não disponível para agente central.")
    try:
        repo.logout_dynamic_agent(agent_id)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return Response(status_code=204)


@router.get("/api/local-agent/v1/me")
def nexus_agent_me(x_nexus_agent_id: str = Header("", alias="X-Nexus-Agent-Id"),
                   authorization: str = Header("", alias="Authorization")):
    settings, repo, agent_id, _ = _agent_context(x_nexus_agent_id, authorization)
    state = repo.permission_state(agent_id, individual_permission_ceiling(settings))
    if state is None:
        raise HTTPException(404, "Identidade indisponível.")
    return {"identity": state["identity_key"], "permissions": sorted(state["permissions"]),
            "agent_id": agent_id, "active_jobs": repo.active_job_count(agent_id)}

@router.post("/api/local-agent/v1/enrollment", status_code=201)
def enrollment_request(body: EnrollmentRequest, request: Request):
    settings = _settings()
    if not settings.pairing_enabled:
        raise HTTPException(503, "Pareamento desativado.")
    if _repository(settings).registration_key_configured():
        raise HTTPException(410, "Use a chave corporativa de cadastro.")
    try:
        ref = _repository(settings).request_enrollment(dominio=body.dominio, usuario=body.usuario, machine_name=body.machine_name, token=body.token, source=request.client.host if request.client else "unknown")
    except (ValueError, RuntimeError):
        raise HTTPException(409, "Solicitação indisponível ou limite atingido.") from None
    return {"id":ref}

@router.post("/api/local-agent/v1/enrollment/{ref}/poll")
def enrollment_poll(ref: str, body: EnrollmentPoll):
    settings = _settings()
    if not settings.pairing_enabled:
        raise HTTPException(503, "Pareamento desativado.")
    try:
        return _repository(settings).collect_enrollment(
            ref, token=body.token,
            tasks=initial_individual_grants(settings),
        )
    except LookupError:
        raise HTTPException(404, "Solicitação indisponível.") from None
    except RuntimeError:
        raise HTTPException(409, "Solicitação indisponível.") from None

@router.get("/admin/agent-manager")
def agent_manager(request: Request):
    from web.templates_assets import Jinja2Templates
    from modules.local_agent.contracts import permission_revision
    from modules.local_agent.repository import utc_text, utc_now
    settings, repo = _admin(request)
    _, agents = repo.enrollment_overview()
    users = repo.identity_access_overview()
    ceiling = individual_permission_ceiling(settings)
    for agent in agents:
        agent['online'] = not agent['revoked_at'] and repo.agent_online(agent['agent_id'], offline_seconds=settings.agent_offline_seconds)
        grants = individual_task_grants(frozenset(json.loads(agent["tasks_json"])))
        agent["capabilities"] = json.loads(agent["capabilities_json"] or "[]")
        agent["permissions"] = sorted(grants & ceiling) if agent["identity_key"] and not agent["revoked_at"] else []
        agent["grantable"] = sorted(ceiling - grants)
        agent["removable"] = sorted(grants & (INDIVIDUAL_TASKS | OP380_SCOPES))
        if agent["revoked_at"]:
            agent["sync"] = "Revogado"
        elif agent["disabled_at"]:
            agent["sync"] = "Bloqueado"
        elif not agent["online"]:
            agent["sync"] = "Offline" if not agent["revoked_at"] else "Revogado"
        elif agent["agent_version"] is None:
            agent["sync"] = "Agente legado"
        elif agent["permission_ack"] == permission_revision(grants & ceiling):
            agent["sync"] = "Sincronizado"
        else:
            agent["sync"] = "Sincronização pendente"
    return Jinja2Templates(directory="web/templates").TemplateResponse(
        request, "agent_manager.html", {
            "is_admin": True, "users": users, "agents": agents,
            "financial_scopes": [{"task": scope, "available": scope in ceiling}
                                 for scope in (OP380_AUTHORIZE, OP380_WRITE)],
            "permission_audit": repo.permission_audit(), "access_audit": repo.access_audit(),
            "registration_audit": repo.registration_audit(),
            "now": utc_text(utc_now()),
            "csrf": request.session.setdefault("local_agent_csrf", secrets.token_urlsafe(32)),
        },
    )


@router.post("/admin/agent-access/registration-key")
def rotate_registration_key(request: Request, csrf: str = Form(...)):
    _, repo = _admin(request)
    _csrf(request, csrf)
    actor = obter_client(request)
    key = repo.rotate_registration_key(actor=f"{actor.dominio}/{actor.usuario}")
    return Response(content=json.dumps({"key": key}), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@router.post("/admin/agent-access/permissions")
def identity_access_permission(request: Request, identity: str = Form(...),
                               task: str = Form(...), action: str = Form(...), csrf: str = Form(...)):
    from fastapi.responses import RedirectResponse
    settings, repo = _admin(request)
    _csrf(request, csrf)
    if action not in {"grant", "remove"} or task not in (INDIVIDUAL_TASKS | OP380_SCOPES):
        raise HTTPException(422, "Alteração de permissão inválida.")
    actor = obter_client(request)
    try:
        repo.change_identity_permission(
            identity_key=identity, actor=f"{getattr(actor, 'dominio', '')}/{actor.usuario}",
            task=task, grant=action == "grant", ceiling=individual_permission_ceiling(settings))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return RedirectResponse("/admin/agent-manager", status_code=303)


@router.post("/admin/agent-access/revoke")
def identity_access_revoke(request: Request, agent_id: str = Form(...), csrf: str = Form(...)):
    from fastapi.responses import RedirectResponse
    settings, repo = _admin(request)
    _csrf(request, csrf)
    if agent_id in settings.tokens or not AGENT_ID_RE.fullmatch(agent_id):
        raise HTTPException(422, "Agente não revogável nesta tela.")
    if not repo.revoke_agent(agent_id, actor=str(obter_client(request).usuario)):
        raise HTTPException(404, "Agente inexistente.")
    return RedirectResponse("/admin/agent-manager", status_code=303)


@router.post("/admin/agent-access/account")
def identity_access_account(request: Request, identity: str = Form(...),
                            action: str = Form(...), csrf: str = Form(...)):
    from fastapi.responses import RedirectResponse
    _, repo = _admin(request)
    _csrf(request, csrf)
    if action not in {"disable", "enable"}:
        raise HTTPException(422, "Ação inválida.")
    try:
        changed = repo.set_nexus_account_disabled(
            identity_key=identity, disabled=action == "disable",
            actor=str(obter_client(request).usuario))
    except ValueError:
        raise HTTPException(422, "Identidade inválida.") from None
    if not changed:
        raise HTTPException(404, "Conta Nexus inexistente.")
    return RedirectResponse("/admin/agent-manager", status_code=303)


@router.get("/admin/agent-releases")
def agent_releases(request: Request):
    from web.templates_assets import Jinja2Templates
    settings, repo = _admin(request)
    _, agents = repo.enrollment_overview()
    current = ReleaseStore().current()
    active = [agent for agent in agents if not agent["revoked_at"]]
    counts: dict[str, int] = {}
    for agent in active:
        version = agent["agent_version"] or "Não informada"
        counts[version] = counts.get(version, 0) + 1
    return Jinja2Templates(directory="web/templates").TemplateResponse(request, "agent_releases.html", {
        "is_admin": True, "releases": ReleaseStore().list(), "current": current,
        "agents": active, "counts": counts,
        "csrf": request.session.setdefault("local_agent_csrf", secrets.token_urlsafe(32)),
    })


@router.post("/admin/agent-releases/publish")
async def publish_agent_release(request: Request, installer: UploadFile = File(...),
                                version: str = Form(...), policy: str = Form(...),
                                minimum_version: str = Form(...), changelog: str = Form(""),
                                csrf: str = Form(...)):
    from fastapi.responses import RedirectResponse
    _admin(request)
    _csrf(request, csrf)
    if installer.filename not in {"NexusAgentSetup.exe", f"NexusAgentSetup-{version}.exe"}:
        raise HTTPException(422, "Nome do instalador inválido.")
    try:
        actor = str(obter_client(request).usuario)
        ReleaseStore().publish(installer.file, version=version, policy=policy,
                               minimum_version=minimum_version, changelog=changelog, actor=actor)
    except FileExistsError:
        raise HTTPException(409, "Versão já publicada.") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return RedirectResponse("/admin/agent-releases", status_code=303)


@router.post("/admin/agent-releases/activate")
def activate_agent_release(request: Request, version: str = Form(...), csrf: str = Form(...)):
    from fastapi.responses import RedirectResponse
    _admin(request)
    _csrf(request, csrf)
    try:
        ReleaseStore().activate(version, actor=str(obter_client(request).usuario))
    except (LookupError, ValueError):
        raise HTTPException(404, "Release inexistente.") from None
    return RedirectResponse("/admin/agent-releases", status_code=303)


@router.post("/admin/agent-manager/permissions")
def agent_manager_permission(
    request: Request, agent_id: str = Form(..., pattern=AGENT_ID_RE.pattern),
    identity: str = Form(..., max_length=113), task: str = Form(..., max_length=100),
    action: str = Form(...), csrf: str = Form(...),
):
    from fastapi.responses import RedirectResponse

    settings, repo = _admin(request)
    _csrf(request, csrf)
    if action not in {"grant", "remove"} or task not in (INDIVIDUAL_TASKS | OP380_SCOPES) or agent_id in settings.tokens:
        raise HTTPException(422, "Alteração de permissão indisponível.")
    actor = obter_client(request)
    try:
        repo.change_permission(
            agent_id=agent_id, identity_key=identity,
            actor=f"{getattr(actor, 'dominio', '')}/{actor.usuario}",
            task=task, grant=action == "grant", ceiling=individual_permission_ceiling(settings),
        )
    except LookupError as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return RedirectResponse("/admin/agent-manager", status_code=303)

@router.post("/admin/agent-manager/decision")
def agent_manager_decision(request: Request, ref: str = Form(...), action: str = Form(...), csrf: str = Form(...)):
    from fastapi.responses import RedirectResponse
    settings, repo = _admin(request)
    _csrf(request, csrf)
    if action in {"approve", "reject"} and repo.registration_key_configured():
        raise HTTPException(410, "Fila de aprovações encerrada.")
    if not settings.pairing_enabled or action not in {"approve","reject","revoke"}:
        raise HTTPException(409, "Ação indisponível.")
    try:
        if action == "revoke":
            if not repo.revoke_agent(ref):
                raise LookupError()
        else:
            repo.decide_enrollment(ref, approve=action=="approve", actor=str(obter_client(request).usuario))
    except (LookupError, RuntimeError):
        raise HTTPException(409, "Registro indisponível.") from None
    return RedirectResponse("/admin/agent-manager", status_code=303)
