"""Portable complete-batch staging and validation for remote workers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .catalog import atomic_write
from .jobs import ApprovedJob, load_job, write_job
from .manifest import DiscoveryProvenance, sha256_text

BATCH_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class BatchJob:
    job_id: str
    job_sha256: str
    discovery: DiscoveryProvenance
    paid_retry_attempt: int = 0


@dataclass(frozen=True, slots=True)
class BatchManifest:
    schema_version: int
    batch_id: str
    jobs: tuple[BatchJob, ...]


@dataclass(frozen=True, slots=True)
class StagedJob:
    job: ApprovedJob
    source_path: Path
    discovery: DiscoveryProvenance
    card_prompt: str | None
    paid_retry_attempt: int = 0


@dataclass(frozen=True, slots=True)
class ValidatedStagedJob:
    entry: BatchJob
    job: ApprovedJob
    job_path: Path
    document_path: Path
    prompt_path: Path | None


def object_path(root: Path, sha256: str) -> Path:
    return root / "objects" / sha256


def job_path(root: Path, job_id: str) -> Path:
    return root / "jobs" / job_id / "job.json"


def manifest_path(root: Path) -> Path:
    return root / "batch.json"


def _hash(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"batch {name} must be a lowercase SHA-256")
    return value


def _string(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"batch {name} must be a nonempty string")
    return value


def _integer(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"batch {name} must be a nonnegative integer")
    return value


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"batch {name} must be an object")
    return value


def _check_keys(data: dict[str, Any], allowed: set[str], name: str) -> None:
    unexpected = sorted(set(data) - allowed)
    if unexpected:
        raise ValueError(f"batch {name} has unexpected field {unexpected[0]}")


def _discovery_payload(discovery: DiscoveryProvenance) -> dict[str, object]:
    return {
        "attachment_version": discovery.attachment_version,
        "item_version": discovery.item_version,
        "server_id": discovery.server_id,
    }


def _entry_payload(entry: BatchJob) -> dict[str, object]:
    return {
        "discovery": _discovery_payload(entry.discovery),
        "job_id": entry.job_id,
        "job_sha256": entry.job_sha256,
        "paid_retry_attempt": entry.paid_retry_attempt,
    }


def _payload(batch: BatchManifest, *, include_id: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "jobs": [_entry_payload(entry) for entry in batch.jobs],
        "schema_version": batch.schema_version,
    }
    if include_id:
        payload["batch_id"] = batch.batch_id
    return payload


def _canonical_bytes(batch: BatchManifest) -> bytes:
    return json.dumps(
        _payload(batch, include_id=False),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


def batch_id(batch: BatchManifest) -> str:
    return f"batch-{hashlib.sha256(_canonical_bytes(batch)).hexdigest()[:24]}"


def finalize_batch(batch: BatchManifest) -> BatchManifest:
    candidate = replace(batch, batch_id="")
    finalized = replace(candidate, batch_id=batch_id(candidate))
    validate_batch(finalized)
    return finalized


def validate_batch(batch: BatchManifest) -> None:
    if (
        type(batch.schema_version) is not int
        or batch.schema_version != BATCH_SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported batch schema {batch.schema_version}")
    if batch.batch_id != batch_id(replace(batch, batch_id="")):
        raise ValueError("batch identifier does not match its contents")
    if not batch.jobs:
        raise ValueError("batch must contain at least one job")
    identifiers = [entry.job_id for entry in batch.jobs]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("batch contains duplicate jobs")
    for entry in batch.jobs:
        if (
            len(entry.job_id) != 28
            or not entry.job_id.startswith("job-")
            or any(
                character not in "0123456789abcdef" for character in entry.job_id[4:]
            )
        ):
            raise ValueError("batch job identifier is invalid")
        _hash(entry.job_sha256, "job_sha256")
        _integer(entry.paid_retry_attempt, "paid_retry_attempt")
        discovery = entry.discovery
        _string(discovery.server_id, "discovery.server_id", optional=True)
        for name, value in (
            ("item_version", discovery.item_version),
            ("attachment_version", discovery.attachment_version),
        ):
            if value is not None:
                _integer(value, f"discovery.{name}")


def batch_bytes(batch: BatchManifest) -> bytes:
    validate_batch(batch)
    return (
        json.dumps(
            _payload(batch, include_id=True),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode()
        + b"\n"
    )


def write_batch(path: Path, batch: BatchManifest) -> None:
    data = batch_bytes(batch)
    if path.is_file() and path.read_bytes() == data:
        return
    atomic_write(path, data)


def load_batch(path: Path) -> BatchManifest:
    try:
        root = _mapping(json.loads(path.read_text(encoding="utf-8")), "root")
        _check_keys(root, {"batch_id", "jobs", "schema_version"}, "root")
        jobs_value = root.get("jobs")
        if not isinstance(jobs_value, list):
            raise ValueError("batch jobs must be an array")
        entries = []
        for index, value in enumerate(jobs_value):
            entry = _mapping(value, f"jobs[{index}]")
            _check_keys(
                entry,
                {"discovery", "job_id", "job_sha256", "paid_retry_attempt"},
                f"jobs[{index}]",
            )
            discovery = _mapping(entry.get("discovery"), f"jobs[{index}].discovery")
            _check_keys(
                discovery,
                {"attachment_version", "item_version", "server_id"},
                f"jobs[{index}].discovery",
            )
            entries.append(
                BatchJob(
                    job_id=_string(entry.get("job_id"), "job_id") or "",
                    job_sha256=_hash(entry.get("job_sha256"), "job_sha256"),
                    discovery=DiscoveryProvenance(
                        server_id=_string(
                            discovery.get("server_id"),
                            "discovery.server_id",
                            optional=True,
                        ),
                        item_version=(
                            _integer(
                                discovery["item_version"], "discovery.item_version"
                            )
                            if discovery.get("item_version") is not None
                            else None
                        ),
                        attachment_version=(
                            _integer(
                                discovery["attachment_version"],
                                "discovery.attachment_version",
                            )
                            if discovery.get("attachment_version") is not None
                            else None
                        ),
                    ),
                    paid_retry_attempt=_integer(
                        entry.get("paid_retry_attempt", 0), "paid_retry_attempt"
                    ),
                )
            )
        batch = BatchManifest(
            schema_version=_integer(root.get("schema_version"), "schema_version"),
            batch_id=_string(root.get("batch_id"), "batch_id") or "",
            jobs=tuple(entries),
        )
        validate_batch(batch)
        return batch
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load batch {path}: {exc}") from exc


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _copy_document(source: Path, destination: Path, job: ApprovedJob) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as input_file, destination.open("xb") as output_file:
        while chunk := input_file.read(1024 * 1024):
            output_file.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    if size != job.document.size or digest.hexdigest() != job.document.sha256:
        destination.unlink(missing_ok=True)
        raise ValueError(f"source bytes do not match approved job {job.job_id}")


def stage_batch(destination: Path, submissions: tuple[StagedJob, ...]) -> BatchManifest:
    """Build one complete portable batch directory and publish it atomically."""
    if not submissions:
        raise ValueError("cannot stage an empty batch")
    if destination.exists():
        raise FileExistsError(
            f"batch staging destination already exists: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix=".paper-extract-batch-", dir=destination.parent)
    )
    try:
        entries = []
        seen: set[str] = set()
        for submission in submissions:
            job = submission.job
            if job.job_id in seen:
                raise ValueError(f"duplicate staged job {job.job_id}")
            seen.add(job.job_id)
            approved_job_path = job_path(temporary, job.job_id)
            write_job(approved_job_path, job)
            job_sha256, _ = _sha256_file(approved_job_path)

            document = object_path(temporary, job.document.sha256)
            if not document.exists():
                _copy_document(submission.source_path, document, job)

            needs_prompt = "card" in job.requested_stages
            if needs_prompt:
                if job.card is None or submission.card_prompt is None:
                    raise ValueError(
                        f"staged card job {job.job_id} has no prompt snapshot"
                    )
                if sha256_text(submission.card_prompt) != job.card.prompt_sha256:
                    raise ValueError(
                        f"prompt snapshot does not match approved job {job.job_id}"
                    )
                prompt = object_path(temporary, job.card.prompt_sha256)
                if not prompt.exists():
                    atomic_write(prompt, submission.card_prompt.encode())
            elif submission.card_prompt is not None:
                raise ValueError(f"staged job {job.job_id} does not request a card")

            entries.append(
                BatchJob(
                    job_id=job.job_id,
                    job_sha256=job_sha256,
                    discovery=submission.discovery,
                    paid_retry_attempt=submission.paid_retry_attempt,
                )
            )

        batch = finalize_batch(BatchManifest(BATCH_SCHEMA_VERSION, "", tuple(entries)))
        write_batch(manifest_path(temporary), batch)
        validate_staged_batch(temporary)
        os.replace(temporary, destination)
        return batch
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def validate_staged_batch(
    root: Path,
) -> tuple[BatchManifest, tuple[ValidatedStagedJob, ...]]:
    """Validate every job and required input before a worker accepts any of them."""
    batch = load_batch(manifest_path(root))
    validated = []
    for entry in batch.jobs:
        approved_job_path = job_path(root, entry.job_id)
        actual_job_hash, _ = _sha256_file(approved_job_path)
        if actual_job_hash != entry.job_sha256:
            raise ValueError(f"staged job file hash mismatch for {entry.job_id}")
        job = load_job(approved_job_path)
        if job.job_id != entry.job_id:
            raise ValueError(f"staged job identifier mismatch for {entry.job_id}")

        document = object_path(root, job.document.sha256)
        document_hash, document_size = _sha256_file(document)
        if document_hash != job.document.sha256 or document_size != job.document.size:
            raise ValueError(f"staged document mismatch for {entry.job_id}")

        prompt = None
        if "card" in job.requested_stages:
            assert job.card is not None
            prompt = object_path(root, job.card.prompt_sha256)
            prompt_hash, _ = _sha256_file(prompt)
            if prompt_hash != job.card.prompt_sha256:
                raise ValueError(f"staged prompt mismatch for {entry.job_id}")
        validated.append(
            ValidatedStagedJob(entry, job, approved_job_path, document, prompt)
        )
    return batch, tuple(validated)
