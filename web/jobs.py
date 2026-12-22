import queue
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable
import logging
import hashlib
import secrets
import shutil
import time
import re
from datetime import timezone
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile
from ssw.domains import DEFAULT_DOMAIN
from web import automation_metrics
logger = logging.getLogger(__name__)


@dataclass
class Job:
    id: str
    module: str = "SSW Tool"
    status: str = "running"
    logs: queue.Queue = field(default_factory=queue.Queue)
    log_events: list[dict[str, str]] = field(default_factory=list, repr=False)
    result_file: Path | None = None
    result_files: list[dict] = field(default_factory=list)
    progress: int = 0
    total: int = 0
    error: str | None = None
    outcome: str | None = None
    publication_status: str | None = None
    xml_coverage: dict[str, int] = field(default_factory=dict)
    owner: str | None = None
    private_results: TemporaryDirectory | None = field(default=None, repr=False)
    results_expire_at: float = 0
    triggered_user_id: int | None = None
    remote_id: str | None = None
    manual_task: str | None = None
    agent_id: str | None = None
    manual_params: dict | None = None
    manual_identity: dict | None = None
    result_file_digests: list[str] = field(default_factory=list)
    recoverable: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    result_dir: Path | None = None
    result_expires_at: float = 0
    connection_state: str = "Aguardando agente"


class MonitoringDetached(RuntimeError):
    """O acompanhamento terminou; a tarefa remota continua sob seu lease."""


JOBS: dict[str, Job] = {}


def criar_job(module: str = "SSW Tool") -> Job:
    job = Job(id=str(uuid.uuid4()), module=module)
    JOBS[job.id] = job
    try:
        automation_metrics.started(job.id, module)
    except Exception:
        logger.exception("Falha ao registrar inicio de job em metricas")
    return job


def add_log(job: Job, mensagem: str, *, event_at: str | None = None,
            received_at: str | None = None) -> None:
    now = datetime.now(timezone.utc)
    clean = re.sub(r"^\[\d{2}:\d{2}:\d{2}\]\s*", "", str(mensagem), count=1)
    try:
        received = datetime.fromisoformat(received_at).astimezone(timezone.utc) if received_at else now
    except (TypeError, ValueError):
        received = now
    try:
        occurred = datetime.fromisoformat(event_at).astimezone(timezone.utc) if event_at else received
    except (TypeError, ValueError):
        occurred = received
    # A fila remota pode entregar eventos antigos depois de eventos recentes.
    # Use sempre o relógio do servidor para a cronologia exibida; preserve a
    # hora original separadamente para diagnóstico, sem misturar os relógios.
    display = received
    if hasattr(job, "log_events"):
        job.log_events.append({"event_at": occurred.isoformat(), "received_at": received.isoformat(),
                               "message": clean})
    job.logs.put(f"[{display.astimezone().strftime('%H:%M:%S')}] {clean}")

def set_progress(job: Job, progress: int, total: int) -> None:
    job.progress = progress
    job.total = total


def executar_job(job: Job, func: Callable, *args, **kwargs) -> None:
    leases = []
    resources = set()
    try:
        for value in (*args, *kwargs.values()):
            acquire = getattr(value, "acquire_operation", None)
            session = getattr(value, "session", None)
            resource = id(session) if session is not None else id(value)
            if not callable(acquire) or resource in resources:
                continue
            lease = acquire(job.module)
            resources.add(resource)
            if lease is not None:
                leases.append(lease)
    except Exception as exc:
        for lease in reversed(leases):
            lease.release()
        job.status = "error"
        job.error = str(exc)
        add_log(job, f"Execução não iniciada: {exc}")
        try:
            automation_metrics.finished(job.id, job.status)
        except Exception:
            logger.exception("Falha ao registrar termino de job em metricas")
        return

    def runner():
        try:
            add_log(job, "Thread iniciada.")
            add_log(job, "Processamento iniciado.")

            result = func(job, *args, **kwargs)

            job.result_file = result
            job.status = "done"

            if job.module == "OP930" and job.error:
                add_log(job, job.error)
            elif job.module == "OP001 Transporte" and job.error:
                add_log(job, f"Planilha processada. {job.error}")
            else:
                add_log(job, "Processamento finalizado com sucesso.")

        except MonitoringDetached as exc:
            job.status = "detached"
            job.error = str(exc)
            add_log(job, str(exc))
        except Exception as exc:
            job.status = "error"
            job.error = str(exc)
            if job.module == "OP930":
                job.publication_status = "not_published"

            add_log(job, f"Erro: {exc}")
        finally:
            for lease in reversed(leases):
                lease.release()
            if job.status != "detached":
                try:
                    automation_metrics.finished(job.id, job.status)
                except Exception:
                    logger.exception("Falha ao registrar termino de job em metricas")

    thread = threading.Thread(target=runner, daemon=True)
    try:
        thread.start()
    except BaseException:
        for lease in reversed(leases):
            lease.release()
        raise


def enqueue_manual_ssw(request, task, params):
    from fastapi import HTTPException
    from modules.local_agent.delegation import enqueue_ssw_task
    from web.session_store import RemoteAuthenticatedClient, obter_client

    client = obter_client(request)
    if not isinstance(client, RemoteAuthenticatedClient):
        raise HTTPException(409, "Entre no Nexus com a sessão SSW do agente individual.")
    owner = request.session.get("ssw_session_id")
    if not owner:
        raise HTTPException(409, "Sessão Nexus ausente.")
    try:
        remote_id = enqueue_ssw_task(
            task, {**params, **client.identity_payload()},
            idempotency_key=None, concurrency_key=f"ssw.session:{client.session_binding}",
            target_agent_id=client.agent_id, priority=40,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return remote_id, client.agent_id, owner


def start_manual_ssw(request, task, params, label):
    from fastapi.responses import RedirectResponse

    remote_id, agent_id, owner = enqueue_manual_ssw(request, task, params)
    job = criar_job(label)
    job.owner = owner
    job.remote_id = remote_id
    job.manual_task = task
    job.agent_id = agent_id
    job.manual_params = dict(params)
    from web.session_store import obter_client
    job.manual_identity = obter_client(request).identity_payload()
    executar_job(job, await_manual_ssw, task, remote_id, agent_id)
    return RedirectResponse(f"/jobs/{job.id}", status_code=303)


async def manual_workbook(upload):
    import base64
    from fastapi import HTTPException
    from modules.local_agent.config import MANUAL_WORKBOOK_MAX_BYTES

    content = await upload.read(MANUAL_WORKBOOK_MAX_BYTES + 1)
    if not content or len(content) > MANUAL_WORKBOOK_MAX_BYTES:
        raise HTTPException(422, "Envie uma planilha de até 1 MiB.")
    return {
        "filename": str(upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1],
        "workbook_base64": base64.b64encode(content).decode("ascii"),
    }


def await_manual_ssw(job, task, remote_id, agent_id, *, lg=False):
    from datetime import datetime, timedelta
    from modules.local_agent.config import MANUAL_SSW_QUEUE_SECONDS, load_server_settings
    from modules.local_agent.repository import LocalAgentRepository, utc_now

    settings = load_server_settings()
    repo = LocalAgentRepository(settings.database_path)
    deadline = time.monotonic() + 7200 if task != "ssw.manual.incidentes_op930" else None
    queue_deadline = time.monotonic() + MANUAL_SSW_QUEUE_SECONDS
    seen = 0
    while deadline is None or time.monotonic() < deadline:
        remote = repo.get_job(remote_id, include_log_ids=True)
        if not remote or remote["target_agent_id"] != agent_id or remote["task"] != task:
            raise RuntimeError("Execução remota indisponível.")
        for entry in remote["logs"]:
            if entry["id"] > seen:
                add_log(job, entry["message"], event_at=entry.get("event_at"),
                        received_at=entry.get("created_at"))
                seen = entry["id"]
        set_progress(job, remote["progress_current"], remote["progress_total"])
        job.started_at = remote.get("started_at") or remote.get("created_at")
        job.finished_at = remote.get("finished_at")
        status = remote["status"]
        if (task == "ssw.manual.incidentes_op930" and status == "LEASED"
                and remote.get("started_at")
                and utc_now() - datetime.fromisoformat(remote["started_at"])
                >= timedelta(seconds=repo._op930_ceiling())):
            repo.expire_op930_if_due(remote_id)
            continue
        if status == "SUCCEEDED":
            return _receive_manual_result(job, repo, remote, agent_id, lg=lg)
        if status in {"FAILED", "CANCELLED"}:
            if status == "CANCELLED":
                job.outcome = "cancelled"
                raise RuntimeError("Execução cancelada no agente.")
            if (remote["error_message"] or "").startswith("SSWBrowserAuthenticationError:"):
                raise RuntimeError("Sessão SSW expirada. Entre novamente no Nexus.")
            raise RuntimeError("A execução falhou ou foi cancelada no agente. Verifique o resultado antes de repetir.")
        if status == "LEASED" and datetime.fromisoformat(remote["lease_expires_at"]) < utc_now():
            if task == "ssw.manual.incidentes_op930":
                job.connection_state = "Pausado: aguardando reconciliação do lease"
                time.sleep(1)
                continue
            raise RuntimeError("O agente perdeu a conexão. O resultado pode ser incerto. Verifique o SSW antes de repetir.")
        if task == "ssw.manual.incidentes_op930":
            if status == "LEASED":
                last_confirmed = datetime.fromisoformat(remote.get("updated_at") or utc_now().isoformat())
                if utc_now() - last_confirmed > timedelta(seconds=25):
                    job.connection_state = "Reconectando"
                elif job.connection_state.startswith("Pausado"):
                    job.connection_state = "Retomando"
                else:
                    job.connection_state = "Executando"
            else:
                job.connection_state = "Aguardando agente"
        if status == "QUEUED" and time.monotonic() >= queue_deadline:
            repo.request_cancel(remote_id)
            raise RuntimeError("O agente não iniciou a tarefa. Confira a conexão e as permissões.")
        time.sleep(1)
    raise MonitoringDetached("Acompanhamento encerrado. A tarefa continua no agente; reconecte ao mesmo job.")


def _receive_manual_result(job, repo, remote, agent_id, *, lg=False):
    from modules.local_agent.config import GCE_MAX_REPORT_BYTES, MANUAL_ARTIFACT_KIND
    from modules.local_agent.ssw_tasks import _manual_filename

    task = remote["task"]
    result = remote["result"]
    manifest = result.get("files")
    if not isinstance(manifest, list) or not 1 <= len(manifest) <= 64 or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str) or not _manual_filename(row["name"])
        or not isinstance(row.get("periodo"), str) or len(row["periodo"]) > 240
        for row in manifest
    ):
        raise RuntimeError("Manifesto de arquivos inválido.")
    digest, content = repo.take_gce_reports(job_id=remote["id"], agent_id=agent_id, task=task)[MANUAL_ARTIFACT_KIND]
    if not 0 < len(content) <= GCE_MAX_REPORT_BYTES or not secrets.compare_digest(
        digest, hashlib.sha256(content).hexdigest()
    ) or result["artifact"] != {"bytes": len(content), "sha256": digest}:
        raise RuntimeError("Integridade do resultado remoto inválida.")
    _expire_manual_results()
    directory = TemporaryDirectory(prefix="nexus-manual-resultado-")
    root = Path(directory.name)
    try:
        archive = root / "resultado.zip"
        archive.write_bytes(content)
        del content
        with ZipFile(archive) as bundle:
            entries = bundle.infolist()
            if [entry.filename for entry in entries] != [str(i) for i in range(len(manifest))] or any(
                entry.compress_type != ZIP_STORED or entry.file_size <= 0 for entry in entries
            ) or sum(entry.file_size for entry in entries) > GCE_MAX_REPORT_BYTES:
                raise RuntimeError("Conteúdo do resultado remoto inválido.")
            for entry in entries:
                with bundle.open(entry) as source, (root / entry.filename).open("xb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
        archive.unlink()
        files = _finish_manual_result(job, task, result, root, manifest,
                                      domain=repo.agent_domain(agent_id))
        base = "/documentos-lg/jobs" if lg else "/jobs"
        job.result_files = [
            {**row, "url": f"{base}/{job.id}/arquivos/{index}"}
            for index, row in enumerate(files)
        ]
        job.result_file_digests = []
        for index in range(len(files)):
            with (root / str(index)).open("rb") as stream:
                job.result_file_digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
        job.private_results = directory
        job.results_expire_at = time.monotonic() + 7200
        if task == "ssw.manual.incidentes_op930" and job.outcome == "partial":
            from web.op930_artifacts import save

            job.result_dir, metadata = save(job, root)
            job.result_expires_at = metadata["expires_at"]
            job.result_file_digests = metadata["digests"]
            directory.cleanup()
            job.private_results = None
            repo.acknowledge_op930_report(job_id=remote["id"], agent_id=agent_id, digest=digest)
        elif task == "ssw.manual.incidentes_op930":
            repo.acknowledge_op930_report(job_id=remote["id"], agent_id=agent_id, digest=digest)
    except BaseException:
        directory.cleanup()
        raise
    if result.get("interrupted") is True and not job.error:
        job.error = (
            "Lote interrompido. Baixe a planilha parcial e concilie o lançamento incerto antes de repetir."
            if task == "ssw.manual.debitos"
            else "Coleta interrompida. Os relatórios já concluídos estão disponíveis."
        )
    return job.result_files


def _finish_manual_result(job, task, result, root, files, *, domain=DEFAULT_DOMAIN):
    from datetime import date

    if domain != DEFAULT_DOMAIN and task in {"ssw.manual.metricas_op455", "ssw.manual.documentos_lg"}:
        raise RuntimeError(f"Resultado de {domain} recusado na base central da {DEFAULT_DOMAIN}.")
    if task == "ssw.manual.op535":
        from operations.op535.workflow import processar_relatorio_op535

        original = (root / "0").rename((root / "0").with_suffix(Path(files[0]["name"]).suffix))
        generated = processar_relatorio_op535(original, root, job)
        original.unlink()
        generated.replace(root / "0")
        return [{"name": generated.name, "periodo": "OP535 - Regime Tributário"}]
    if task == "ssw.manual.metricas_op455":
        from modules.metricas.service import MetricasService

        original = (root / "0").rename((root / "0").with_suffix(Path(files[0]["name"]).suffix))
        result = MetricasService().atualizar_op455(
            triggered_by="manual", triggered_user_id=job.triggered_user_id,
            arquivo_coletado=original, nome_coletado=files[0]["name"],
        )
        if result.get("success") is not True:
            raise RuntimeError("Falha ao atualizar o snapshot de métricas.")
        original.unlink()
        return []
    if task == "ssw.manual.incidentes_op930":
        from operations.incidentes.workflow import publicar_incidentes

        if len(files) != 2:
            raise RuntimeError("Arquivos de publicação OP930 incompletos.")
        job.xml_coverage = result.get("op930_xml_coverage") or {}
        if result.get("op930_partial") is True:
            job.outcome = "partial"
            job.recoverable = result.get("op930_recoverable") is True
            job.publication_status = "not_published"
            job.error = "Relatório parcial. A auditoria está disponível para download e o dashboard não foi atualizado."
            return files
        if domain != DEFAULT_DOMAIN:
            # Dashboard e histórico de incidentes são da ROD: outro domínio só recebe os arquivos.
            job.outcome = "complete_download_only"
            job.publication_status = "not_published"
            return files
        # Os publishers usam nomes com extensão. A exposição web continua por índice.
        audit, volume = (root / "auditoria.xlsx", root / "volume.xlsx")
        (root / "0").rename(audit)
        (root / "1").rename(volume)
        publicar_incidentes(
            arquivo_auditoria=audit, arquivo_volume=volume, importar_mysql=False,
            total=0, extraidos=[], sem_dados=[], falhas_extracao=[], log=lambda msg: add_log(job, msg),
        )
        audit.rename(root / "0")
        volume.unlink()
        job.outcome = ("complete_with_pending" if result.get("op930_pending", 0) else
                       "complete_with_absence" if job.xml_coverage.get("INDISPONIVEL_COMPROVADO", 0) else
                       "complete")
        job.publication_status = "published"
        return files[:1]
    if task == "ssw.manual.documentos_lg":
        from modules.documentos_lg.service import importar_com_log

        by_name = {row["name"]: root / str(index) for index, row in enumerate(files)}
        for entry in result.get("imports", []):
            path = by_name[entry["name"]]
            report = entry["report"]
            if report not in {"OP435", "OP455", "OP930"}:
                raise RuntimeError("Relatório LG inválido.")
            # O importador identifica o formato pela extensão.
            named = path.with_suffix(Path(entry["name"]).suffix)
            path.rename(named)
            try:
                importar_com_log(job, report, named, date.fromisoformat(entry["start"]), date.fromisoformat(entry["end"]))
            except Exception:
                job.error = "Falha na importação central. Os relatórios coletados estão disponíveis."
                break
            finally:
                named.rename(path)
    return files


def _expire_manual_results():
    now = time.monotonic()
    for job in tuple(JOBS.values()):
        if job.private_results is not None and now >= job.results_expire_at:
            job.private_results.cleanup()
            job.private_results = None


def manual_resume_available(job: Job) -> bool:
    _expire_manual_results()
    return bool(job.module == "OP930" and job.outcome == "partial" and job.recoverable
                and (job.private_results is not None or
                     (job.result_dir is not None and time.time() < job.result_expires_at))
                and job.remote_id
                and job.agent_id and job.owner and job.manual_params
                and len(job.result_files) == 2
                and len(job.result_file_digests) == 2
                and [row.get("name") for row in job.result_files] ==
                ["incidentes_op930_parcial.xlsx", "volume_ctrcs_op930.xlsx"])


def manual_result_file(job, index):
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    _expire_manual_results()
    if not 0 <= index < len(job.result_files):
        raise HTTPException(404, "Arquivo não encontrado ou expirado.")
    if job.result_dir is not None:
        from web.op930_artifacts import load

        loaded = load(job.id)
        if loaded is None:
            raise HTTPException(404, "Arquivo não encontrado ou expirado.")
        path = loaded[0] / str(index)
    elif job.private_results is not None:
        path = Path(job.private_results.name) / str(index)
    else:
        raise HTTPException(404, "Arquivo não encontrado ou expirado.")
    if not path.is_file():
        raise HTTPException(404, "Arquivo não encontrado.")
    return FileResponse(path, filename=job.result_files[index]["name"], headers={"Cache-Control": "private, no-store"})


def load_durable_op930(job_id: str) -> Job | None:
    from web.op930_artifacts import load

    loaded = load(job_id)
    if loaded is None:
        return None
    path, data = loaded
    job = Job(id=job_id, module="OP930", status="done", outcome="partial",
              publication_status="not_published", recoverable=data.get("recoverable") is True,
              remote_id=data["remote_id"], agent_id=data["agent_id"],
              manual_identity=data["identity"], manual_params=data["params"],
              result_file_digests=data["digests"], result_dir=path,
              result_expires_at=data["expires_at"],
              started_at=data.get("started_at"), finished_at=data.get("finished_at"),
              progress=data.get("progress", 0), total=data.get("total", 0))
    job.result_files = [
        {"name": name, "periodo": "Auditoria parcial" if index == 0 else "Volume OP930",
         "url": f"/jobs/{job_id}/arquivos/{index}"}
        for index, name in enumerate(data["files"])
    ]
    JOBS[job_id] = job
    return job
