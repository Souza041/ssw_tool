import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from modules.local_agent import config, delegation, repository
from web import routes
from web import jobs
from web.jobs import Job


@pytest.mark.parametrize("delegated", [False, True])
def test_transporte_jobs_and_downloads_are_private(monkeypatch, tmp_path, delegated):
    client = SimpleNamespace(agent_id="agent-a", session_binding="binding-a", identity_payload=lambda: {})
    owner = SimpleNamespace(session={"ssw_session_id": "session-a"})
    other = SimpleNamespace(session={"ssw_session_id": "session-b"})
    upload = SimpleNamespace(filename=r"C:\fakepath\coletas.xlsx", read=async_upload)
    job = Job(id="job-a")
    begin = Mock()
    enqueue = Mock(return_value="remote-a")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(delegation, "delegation_enabled", lambda *_: delegated)
    monkeypatch.setattr(delegation, "enqueue_ssw_task", enqueue)
    monkeypatch.setattr(routes, "exigir_client", lambda _: client)
    monkeypatch.setattr(routes, "obter_client", lambda _: client)
    monkeypatch.setattr(routes, "criar_job", lambda _: job)
    monkeypatch.setattr(routes, "executar_job", begin)
    monkeypatch.setattr(routes, "JOBS", {job.id: job})
    assert asyncio.run(routes.op001_transporte_run(owner, upload)).headers["location"] == "/jobs/job-a"
    assert job.owner == "session-a"
    with pytest.raises(HTTPException) as denied:
        routes.job_stream(other, job.id)
    assert denied.value.status_code == 404
    if delegated:
        assert enqueue.call_args.args[1]["filename"] == "coletas.xlsx"
        assert enqueue.call_args.kwargs["target_agent_id"] == "agent-a"
        fake_remote(monkeypatch, {"status": "SUCCEEDED", "progress_current": 2, "progress_total": 2,
                                  "result": {"filename": "resultado.xlsx",
                                             "workbook_base64": base64.b64encode(b"planilha").decode()}})
    else:
        monkeypatch.setattr(routes, "OP001Coleta", Mock())

        def process(*, input_file, output_file, resumo, **_):
            assert input_file.read_bytes() == b"planilha"
            resumo.update(ok=1, erros=0, ignorados=0)
            output_file.write_bytes(b"planilha")
            return output_file

        monkeypatch.setattr(routes, "processar_planilha_transporte", process)

    fn, args = begin.call_args.args[1], begin.call_args.args[2:]
    assert fn(job, *args)[0]["url"] == "/jobs/job-a/arquivos/0"
    try:
        with pytest.raises(HTTPException) as denied:
            routes.job_download(other, job.id, 0)
        assert denied.value.status_code == 404
        response = routes.job_download(owner, job.id, 0)
        assert Path(response.path).read_bytes() == b"planilha"
        assert response.headers["cache-control"] == "private, no-store"
        assert not (tmp_path / "downloads").exists()
        if delegated:
            assert (job.progress, job.total) == (2, 2)
    finally:
        job.private_results.cleanup()


async def async_upload():
    return b"planilha"


def fake_remote(monkeypatch, state):
    remote = Mock()
    remote.get_job.return_value = state
    monkeypatch.setattr(repository, "LocalAgentRepository", lambda *_args, **_kwargs: remote)
    monkeypatch.setattr(config, "load_server_settings", lambda: SimpleNamespace(
        database_path="unused", max_payload_bytes=1, max_result_bytes=1, max_log_bytes=1,
    ))
    return remote


@pytest.mark.parametrize(("state", "message"), [
    ({"status": "FAILED", "error_message": "SSWBrowserAuthenticationError: falha no handler"}, "Sessão SSW expirada"),
    ({"status": "FAILED", "error_message": "SSWUncertainResultError: falha no handler"}, "resultado incerto"),
    ({"status": "LEASED", "lease_expires_at": "2020-01-01T00:00:00+00:00"}, "perdeu a conexão"),
])
def test_transporte_reports_remote_failure_without_requeue(monkeypatch, state, message):
    remote = fake_remote(monkeypatch, state)
    with pytest.raises(RuntimeError, match=message):
        routes.executar_job_remoto_op001(Job(id="job", owner="session"), "remote", "OP001")
    remote.request_cancel.assert_not_called()
    remote.get_job.assert_called_once_with("remote")


def test_transporte_keeps_legitimate_queue_wait(monkeypatch):
    remote = fake_remote(monkeypatch, None)
    remote.get_job.side_effect = [
        {"status": "QUEUED"},
        {"status": "SUCCEEDED", "result": {
            "filename": "resultado.xlsx", "workbook_base64": base64.b64encode(b"planilha").decode(),
        }},
    ]
    monkeypatch.setattr(routes.time, "monotonic", Mock(side_effect=[0, 121, 122, 122, 122]))
    monkeypatch.setattr(routes.time, "sleep", Mock())
    store = Mock(return_value=[])
    monkeypatch.setattr(routes, "_op001_transporte_result", store)
    job = Job(id="job", owner="session")
    routes.executar_job_remoto_op001(job, "remote", "OP001")
    store.assert_called_once_with(job, "resultado.xlsx", b"planilha")
    remote.request_cancel.assert_not_called()


def test_transporte_remoto_exibe_aviso_operacional_e_entrega_planilha(monkeypatch):
    warning = "Nenhuma coleta gerada. Falharam 10 linhas. Confira a planilha."
    fake_remote(monkeypatch, {"status": "SUCCEEDED", "result": {
        "success": False, "operational_warning": warning, "filename": "resultado.xlsx",
        "workbook_base64": base64.b64encode(b"planilha").decode(),
    }})
    job = Job(id="job", module="OP001 Transporte", owner="session")
    try:
        files = routes.executar_job_remoto_op001(job, "remote", "OP001")
        assert files[0]["url"] == "/jobs/job/arquivos/0"
        assert job.error == warning
    finally:
        if job.private_results:
            job.private_results.cleanup()


def test_transporte_com_zero_coletas_nao_publica_log_de_sucesso(monkeypatch):
    monkeypatch.setattr(jobs.automation_metrics, "finished", Mock())
    monkeypatch.setattr(jobs.threading, "Thread", lambda target, **_: SimpleNamespace(start=target))
    job = Job(id="job", module="OP001 Transporte", owner="session")
    files = [{"url": "/jobs/job/arquivos/0"}]

    def finish(current):
        current.error = "Nenhuma coleta gerada. Falharam 2 linhas. Confira a planilha."
        current.result_files = files
        return files

    jobs.executar_job(job, finish)
    assert job.status == "done" and job.result_files == files
    logs = "\n".join(job.logs.queue)
    assert "Nenhuma coleta gerada" in logs
    assert "finalizado com sucesso" not in logs
