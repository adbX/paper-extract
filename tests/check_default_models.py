#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Check the shipped defaults against OpenRouter's public chat catalog."""

from datetime import UTC, date, datetime
from http.client import HTTPException
import json
from pathlib import Path
from runpy import run_path
from urllib.request import urlopen


CATALOG_URL = "https://openrouter.ai/api/v1/models?endpoints=/api/v1/chat/completions"
WARNING_DAYS = 30


def read_catalog() -> dict[str, dict]:
    with urlopen(CATALOG_URL, timeout=30) as response:
        payload = json.load(response)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty model list")

    catalog = {}
    for row in rows:
        model = row.get("id") if isinstance(row, dict) else None
        if not isinstance(model, str) or not model or model in catalog:
            raise ValueError("expected a unique ID for each model")
        catalog[model] = row
    return catalog


def model_status(row: dict | None, today: date) -> tuple[bool, str]:
    if row is None:
        return False, "not listed for chat completions"
    try:
        expiration = row["expiration_date"]
        if expiration is None:
            return True, "no retirement announced"
        expires = date.fromisoformat(expiration)
    except (KeyError, TypeError, ValueError):
        return False, "missing or invalid expiration_date in the catalog"

    days = (expires - today).days
    if days < 0:
        return False, f"expired on {expires}"
    if days == 0:
        return False, f"expires today ({expires})"
    if days <= WARNING_DAYS:
        return False, f"expires on {expires}, within {WARNING_DAYS} days"
    return True, f"expires on {expires}"


def check(models: dict[str, str], today: date) -> int:
    try:
        catalog = read_catalog()
    except (OSError, HTTPException, ValueError) as exc:
        print(f"Could not read the [OpenRouter chat catalog]({CATALOG_URL}): {exc}\n")
        catalog = None

    failed = False
    for role, model in models.items():
        if catalog is None:
            ok, reason = False, "not checked"
        else:
            ok, reason = model_status(catalog.get(model), today)
        status = "OK" if ok else "FAILED"
        link = f"[{model}](https://openrouter.ai/{model})"
        print(f"- **{role}**: {link}: {status}, {reason}.")
        if not ok:
            failed = True
    return int(failed)


if __name__ == "__main__":
    # Load the standard-library-only config without importing the CLI or installing it.
    root = Path(__file__).resolve().parents[1]
    config = run_path(str(root / "src/paper_extract/config.py"))
    defaults = {
        "Card generation": config["DEFAULT_MODEL"],
        "Conversion cleanup": config["DEFAULT_CONVERT_MODEL"],
    }
    raise SystemExit(check(defaults, datetime.now(UTC).date()))
