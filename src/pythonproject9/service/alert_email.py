import asyncio
import logging
import smtplib
import ssl
from contextlib import closing, suppress
from email.message import EmailMessage

from pythonproject9.config import AlertSettings


logger = logging.getLogger(__name__)


def _send_smtp(settings: AlertSettings, subject: str, body: str) -> None:
    message = EmailMessage()
    message["From"] = settings.email_from
    message["To"] = settings.email_to
    message["Subject"] = subject
    message.set_content(body)

    tls_context = ssl.create_default_context()
    if settings.smtp_security == "ssl":
        connection = smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port or 465,
            timeout=settings.smtp_timeout_seconds,
            context=tls_context,
        )
    else:
        connection = smtplib.SMTP(
            settings.smtp_host,
            settings.smtp_port or 587,
            timeout=settings.smtp_timeout_seconds,
        )

    with closing(connection):
        if settings.smtp_security == "starttls":
            connection.starttls(context=tls_context)
        if settings.smtp_username:
            connection.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        connection.send_message(message)
        # An accepted message should not be retried if the server closes before QUIT.
        with suppress(OSError):
            connection.quit()


async def send_alert_email(settings: AlertSettings, subject: str, body: str) -> bool:
    for attempt, delay in enumerate((0, 1, 2), start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            await asyncio.to_thread(_send_smtp, settings, subject, body)
        except OSError as exc:
            logger.warning(
                "Alert email delivery failed on attempt %d/3 (%s)",
                attempt,
                type(exc).__name__,
            )
        else:
            return True
    logger.error("Alert email could not be delivered after three attempts")
    return False
