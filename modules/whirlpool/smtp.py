import os
import smtplib
import ssl
from contextlib import suppress
from email.headerregistry import Address
from email.message import EmailMessage
from html import escape
from pathlib import Path
from string import Template

from modules.whirlpool.config import PROJECT_ROOT, WhirlpoolSettings
from modules.whirlpool.excel import separar_destinatarios
from modules.whirlpool.mail_html import preparar_html
from modules.whirlpool.schemas import EstadoEnvio


class EnvioWhirlpoolDesabilitado(RuntimeError):
    pass


ASSUNTO_COMERCIAL = "Coleta: $coletas TR $transporte OI $oi NF $nf Chave $chave Prazo Máximo $prazo -"
CORPO_COMERCIAL = (Path(__file__).parent / "templates" / "email_comercial.html").read_text(encoding="utf-8").strip()


class WhirlpoolSMTP:
    """Transporte SMTP com as variáveis compartilhadas do Nexus."""

    def __init__(self, settings: WhirlpoolSettings | None = None):
        self.settings = settings

    def modelo(self, fields: dict[str, str]) -> dict:
        subject = os.getenv("WHIRLPOOL_MAIL_SUBJECT", "").strip() or ASSUNTO_COMERCIAL
        body = os.getenv("WHIRLPOOL_MAIL_BODY", "").strip() or CORPO_COMERCIAL
        try:
            if subject != ASSUNTO_COMERCIAL:
                raise ValueError
            subject = Template(subject).substitute(fields)
            body = Template(body).substitute({key: escape(value) for key, value in fields.items()})
        except (KeyError, ValueError):
            raise ValueError("Use o assunto comercial e os campos suportados da Whirlpool.") from None
        if len(subject) > 255 or len(body) > 20_000 or any(c in subject for c in "\r\n\0"):
            raise ValueError("Modelo de e-mail Whirlpool inválido.")
        sender = self._remetente()
        name = os.getenv("WHIRLPOOL_MAIL_FROM_NAME", "").strip()
        if any(c in name for c in "\r\n\0"):
            raise ValueError("Nome do remetente Whirlpool inválido.")
        html, text = preparar_html(body + self._assinatura())
        if not text:
            raise ValueError("O modelo HTML Whirlpool não contém texto.")
        return {"assunto": subject, "corpo_html": html, "corpo_texto": text,
                "cc": list(separar_destinatarios(os.getenv("WHIRLPOOL_MAIL_CC", ""))),
                "remetente": sender, "nome_remetente": name}

    def _assinatura(self) -> str:
        configured = os.getenv("WHIRLPOOL_MAIL_SIGNATURE_FILE", "").strip()
        if not configured:
            return ""
        try:
            path = Path(configured)
            data_dir = (self.settings or WhirlpoolSettings.from_env()).data_dir.resolve()
            if not path.is_absolute():
                raise ValueError
            path = path.resolve(strict=True)
            if path.is_relative_to(PROJECT_ROOT) and not path.is_relative_to(data_dir):
                raise ValueError
            if not path.is_file() or (os.name != "nt" and path.stat().st_mode & 0o077):
                raise ValueError
            with path.open("rb") as handle:
                content = handle.read(131073)
            if len(content) > 131072:
                raise ValueError
            return "\n" + content.decode("utf-8-sig")
        except (OSError, ValueError):
            raise ValueError("Assinatura Whirlpool indisponível. Configure um arquivo HTML privado em UTF-8.") from None

    @staticmethod
    def _remetente() -> str:
        sender = os.getenv("SMTP_FROM", "").strip() or os.getenv("SMTP_USER", "").strip()
        try:
            if not sender or not Address(addr_spec=sender).domain:
                raise ValueError
        except (ValueError, IndexError):
            raise ValueError("Remetente SMTP do Nexus não configurado ou inválido.") from None
        return sender

    def validar(self) -> tuple:
        if not (self.settings or WhirlpoolSettings.from_env()).smtp_enabled:
            raise EnvioWhirlpoolDesabilitado("Envio SMTP Whirlpool desabilitado.")
        host = os.getenv("SMTP_HOST", "").strip()
        user = os.getenv("SMTP_USER", "").strip()
        password = os.getenv("SMTP_PASSWORD", "")
        sender = self._remetente()
        try:
            port = int(os.getenv("SMTP_PORT", "465"))
            timeout = int(os.getenv("SMTP_TIMEOUT", "60"))
            if not host or not sender or not 1 <= port <= 65535 or not 1 <= timeout <= 300 or bool(user) != bool(password):
                raise ValueError
            Address(addr_spec=sender)
        except ValueError:
            raise ValueError("Configuração SMTP do Nexus incompleta ou inválida.") from None
        return host, port, timeout, user, password, sender

    def enviar(self, draft=None, attachments=()) -> tuple[EstadoEnvio, str]:
        host, port, timeout, user, password, sender = self.validar()
        message = EmailMessage()
        if draft["remetente"] != sender:
            return EstadoEnvio.ERRO, "Remetente alterado após a prévia. Prepare uma nova execução."
        recipients = [Address(addr_spec=value) for value in draft["destinatarios"]]
        cc = [Address(addr_spec=value) for value in draft["cc"]]
        message["From"] = Address(display_name=draft["nome_remetente"], addr_spec=sender)
        message["To"] = ", ".join(str(item) for item in recipients)
        if cc:
            message["Cc"] = ", ".join(str(item) for item in cc)
        message["Subject"] = draft["assunto"]
        message.set_content(draft["corpo_texto"])
        message.add_alternative(draft["corpo_html"], subtype="html")
        for filename, content in attachments:
            message.add_attachment(content, maintype="application", subtype="pdf", filename=filename)

        server = None
        submitting = False
        try:
            tls = ssl.create_default_context()
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=tls)
            else:
                server = smtplib.SMTP(host, port, timeout=timeout)
                server.starttls(context=tls)
            if user:
                server.login(user, password)
            submitting = True
            envelope = list(dict.fromkeys(item.addr_spec for item in (*recipients, *cc)))
            refused = server.send_message(message, from_addr=sender, to_addrs=envelope)
            if refused:
                return EstadoEnvio.VERIFICAR_ENVIO, "SMTP aceitou somente parte dos destinatários. Confira antes de reenviar."
            return EstadoEnvio.ENVIADO, "SMTP aceitou a mensagem para todos os destinatários."
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            return EstadoEnvio.ERRO, "O servidor SMTP recusou a mensagem."
        except (OSError, smtplib.SMTPException):
            if submitting:
                return EstadoEnvio.VERIFICAR_ENVIO, "SMTP sem confirmação. Confira antes de reenviar."
            return EstadoEnvio.ERRO, "Não foi possível estabelecer ou autenticar a conexão SMTP."
        finally:
            if server is not None:
                with suppress(OSError, smtplib.SMTPException):
                    if submitting:
                        server.quit()
                    else:
                        server.close()
