import asyncio
import smtplib
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from pythonproject9.config import AlertSettings
from pythonproject9.service import alert_email


def email_settings(**overrides):
    values = {
        "enabled": True,
        "smtp_host": "smtp.example.test",
        "smtp_username": "smtp-user",
        "smtp_password": "test-password",
        "email_from": "monitor@example.test",
        "email_to": "operator@example.test",
    }
    return AlertSettings(_env_file=None, **(values | overrides))


@pytest.mark.parametrize(("security", "port", "effective_port"), [
    ("ssl", None, 465), ("starttls", None, 587), ("ssl", 2465, 2465),
])
def test_email_uses_tls_before_authenticating(monkeypatch, security, port, effective_port):
    settings = email_settings(smtp_security=security, smtp_port=port)
    connection = Mock()
    smtp = Mock(return_value=connection)
    smtp_ssl = Mock(return_value=connection)
    monkeypatch.setattr(alert_email.smtplib, "SMTP", smtp)
    monkeypatch.setattr(alert_email.smtplib, "SMTP_SSL", smtp_ssl)
    connection.quit.side_effect = smtplib.SMTPServerDisconnected("Already closed")

    alert_email._send_smtp(settings, "内存告警", "内存使用率 93%")

    constructor = smtp_ssl if security == "ssl" else smtp
    constructor.assert_called_once()
    assert constructor.call_args.args == ("smtp.example.test", effective_port)
    assert constructor.call_args.kwargs["timeout"] == settings.smtp_timeout_seconds
    if security == "ssl":
        assert constructor.call_args.kwargs["context"].check_hostname
        connection.starttls.assert_not_called()
    else:
        assert connection.starttls.call_args.kwargs["context"].check_hostname
        assert connection.method_calls[0][0] == "starttls"
    connection.login.assert_called_once_with("smtp-user", "test-password")
    connection.send_message.assert_called_once()
    message = connection.send_message.call_args.args[0]
    assert message["From"] == settings.email_from
    assert message["To"] == settings.email_to
    assert message["Subject"] == "内存告警"
    assert message.get_content().strip() == "内存使用率 93%"
    connection.close.assert_called_once()


def test_email_delivery_retries_then_succeeds(monkeypatch):
    send_smtp = Mock(side_effect=[OSError("Temporary error"), None])
    sleep = []

    async def wait(delay):
        sleep.append(delay)

    monkeypatch.setattr(alert_email, "_send_smtp", send_smtp)
    monkeypatch.setattr(alert_email.asyncio, "sleep", wait)

    settings = email_settings()
    assert asyncio.run(alert_email.send_alert_email(settings, "subject", "body")) is True

    assert sleep == [1]
    assert send_smtp.call_count == 2
    send_smtp.assert_called_with(settings, "subject", "body")


def test_failed_email_reports_exhausted_delivery(monkeypatch):
    send_smtp = Mock(side_effect=OSError("SMTP unavailable"))

    async def wait(delay):
        pass

    monkeypatch.setattr(alert_email, "_send_smtp", send_smtp)
    monkeypatch.setattr(alert_email.asyncio, "sleep", wait)

    assert asyncio.run(alert_email.send_alert_email(email_settings(), "subject", "body")) is False
    assert send_smtp.call_count == 3


@pytest.mark.parametrize("overrides", [
    {"smtp_host": ""},
    {"smtp_password": ""},
    {"email_to": ""},
    {"email_to": "operator@"},
    {"email_to": "one@example.test,two@example.test"},
    {"email_to": "operator@example.test\r\nBcc: other@example.test"},
    {"memory_threshold_percent": 85, "memory_recovery_percent": 85},
    {"disk_threshold_percent": 85, "disk_recovery_percent": 85},
    {"cpu_threshold_percent": 85, "cpu_recovery_percent": 85},
    {"process_threshold_mib": 1024, "process_recovery_mib": 1024},
])
def test_invalid_email_alert_configuration_hides_config_values(overrides):
    with pytest.raises(ValidationError) as caught:
        email_settings(**overrides)
    assert "test-password" not in str(caught.value)
