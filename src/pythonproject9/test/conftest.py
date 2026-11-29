import pytest

import pythonproject9.main as main
from pythonproject9.config import AlertSettings, LLMSettings


@pytest.fixture(autouse=True)
def isolate_application_settings(monkeypatch):
    monkeypatch.setattr(main, "LLMSettings", lambda: LLMSettings(_env_file=None, api_key=""))
    monkeypatch.setattr(main, "AlertSettings", lambda: AlertSettings(_env_file=None, enabled=False))
