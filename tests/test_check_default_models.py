from datetime import date
from http.client import IncompleteRead
from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

import check_default_models as monitor


TODAY = date(2026, 12, 15)
CARD = "google/gemini-2.5-flash"
CLEANUP = "provider/cleanup"
MODELS = {"Card generation": CARD, "Conversion cleanup": CLEANUP}


def run_check(monkeypatch, capsys, response: bytes | Exception) -> tuple[int, str]:
    def fetch(url, *, timeout):
        if isinstance(response, Exception):
            raise response
        return BytesIO(response)

    monkeypatch.setattr(monitor, "urlopen", fetch)
    result = monitor.check(MODELS, TODAY)
    return result, capsys.readouterr().out


@pytest.mark.parametrize(
    ("expiration", "exit_code", "reason"),
    [
        (None, 0, "no retirement announced"),
        ("2027-01-15", 0, "expires on 2027-01-15"),
        ("2027-01-14", 1, "expires on 2027-01-14, within 30 days"),
        ("2026-12-16", 1, "expires on 2026-12-16, within 30 days"),
        ("2026-12-15", 1, "expires today"),
        ("2026-12-14", 1, "expired on 2026-12-14"),
    ],
)
def test_retirement_window(monkeypatch, capsys, expiration, exit_code, reason):
    rows = [
        {"id": CLEANUP, "expiration_date": None},
        {"id": CARD, "expiration_date": expiration},
    ]
    code, output = run_check(monkeypatch, capsys, json.dumps({"data": rows}).encode())

    assert code == exit_code
    card, cleanup = output.splitlines()
    assert "Card generation" in card and f"https://openrouter.ai/{CARD}" in card
    assert reason in card
    assert "Conversion cleanup" in cleanup
    assert f"https://openrouter.ai/{CLEANUP}" in cleanup
    assert "OK, no retirement announced" in cleanup


@pytest.mark.parametrize("missing", [CARD, CLEANUP])
def test_variant_does_not_replace_an_exact_id(monkeypatch, capsys, missing):
    rows = [
        {"id": model + "-image" if model == missing else model, "expiration_date": None}
        for model in MODELS.values()
    ]
    code, output = run_check(monkeypatch, capsys, json.dumps({"data": rows}).encode())

    assert code == 1
    failed = next(line for line in output.splitlines() if "FAILED" in line)
    assert missing in failed and "not listed for chat completions" in failed
    assert "OK, no retirement announced" in output


@pytest.mark.parametrize(
    "metadata", [{}, {"expiration_date": "2027-02-30"}, {"expiration_date": 0}]
)
def test_unreadable_date_does_not_hide_other_model(monkeypatch, capsys, metadata):
    rows = [{"id": CARD, **metadata}, {"id": CLEANUP, "expiration_date": "2026-12-15"}]
    code, output = run_check(monkeypatch, capsys, json.dumps({"data": rows}).encode())

    assert code == 1
    assert "missing or invalid expiration_date" in output
    assert "expires today" in output


@pytest.mark.parametrize(
    "response",
    [
        HTTPError(monitor.CATALOG_URL, 503, "Service Unavailable", {}, None),
        TimeoutError("timed out"),
        IncompleteRead(b"partial"),
        b"not JSON",
        b'{"error":"unavailable"}',
        b'{"data":[]}',
        b'{"data":[{"name":"no id"}]}',
        b'{"data":[{"id":"dup"},{"id":"dup"}]}',
    ],
)
def test_failed_read_is_not_a_retirement(monkeypatch, capsys, response):
    code, output = run_check(monkeypatch, capsys, response)

    assert code == 1
    assert "Could not read" in output
    for model in MODELS.values():
        assert any(
            model in line and "not checked" in line for line in output.splitlines()
        )
    assert "not listed" not in output
    assert "expired" not in output
