"""Portable, content-addressed specifications for approved paper work."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from .catalog import Bibliography, atomic_write
from .manifest import (
    ContentFingerprint,
    SourceIdentity,
    bibliography_dict,
    load_bibliography,
)

JOB_SCHEMA_VERSION = 1
JobStage = Literal["conversion", "card", "results"]
_STAGES = {"conversion", "card", "results"}
_STAGE_ORDER: tuple[JobStage, ...] = ("conversion", "card", "results")


@dataclass(frozen=True, slots=True)
class ConversionRecipe:
    settings: tuple[tuple[str, str | int | bool | None], ...]
    marker_version: str | None
    paper_extract_version: str | None


@dataclass(frozen=True, slots=True)
class CardRecipe:
    model: str
    prompt_sha256: str
    request_settings: tuple[tuple[str, str | int | bool | None], ...]
    max_retries: int


@dataclass(frozen=True, slots=True)
class ApprovedJob:
    schema_version: int
    job_id: str
    source: SourceIdentity
    slug: str
    bibliography: Bibliography
    attachment_key: str | None
    document: ContentFingerprint
    requested_stages: tuple[JobStage, ...]
    conversion: ConversionRecipe
    card: CardRecipe | None


def _settings(
    value: dict[str, object], name: str
) -> tuple[tuple[str, str | int | bool | None], ...]:
    allowed = (str, int, bool)
    if any(
        not isinstance(key, str)
        or not key
        or (item is not None and not isinstance(item, allowed))
        for key, item in value.items()
    ):
        raise ValueError(f"approved job {name} is invalid")
    return tuple(sorted(value.items()))


def _string(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"approved job {name} must be a nonempty string")
    return value


def _hash(value: object, name: str) -> str:
    result = _string(value, name)
    assert result is not None
    if len(result) != 64 or any(
        character not in "0123456789abcdef" for character in result
    ):
        raise ValueError(f"approved job {name} must be a lowercase SHA-256")
    return result


def _integer(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"approved job {name} must be a nonnegative integer")
    return value


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"approved job {name} must be an object")
    return value


def _check_keys(data: dict[str, Any], allowed: set[str], name: str) -> None:
    unexpected = sorted(set(data) - allowed)
    if unexpected:
        raise ValueError(f"approved job {name} has unexpected field {unexpected[0]}")


def _source_dict(source: SourceIdentity) -> dict[str, object]:
    return {
        "canonical_id": source.canonical_id,
        "item_key": source.item_key,
        "item_type": source.item_type,
        "kind": source.kind,
        "library_id": source.library_id,
        "library_type": source.library_type,
    }


def _payload(job: ApprovedJob, *, include_id: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "attachment_key": job.attachment_key,
        "bibliography": bibliography_dict(job.bibliography),
        "card": (
            {
                "model": job.card.model,
                "prompt_sha256": job.card.prompt_sha256,
                "max_retries": job.card.max_retries,
                "request_settings": dict(job.card.request_settings),
            }
            if job.card
            else None
        ),
        "conversion": {
            "marker_version": job.conversion.marker_version,
            "paper_extract_version": job.conversion.paper_extract_version,
            "settings": dict(job.conversion.settings),
        },
        "document": {
            "md5": job.document.md5,
            "sha256": job.document.sha256,
            "size": job.document.size,
        },
        "requested_stages": list(job.requested_stages),
        "schema_version": job.schema_version,
        "slug": job.slug,
        "source": _source_dict(job.source),
    }
    if include_id:
        payload["job_id"] = job.job_id
    return payload


def _canonical_bytes(job: ApprovedJob) -> bytes:
    return json.dumps(
        _payload(job, include_id=False),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


def job_id(job: ApprovedJob) -> str:
    return f"job-{hashlib.sha256(_canonical_bytes(job)).hexdigest()[:24]}"


def finalize_job(job: ApprovedJob) -> ApprovedJob:
    candidate = replace(job, job_id="")
    finalized = replace(candidate, job_id=job_id(candidate))
    validate_job(finalized)
    return finalized


def validate_job(job: ApprovedJob) -> None:
    if type(job.schema_version) is not int or job.schema_version != JOB_SCHEMA_VERSION:
        raise ValueError(f"unsupported approved job schema {job.schema_version}")
    expected_id = job_id(replace(job, job_id=""))
    if job.job_id != expected_id:
        raise ValueError("approved job identifier does not match its contents")
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", job.slug) is None:
        raise ValueError("approved job slug is invalid")
    if job.source.kind not in {"manual", "zotero"}:
        raise ValueError("approved job source kind is invalid")
    if job.source.kind == "zotero" and (
        job.source.library_type is None
        or job.source.library_id is None
        or job.source.item_key is None
        or job.attachment_key is None
    ):
        raise ValueError("approved job Zotero identity is incomplete")
    if job.source.kind == "zotero":
        expected_identity = (
            f"zotero:{job.source.library_type}:"
            f"{job.source.library_id}:{job.source.item_key}"
        )
        if job.source.canonical_id != expected_identity:
            raise ValueError("approved job Zotero canonical identity is inconsistent")
    if job.bibliography.citation_key is None and job.source.kind == "zotero":
        raise ValueError("approved Zotero job requires a citation key")
    _hash(job.document.sha256, "document.sha256")
    if job.document.size <= 0:
        raise ValueError("approved job document size must be positive")
    if job.document.md5 is not None and (
        len(job.document.md5) != 32
        or any(character not in "0123456789abcdef" for character in job.document.md5)
    ):
        raise ValueError("approved job document.md5 must be a lowercase MD5")
    if not job.requested_stages or len(job.requested_stages) != len(
        set(job.requested_stages)
    ):
        raise ValueError("approved job requested stages are invalid")
    if any(stage not in _STAGES for stage in job.requested_stages):
        raise ValueError("approved job requested stage is invalid")
    expected_stages = tuple(
        stage for stage in _STAGE_ORDER if stage in job.requested_stages
    )
    if job.requested_stages != expected_stages:
        raise ValueError("approved job requested stages are out of order")
    _settings(dict(job.conversion.settings), "conversion.settings")
    if "card" in job.requested_stages and job.card is None:
        raise ValueError("approved card stage requires a card recipe")
    if job.card is not None:
        _string(job.card.model, "card.model")
        _hash(job.card.prompt_sha256, "card.prompt_sha256")
        if job.card.max_retries != 0:
            raise ValueError("approved card max_retries must be zero")
        _settings(dict(job.card.request_settings), "card.request_settings")


def write_job(path: Path, job: ApprovedJob) -> None:
    validate_job(job)
    data = (
        json.dumps(
            _payload(job, include_id=True), ensure_ascii=False, indent=2, sort_keys=True
        ).encode()
        + b"\n"
    )
    if path.is_file() and path.read_bytes() == data:
        return
    atomic_write(path, data)


def load_job(path: Path) -> ApprovedJob:
    try:
        root = _mapping(json.loads(path.read_text(encoding="utf-8")), "root")
        _check_keys(
            root,
            {
                "attachment_key",
                "bibliography",
                "card",
                "conversion",
                "document",
                "job_id",
                "requested_stages",
                "schema_version",
                "slug",
                "source",
            },
            "root",
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load approved job {path}: {exc}") from exc
    try:
        source_data = _mapping(root["source"], "source")
        document = _mapping(root["document"], "document")
        conversion = _mapping(root["conversion"], "conversion")
        _check_keys(
            source_data,
            {
                "canonical_id",
                "item_key",
                "item_type",
                "kind",
                "library_id",
                "library_type",
            },
            "source",
        )
        _check_keys(document, {"md5", "sha256", "size"}, "document")
        _check_keys(
            conversion,
            {"marker_version", "paper_extract_version", "settings"},
            "conversion",
        )
        card_value = root.get("card")
        card = None
        if card_value is not None:
            card_data = _mapping(card_value, "card")
            _check_keys(
                card_data,
                {"max_retries", "model", "prompt_sha256", "request_settings"},
                "card",
            )
            card = CardRecipe(
                model=_string(card_data.get("model"), "card.model") or "",
                prompt_sha256=_hash(
                    card_data.get("prompt_sha256"), "card.prompt_sha256"
                ),
                request_settings=_settings(
                    _mapping(
                        card_data.get("request_settings", {}), "card.request_settings"
                    ),
                    "card.request_settings",
                ),
                max_retries=_integer(card_data.get("max_retries"), "card.max_retries"),
            )
        stages_value = root.get("requested_stages")
        if not isinstance(stages_value, list):
            raise ValueError("approved job requested_stages must be an array")
        sha256 = _hash(document.get("sha256"), "document.sha256")
        size = _integer(document.get("size"), "document.size")
        kind = _string(source_data.get("kind"), "source.kind")
        job = ApprovedJob(
            schema_version=_integer(root.get("schema_version"), "schema_version"),
            job_id=_string(root.get("job_id"), "job_id") or "",
            source=SourceIdentity(
                kind=kind,  # type: ignore[arg-type]
                canonical_id=_string(
                    source_data.get("canonical_id"), "source.canonical_id"
                )
                or "",
                library_type=_string(
                    source_data.get("library_type"),
                    "source.library_type",
                    optional=True,
                ),
                library_id=(
                    _integer(source_data["library_id"], "source.library_id")
                    if source_data.get("library_id") is not None
                    else None
                ),
                item_key=_string(
                    source_data.get("item_key"), "source.item_key", optional=True
                ),
                item_type=_string(
                    source_data.get("item_type"), "source.item_type", optional=True
                ),
            ),
            slug=_string(root.get("slug"), "slug") or "",
            bibliography=load_bibliography(root["bibliography"]),
            attachment_key=_string(
                root.get("attachment_key"), "attachment_key", optional=True
            ),
            document=ContentFingerprint(
                sha256=sha256,
                size=size,
                md5=_string(document.get("md5"), "document.md5", optional=True),
            ),
            requested_stages=tuple(stages_value),  # type: ignore[arg-type]
            conversion=ConversionRecipe(
                settings=_settings(
                    _mapping(conversion.get("settings", {}), "conversion.settings"),
                    "conversion.settings",
                ),
                marker_version=_string(
                    conversion.get("marker_version"),
                    "conversion.marker_version",
                    optional=True,
                ),
                paper_extract_version=_string(
                    conversion.get("paper_extract_version"),
                    "conversion.paper_extract_version",
                    optional=True,
                ),
            ),
            card=card,
        )
        validate_job(job)
        return job
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("approved job"):
            raise
        raise ValueError(f"approved job {path} is invalid") from exc
