import os
import smtplib
import ssl
from contextlib import suppress
from email.headerregistry import Address
from email.message import EmailMessage
from string import Template

from modules.whirlpool.config import WhirlpoolSettings
from modules.whirlpool.schemas import EstadoEnvio


class EnvioWhirlpoolDesabilitado(RuntimeError):
    pass


class WhirlpoolSMTP:
    """Transporte SMTP com as variáveis compartilhadas do Nexus."""

    def __init__(self, settings: WhirlpoolSettings | None = None):
        self.settings = settings

    @staticmethod
    def modelo(planta: str, transporte: str) -> tuple[str, str]:
        subject = os.getenv("WHIRLPOOL_MAIL_SUBJECT", "").strip()
        body = os.getenv("WHIRLPOOL_MAIL_BODY", "").strip()
        if not subject or not body:
            raise ValueError("Configure o assunto e o texto aprovados para e-mails Whirlpool.")
        try:
            values = {"planta": planta, "transporte": transporte}
            subject, body = (Template(text).substitute(values) for text in (subject, body))
        except (KeyError, ValueError):
            raise ValueError("Modelo de e-mail Whirlpool inválido.") from None
        if len(subject) > 255 or len(body) > 20_000 or any(c in subject for c in "\r\n\0"):
            raise ValueError("Modelo de e-mail Whirlpool inválido.")
        return subject, body

    def validar(self) -> tuple:
        if not (self.settings or WhirlpoolSettings.from_env()).smtp_enabled:
            raise EnvioWhirlpoolDesabilitado("Envio SMTP Whirlpool desabilitado.")
        host = os.getenv("SMTP_HOST", "").strip()
        user = os.getenv("SMTP_USER", "").strip()
        password = os.getenv("SMTP_PASSWORD", "")
        sender = os.getenv("SMTP_FROM", "").strip() or user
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
        recipients = [Address(addr_spec=value) for value in draft["destinatarios"]]
        message["From"] = Address(addr_spec=sender)
        message["To"] = ", ".join(str(item) for item in recipients)
        message["Subject"] = draft["assunto"]
        message.set_content(draft["corpo"])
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
            refused = server.send_message(message, from_addr=sender,
                                          to_addrs=[item.addr_spec for item in recipients])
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
