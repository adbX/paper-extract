import pytest


@pytest.fixture(autouse=True)
def isolate_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAPER_EXTRACT_CONFIG", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
