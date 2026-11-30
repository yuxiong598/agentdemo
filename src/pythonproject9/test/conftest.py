import pytest

import pythonproject9.main as main
from pythonproject9.config import AlertSettings, DiagnosisSettings, KnowledgeSettings, LLMSettings


@pytest.fixture(autouse=True)
def isolate_application_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "LLMSettings", lambda: LLMSettings(_env_file=None, api_key=""))
    monkeypatch.setattr(main, "AlertSettings", lambda: AlertSettings(
        _env_file=None, enabled=False, db_path=tmp_path / "opsagent.sqlite3",
    ))
    monkeypatch.setattr(main, "DiagnosisSettings", lambda: DiagnosisSettings(_env_file=None))
    monkeypatch.setattr(main, "KnowledgeSettings", lambda: KnowledgeSettings(_env_file=None, enabled=False))
