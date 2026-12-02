import hashlib
import os
import uuid
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from modules.whirlpool.config import WhirlpoolSettings
from modules.whirlpool.excel import PlanilhaWhirlpoolInvalida, salvar_relatorio_envio, simular_planilha
from modules.whirlpool.portal import LINK_DOCUMENTOS
from modules.whirlpool.repository import WhirlpoolRepository
from modules.whirlpool.schemas import EstadoEnvio, EstadoExecucao
from modules.whirlpool.smtp import WhirlpoolSMTP


class UploadWhirlpoolInvalido(ValueError):
    def __init__(self, message: str, run_id: str | None = None) -> None:
        super().__init__(message)
        self.run_id = run_id


def owner_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


class WhirlpoolService:
    def __init__(
        self,
        settings: WhirlpoolSettings | None = None,
        repository: WhirlpoolRepository | None = None,
    ) -> None:
        self.settings = settings or WhirlpoolSettings.from_env()
        self.repository = repository or WhirlpoolRepository(self.settings.data_dir)

    def _validate_upload(self, content: bytes, filename: str) -> str:
        safe_name = Path(filename or "whirlpool.xlsx").name[:180]
        if Path(safe_name).suffix.casefold() != ".xlsx":
            raise UploadWhirlpoolInvalido("Envie um arquivo com extensão .xlsx.")
        if not content:
            raise UploadWhirlpoolInvalido("O arquivo enviado está vazio.")
        if len(content) > self.settings.max_upload_bytes:
            raise UploadWhirlpoolInvalido("O arquivo excede o limite permitido.")
        if not content.startswith(b"PK"):
            raise UploadWhirlpoolInvalido("O conteúdo enviado não é um XLSX válido.")
        try:
            with ZipFile(BytesIO(content)) as archive:
                members = archive.infolist()
                total_uncompressed = sum(item.file_size for item in members)
                if (
                    len(members) > 2_000
                    or total_uncompressed > self.settings.max_upload_bytes * 10
                    or "[Content_Types].xml" not in archive.namelist()
                ):
                    raise UploadWhirlpoolInvalido(
                        "O XLSX excede os limites seguros de processamento."
                    )
        except BadZipFile as exc:
            raise UploadWhirlpoolInvalido("O conteúdo enviado não é um XLSX válido.") from exc
        return safe_name

    @staticmethod
    def _write_private(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.parent / f".whp-{uuid.uuid4().hex[:8]}.tmp"
        with temporary.open("xb") as handle:
            handle.write(content)
        os.replace(temporary, path)

    def simular(self, content: bytes, filename: str, owner: str) -> dict:
        safe_name = self._validate_upload(content, filename)
        run_id = uuid.uuid4().hex
        run_dir = self.settings.data_dir / "files" / run_id
        input_path = run_dir / "entrada.xlsx"
        result_path = run_dir / "resultado.xlsx"
        self._write_private(input_path, content)

        record = self.repository.criar_execucao({
            "id": run_id,
            "owner_hash": owner,
            "arquivo_original": safe_name,
            "status": EstadoExecucao.PROCESSANDO.value,
            "modo": "SIMULACAO",
            "progresso": 0,
            "total": 0,
            "input_path": str(input_path),
            "result_path": None,
            "resumo": None,
            "erro": None,
            "envio_real": False,
        })
        try:
            summary = simular_planilha(input_path, result_path)
            return self.repository.atualizar_execucao(
                run_id,
                status=EstadoExecucao.SIMULADO.value,
                progresso=summary["total_linhas"],
                total=summary["total_linhas"],
                result_path=str(result_path),
                resumo=summary,
                envio_real=False,
            )
        except (PlanilhaWhirlpoolInvalida, ValueError) as exc:
            self.repository.atualizar_execucao(
                run_id,
                status=EstadoExecucao.ERRO.value,
                erro=str(exc),
                envio_real=False,
            )
            raise UploadWhirlpoolInvalido(str(exc), run_id=run_id) from exc
        except Exception as exc:
            message = "Falha interna ao processar a planilha Whirlpool."
            self.repository.atualizar_execucao(
                run_id,
                status=EstadoExecucao.ERRO.value,
                erro=message,
                envio_real=False,
            )
            raise UploadWhirlpoolInvalido(message, run_id=run_id) from exc

    def obter_do_usuario(self, run_id: str, owner: str) -> dict | None:
        record = self.repository.obter_execucao(run_id)
        if record is None or record.get("owner_hash") != owner:
            return None
        return record

    def listar_do_usuario(self, owner: str) -> list[dict]:
        return self.repository.listar_execucoes(owner)

    def resultado_do_usuario(self, run_id: str, owner: str, *, envio: bool = False) -> Path | None:
        record = self.obter_do_usuario(run_id, owner)
        key = "envio_result_path" if envio else "result_path"
        if not record or not record.get(key):
            return None
        result = Path(record[key]).resolve()
        allowed = (self.settings.data_dir / "files" / run_id).resolve()
        if allowed not in result.parents or not result.is_file():
            return None
        return result

    def _pasta_previa(self, run_id: str, preview_id: str) -> Path:
        return (self.settings.data_dir / "files" / run_id / "portal" / preview_id).resolve()

    def preparar_previa(self, run_id: str, owner: str, job_id: str, resultados: list) -> None:
        record = self.obter_do_usuario(run_id, owner)
        if not record or not record.get("resumo"):
            raise ValueError("Simulação indisponível.")
        operations = record["resumo"]["operacoes"]
        if any("planta" not in operation for operation in operations):
            raise ValueError("Reenvie a planilha para preparar a prévia nesta versão.")
        groups = defaultdict(list)
        for item in operations:
            groups[(item["planta"].casefold(), item["transporte"].casefold())].append(item)
        portal = {(item.planta.casefold(), item.transporte.casefold()): item for item in resultados}
        folder = self._pasta_previa(run_id, job_id)
        messages, skipped = [], []
        for pair, rows in groups.items():
            label = {"planta": rows[0]["planta"], "transporte": rows[0]["transporte"],
                     "linhas": [row["linha"] for row in rows]}
            pending = [row for row in rows if row["estado"] == EstadoEnvio.PENDENTE.value]
            recipients = {tuple(sorted(row["destinatarios"])) for row in pending}
            result = portal.get(pair)
            if not pending and all(row["estado"] == EstadoEnvio.ENVIADO.value for row in rows):
                skipped.append({**label, "estado": "IGNORADO", "mensagem": "Já informado como enviado na planilha."})
                continue
            if len(pending) != len(rows) or len(recipients) != 1:
                skipped.append({**label, "estado": "ERRO", "mensagem": "Transporte com destinatários ou estados divergentes."})
                continue
            if (not result or result.status != "DOCUMENTOS_BAIXADOS"
                    or len(result.documentos) != len(LINK_DOCUMENTOS)):
                skipped.append({**label, "estado": "ERRO", "mensagem": "Documentos obrigatórios indisponíveis no portal."})
                continue
            subject, body = WhirlpoolSMTP.modelo(label["planta"], label["transporte"])
            docs = []
            try:
                for document in result.documentos:
                    path = Path(document).resolve()
                    relative = path.relative_to(folder)
                    data = path.read_bytes()
                    if path.suffix.lower() != ".pdf" or not data.startswith(b"%PDF-"):
                        raise ValueError
                    docs.append({"nome": path.name, "arquivo": relative.as_posix(),
                                 "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
                if len({doc["arquivo"] for doc in docs}) != len(LINK_DOCUMENTOS):
                    raise ValueError
            except (OSError, ValueError):
                skipped.append({**label, "estado": "ERRO", "mensagem": "Documentos do portal inválidos ou indisponíveis."})
                continue
            group_key = hashlib.sha256(("whirlpool:transporte:" + "\x1f".join(pair)).encode("utf-8")).hexdigest()
            messages.append({**label, "destinatarios": list(recipients.pop()), "assunto": subject, "corpo": body,
                             "anexos": docs, "chaves": [group_key, *sorted({row["chave_idempotencia"] for row in pending})]})
        self.repository.registrar_previa(run_id, owner, {"id": job_id, "mensagens": messages, "impedimentos": skipped})

    def anexo_da_previa(self, run_id: str, preview_id: str, document: dict) -> Path:
        folder = self._pasta_previa(run_id, preview_id)
        path = (folder / document["arquivo"]).resolve()
        if folder not in path.parents or not path.is_file() or path.suffix.lower() != ".pdf":
            raise ValueError("Anexo da prévia indisponível.")
        return path

    def enviar_previa(self, record: dict, smtp: WhirlpoolSMTP, progress) -> None:
        run_id = record["id"]
        preview = record["previa"]
        state = record["envio"]
        results = list(preview["impedimentos"])
        messages = preview["mensagens"]
        smtp_executado = False
        progress(0, len(messages))
        for index, draft in enumerate(messages, 1):
            keys = tuple(draft["chaves"])
            try:
                attachments = []
                for document in draft["anexos"]:
                    path = self.anexo_da_previa(run_id, preview["id"], document)
                    with path.open("rb") as handle:
                        data = handle.read(document["bytes"] + 1)
                    if len(data) != document["bytes"] or hashlib.sha256(data).hexdigest() != document["sha256"]:
                        raise ValueError
                    attachments.append((document["nome"], data))
            except (OSError, ValueError):
                status, reason = EstadoEnvio.ERRO, "Anexo da prévia ausente ou alterado."
            else:
                if self.repository.reservar_chaves(keys, run_id):
                    smtp_executado = True
                    try:
                        status, reason = smtp.enviar(draft, attachments)
                    except Exception:
                        status, reason = EstadoEnvio.VERIFICAR_ENVIO, "Envio sem confirmação. Confira antes de repetir."
                    self.repository.registrar_estados(keys, status, run_id)
                else:
                    status, reason = "BLOQUEADO", "Já enviado, em andamento ou sem confirmação anterior."
            results.append({"planta": draft["planta"], "transporte": draft["transporte"], "linhas": draft["linhas"],
                            "estado": str(status), "mensagem": reason})
            self.repository.atualizar_execucao(run_id, envio={**state, "resultados": results},
                                              progresso=index, total=len(messages), envio_real=smtp_executado)
            progress(index, len(messages))
        source = self.resultado_do_usuario(run_id, record["owner_hash"])
        if source is None:
            raise ValueError("Planilha original da simulação indisponível.")
        output = source.with_name("envio.xlsx")
        temporary = output.with_name(".envio.xlsx")
        try:
            salvar_relatorio_envio(source, temporary, results)
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
        status = "CONCLUIDO" if all(row["estado"] in {"ENVIADO", "IGNORADO"} for row in results) else "COM_PENDENCIAS"
        self.repository.atualizar_execucao(run_id, envio={**state, "status": status, "resultados": results},
                                          envio_result_path=str(output))
