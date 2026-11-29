"""Durable single-worker queue for accepted portable paper batches."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Literal

from . import worker
from .batches import (
    ValidatedStagedJob,
    manifest_path as staged_manifest_path,
    validate_staged_batch,
)
from .catalog import atomic_write
from .convert import ConversionOptions
from .delivery import DeliveryReceipt, delivery_bytes, load_delivery
from .jobs import ApprovedJob, JobStage, load_job
from .manifest import (
    DiscoveryProvenance,
    load_manifest,
    manifest_path,
    verify_artifacts,
)

QUEUE_SCHEMA_VERSION = 2
RECEIPT_SCHEMA_VERSION = 1
WORKER_STATUS_SCHEMA_VERSION = 2
JobState = Literal["queued", "running", "ready", "incomplete", "failed", "uncertain"]
_JOB_STATES = {"queued", "running", "ready", "incomplete", "failed", "uncertain"}


@dataclass(frozen=True, slots=True)
class AcceptanceReceipt:
    schema_version: int
    batch_id: str
    accepted_jobs: int
    accepted_at: str


@dataclass(frozen=True, slots=True)
class RunSummary:
    processed: int
    ready: int
    incomplete: int
    failed: int
    uncertain: int


@dataclass(frozen=True, slots=True)
class _Claim:
    job_id: str
    discovery: DiscoveryProvenance
    paid_retry_attempt: int


@dataclass(slots=True)
class _ExecutionRuntime:
    api_key: str | None
    card_base_url: str
    converter_factory: Callable[[ConversionOptions, str | None], object]
    card_client_factory: Callable[[str, str], object]
    converters: dict[tuple[tuple[str, str | int | bool | None], ...], object] = field(
        default_factory=dict
    )
    card_client: object | None = None

    def converter(self, job: ApprovedJob) -> object:
        settings = job.conversion.settings
        options = _conversion_options(job)
        if settings not in self.converters:
            if options.use_llm and self.api_key is None:
                raise ValueError("approved conversion requires OPENROUTER_API_KEY")
            self.converters[settings] = self.converter_factory(options, self.api_key)
        return self.converters[settings]

    def client(self) -> object | None:
        if self.api_key is None:
            return None
        if self.card_client is None:
            self.card_client = self.card_client_factory(
                self.card_base_url, self.api_key
            )
        return self.card_client


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _workspace_paths(workspace: Path) -> dict[str, Path]:
    return {
        "batches": workspace / "batches",
        "database": workspace / "queue.sqlite3",
        "jobs": workspace / "jobs",
        "lock": workspace / "worker.lock",
        "objects": workspace / "objects",
        "work": workspace / "work",
    }


def _connect(
    workspace: Path, *, create: bool, readonly: bool = False
) -> sqlite3.Connection:
    database = _workspace_paths(workspace)["database"]
    if readonly:
        if not database.is_file():
            raise FileNotFoundError(f"worker queue does not exist: {database}")
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    else:
        if not create and not database.is_file():
            raise FileNotFoundError(f"worker queue does not exist: {database}")
        workspace.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(database, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    if not readonly:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        _initialize(connection)
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    supported = {1, QUEUE_SCHEMA_VERSION} if readonly else {QUEUE_SCHEMA_VERSION}
    if version not in supported:
        connection.close()
        raise ValueError(f"unsupported worker queue schema {version}")
    return connection


def _initialize(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in {0, 1, QUEUE_SCHEMA_VERSION}:
        raise ValueError(f"unsupported worker queue schema {version}")
    if version == QUEUE_SCHEMA_VERSION:
        return
    if version == 0:
        connection.executescript(
            """
            CREATE TABLE batches (
                batch_id TEXT PRIMARY KEY,
                accepted_at TEXT NOT NULL,
                job_count INTEGER NOT NULL CHECK (job_count > 0)
            );
            CREATE TABLE jobs (
                queue_position INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE,
                job_sha256 TEXT NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('queued', 'running', 'ready', 'incomplete', 'failed', 'uncertain')
                ),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                approved_retry_attempt INTEGER NOT NULL DEFAULT 0 CHECK (approved_retry_attempt >= 0),
                active_stage TEXT CHECK (
                    active_stage IS NULL OR active_stage IN ('conversion', 'card', 'results')
                ),
                active_paid INTEGER NOT NULL DEFAULT 0 CHECK (active_paid IN (0, 1)),
                last_error TEXT,
                accepted_at TEXT NOT NULL,
                server_id TEXT,
                item_version INTEGER,
                attachment_version INTEGER
            );
            CREATE TABLE batch_jobs (
                batch_id TEXT NOT NULL REFERENCES batches(batch_id),
                position INTEGER NOT NULL CHECK (position >= 0),
                job_id TEXT NOT NULL REFERENCES jobs(job_id),
                paid_retry_attempt INTEGER NOT NULL CHECK (paid_retry_attempt >= 0),
                PRIMARY KEY (batch_id, position),
                UNIQUE (batch_id, job_id)
            );
            """
        )
    connection.executescript(
        """
        CREATE TABLE deliveries (
            delivery_id TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            job_id TEXT NOT NULL,
            manifest_sha256 TEXT NOT NULL,
            delivered_at TEXT NOT NULL,
            PRIMARY KEY (delivery_id, job_id),
            UNIQUE (batch_id, job_id, manifest_sha256),
            FOREIGN KEY (batch_id, job_id)
                REFERENCES batch_jobs(batch_id, job_id)
        );
        PRAGMA user_version = 2;
        """
    )


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _install_file(
    source: Path,
    destination: Path,
    *,
    expected_sha256: str,
    expected_size: int | None = None,
) -> None:
    if destination.is_file():
        actual_hash, actual_size = _sha256_file(destination)
        if actual_hash != expected_sha256 or (
            expected_size is not None and actual_size != expected_size
        ):
            raise ValueError(f"retained worker content is corrupt: {destination.name}")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    digest = hashlib.sha256()
    size = 0
    try:
        with (
            source.open("rb") as input_file,
            tempfile.NamedTemporaryFile(
                dir=destination.parent,
                prefix=f".paper-extract-{destination.name}.",
                delete=False,
            ) as output_file,
        ):
            temporary = Path(output_file.name)
            while chunk := input_file.read(1024 * 1024):
                output_file.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            output_file.flush()
            os.fsync(output_file.fileno())
        if digest.hexdigest() != expected_sha256 or (
            expected_size is not None and size != expected_size
        ):
            raise ValueError(f"staged worker content changed: {source.name}")
        try:
            os.link(temporary, destination)
        except FileExistsError:
            pass
        temporary.unlink(missing_ok=True)
        temporary = None
        _fsync_directory(destination.parent)
        actual_hash, actual_size = _sha256_file(destination)
        if actual_hash != expected_sha256 or (
            expected_size is not None and actual_size != expected_size
        ):
            raise ValueError(f"retained worker content is corrupt: {destination.name}")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _receipt_bytes(receipt: AcceptanceReceipt) -> bytes:
    return (
        json.dumps(
            {
                "accepted_at": receipt.accepted_at,
                "accepted_jobs": receipt.accepted_jobs,
                "batch_id": receipt.batch_id,
                "schema_version": receipt.schema_version,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode()
        + b"\n"
    )


def receipt_dict(receipt: AcceptanceReceipt) -> dict[str, object]:
    return {
        "accepted_at": receipt.accepted_at,
        "accepted_jobs": receipt.accepted_jobs,
        "batch_id": receipt.batch_id,
        "schema_version": receipt.schema_version,
    }


def _install_batch(
    workspace: Path,
    staged_root: Path,
    batch_id: str,
    validated: tuple[ValidatedStagedJob, ...],
) -> None:
    paths = _workspace_paths(workspace)
    for item in validated:
        _install_file(
            item.document_path,
            paths["objects"] / item.job.document.sha256,
            expected_sha256=item.job.document.sha256,
            expected_size=item.job.document.size,
        )
        if item.prompt_path is not None and item.job.card is not None:
            _install_file(
                item.prompt_path,
                paths["objects"] / item.job.card.prompt_sha256,
                expected_sha256=item.job.card.prompt_sha256,
            )
        _install_file(
            item.job_path,
            paths["jobs"] / item.job.job_id / "job.json",
            expected_sha256=item.entry.job_sha256,
        )
    staged_manifest = staged_manifest_path(staged_root)
    manifest_hash, manifest_size = _sha256_file(staged_manifest)
    _install_file(
        staged_manifest,
        paths["batches"] / batch_id / "batch.json",
        expected_sha256=manifest_hash,
        expected_size=manifest_size,
    )
    for directory in (paths["objects"], paths["jobs"], paths["batches"], workspace):
        _fsync_directory(directory)


def accept_batch(workspace: Path, staged_root: Path) -> AcceptanceReceipt:
    """Durably accept every verified job, or make none of them runnable."""
    batch, validated = validate_staged_batch(staged_root)
    _install_batch(workspace, staged_root, batch.batch_id, validated)
    accepted_at = _now()
    with _connect(workspace, create=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT accepted_at, job_count FROM batches WHERE batch_id = ?",
            (batch.batch_id,),
        ).fetchone()
        if existing is not None:
            if existing["job_count"] != len(batch.jobs):
                raise ValueError("accepted batch job count does not match its manifest")
            accepted_at = existing["accepted_at"]
        else:
            connection.execute(
                "INSERT INTO batches(batch_id, accepted_at, job_count) VALUES (?, ?, ?)",
                (batch.batch_id, accepted_at, len(batch.jobs)),
            )
            for position, item in enumerate(validated):
                entry = item.entry
                discovery = entry.discovery
                prior = connection.execute(
                    "SELECT job_sha256, state, approved_retry_attempt FROM jobs WHERE job_id = ?",
                    (entry.job_id,),
                ).fetchone()
                if prior is None:
                    if entry.paid_retry_attempt != 0:
                        raise ValueError(
                            f"first acceptance for {entry.job_id} cannot be a retry"
                        )
                    connection.execute(
                        """
                        INSERT INTO jobs(
                            job_id, job_sha256, state, approved_retry_attempt, accepted_at,
                            server_id, item_version, attachment_version
                        ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?)
                        """,
                        (
                            entry.job_id,
                            entry.job_sha256,
                            entry.paid_retry_attempt,
                            accepted_at,
                            discovery.server_id,
                            discovery.item_version,
                            discovery.attachment_version,
                        ),
                    )
                else:
                    if prior["job_sha256"] != entry.job_sha256:
                        raise ValueError(
                            f"accepted job payload conflicts for {entry.job_id}"
                        )
                    approved = prior["approved_retry_attempt"]
                    if entry.paid_retry_attempt > approved:
                        if entry.paid_retry_attempt != approved + 1:
                            raise ValueError(
                                f"paid retry attempt for {entry.job_id} must advance by one"
                            )
                        if prior["state"] not in {"failed", "uncertain"}:
                            raise ValueError(
                                f"paid retry for {entry.job_id} requires a failed or uncertain job"
                            )
                        connection.execute(
                            """
                            UPDATE jobs
                            SET approved_retry_attempt = ?, state = 'queued',
                                active_stage = NULL, active_paid = 0, last_error = NULL
                            WHERE job_id = ?
                            """,
                            (entry.paid_retry_attempt, entry.job_id),
                        )
                connection.execute(
                    """
                    INSERT INTO batch_jobs(batch_id, position, job_id, paid_retry_attempt)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        batch.batch_id,
                        position,
                        entry.job_id,
                        entry.paid_retry_attempt,
                    ),
                )
        connection.commit()

    receipt = AcceptanceReceipt(
        RECEIPT_SCHEMA_VERSION, batch.batch_id, len(batch.jobs), accepted_at
    )
    receipt_path = (
        _workspace_paths(workspace)["batches"] / batch.batch_id / "receipt.json"
    )
    atomic_write(receipt_path, _receipt_bytes(receipt))
    _fsync_directory(receipt_path.parent)
    return receipt


def _ready_manifest_hash(workspace: Path, job_id: str) -> str:
    paths = _workspace_paths(workspace)
    job = load_job(paths["jobs"] / job_id / "job.json")
    bundle = paths["work"] / job_id / "bundle"
    path = manifest_path(bundle, job.slug)
    manifest = load_manifest(path)
    if not manifest.status.complete:
        raise ValueError(f"worker bundle for {job_id} is incomplete")
    problems = verify_artifacts(bundle, manifest)
    if problems:
        raise ValueError(f"worker bundle for {job_id} is corrupt: {problems[0]}")
    return _sha256_file(path)[0]


def acknowledge_delivery(workspace: Path, data: bytes) -> DeliveryReceipt:
    """Record coordinator publication without changing retained execution state."""
    receipt = load_delivery(data)
    with _connect(workspace, create=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for item in receipt.jobs:
            row = connection.execute(
                """
                SELECT j.state
                FROM batch_jobs AS bj
                JOIN jobs AS j ON j.job_id = bj.job_id
                WHERE bj.batch_id = ? AND bj.job_id = ?
                """,
                (receipt.batch_id, item.job_id),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"delivery job {item.job_id} is not in batch {receipt.batch_id}"
                )
            if row["state"] != "ready":
                raise ValueError(
                    f"delivery job {item.job_id} is not ready for acknowledgment"
                )
            actual_manifest = _ready_manifest_hash(workspace, item.job_id)
            if actual_manifest != item.manifest_sha256:
                raise ValueError(
                    f"delivery manifest does not match worker bundle {item.job_id}"
                )
            prior = connection.execute(
                """
                SELECT delivery_id, delivered_at
                FROM deliveries
                WHERE batch_id = ? AND job_id = ? AND manifest_sha256 = ?
                """,
                (receipt.batch_id, item.job_id, item.manifest_sha256),
            ).fetchone()
            if prior is not None and (
                prior["delivery_id"] != receipt.delivery_id
                or prior["delivered_at"] != receipt.delivered_at
            ):
                raise ValueError(
                    f"delivery job {item.job_id} was already acknowledged "
                    "with a different receipt"
                )
            if prior is None:
                connection.execute(
                    """
                    INSERT INTO deliveries(
                        delivery_id, batch_id, job_id, manifest_sha256, delivered_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        receipt.delivery_id,
                        receipt.batch_id,
                        item.job_id,
                        item.manifest_sha256,
                        receipt.delivered_at,
                    ),
                )
        connection.commit()
    path = (
        _workspace_paths(workspace)["batches"]
        / receipt.batch_id
        / "deliveries"
        / f"{receipt.delivery_id}.json"
    )
    atomic_write(path, delivery_bytes(receipt))
    _fsync_directory(path.parent)
    return receipt


def _job_rows(connection: sqlite3.Connection, batch_id: str) -> list[dict[str, object]]:
    rows = connection.execute(
        """
        SELECT j.job_id, j.state, j.attempts, j.active_stage, j.active_paid,
               j.last_error, bj.position, bj.paid_retry_attempt
        FROM batch_jobs AS bj
        JOIN jobs AS j ON j.job_id = bj.job_id
        WHERE bj.batch_id = ?
        ORDER BY bj.position
        """,
        (batch_id,),
    ).fetchall()
    deliveries: dict[str, sqlite3.Row] = {}
    if connection.execute("PRAGMA user_version").fetchone()[0] >= 2:
        deliveries = {
            row["job_id"]: row
            for row in connection.execute(
                """
                SELECT job_id, delivery_id, delivered_at, manifest_sha256
                FROM deliveries
                WHERE batch_id = ?
                ORDER BY delivered_at, delivery_id
                """,
                (batch_id,),
            ).fetchall()
        }
    return [
        {
            "active_paid": bool(row["active_paid"]),
            "active_stage": row["active_stage"],
            "attempts": row["attempts"],
            "delivered": row["job_id"] in deliveries,
            "delivered_at": (
                deliveries[row["job_id"]]["delivered_at"]
                if row["job_id"] in deliveries
                else None
            ),
            "delivery_id": (
                deliveries[row["job_id"]]["delivery_id"]
                if row["job_id"] in deliveries
                else None
            ),
            "error": row["last_error"],
            "job_id": row["job_id"],
            "manifest_sha256": (
                deliveries[row["job_id"]]["manifest_sha256"]
                if row["job_id"] in deliveries
                else None
            ),
            "paid_retry_attempt": row["paid_retry_attempt"],
            "state": row["state"],
        }
        for row in rows
    ]


def inspect_workspace(
    workspace: Path, batch_id: str | None = None
) -> dict[str, object]:
    """Read queue state without creating or mutating the worker workspace."""
    with _connect(workspace, create=False, readonly=True) as connection:
        if batch_id is not None:
            rows = connection.execute(
                "SELECT batch_id, accepted_at, job_count FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT batch_id, accepted_at, job_count FROM batches ORDER BY accepted_at, batch_id"
            ).fetchall()
        batches = []
        for row in rows:
            jobs = _job_rows(connection, row["batch_id"])
            counts = {state: 0 for state in sorted(_JOB_STATES)}
            for job in jobs:
                counts[str(job["state"])] += 1
            batches.append(
                {
                    "accepted_at": row["accepted_at"],
                    "batch_id": row["batch_id"],
                    "counts": counts,
                    "delivered_count": sum(bool(job["delivered"]) for job in jobs),
                    "job_count": row["job_count"],
                    "jobs": jobs,
                }
            )
        if batch_id is not None and not batches:
            raise KeyError(f"unknown batch {batch_id}")
        return {"batches": batches, "schema_version": WORKER_STATUS_SCHEMA_VERSION}


def inspect_json(workspace: Path, batch_id: str | None = None) -> str:
    return (
        json.dumps(
            inspect_workspace(workspace, batch_id),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )


@contextmanager
def _runner_lock(workspace: Path):
    paths = _workspace_paths(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    with paths["lock"].open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "another worker process already owns this workspace"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _safe_error(exc: BaseException, workspace: Path) -> str:
    message = str(exc) or type(exc).__name__
    for value in {str(workspace), str(workspace.absolute())}:
        message = message.replace(value, "<workspace>")
    return f"{type(exc).__name__}: {message}".replace("\n", " ")


def _load_progress(
    workspace: Path, job: ApprovedJob
) -> worker.CheckpointProgress | None:
    checkpoints = worker.list_checkpoints(_workspace_paths(workspace)["work"])
    return worker.find_checkpoint(
        checkpoints,
        canonical_id=job.source.canonical_id,
        document_sha256=job.document.sha256,
    )


def _paid_checkpoint_exists(
    workspace: Path, job: ApprovedJob, stage: str | None
) -> bool:
    progress = _load_progress(workspace, job)
    if stage == "conversion":
        return bool(
            progress is not None
            and progress.manifest is not None
            and progress.manifest.status.converted
        )
    if stage == "card":
        return worker.card_response_state(progress, job.card) != "none"
    return False


def _recover_interrupted(workspace: Path) -> None:
    paths = _workspace_paths(workspace)
    with _connect(workspace, create=True) as connection:
        rows = connection.execute(
            "SELECT job_id, active_stage, active_paid FROM jobs WHERE state = 'running'"
        ).fetchall()
        for row in rows:
            state: JobState = "queued"
            error = None
            try:
                job = load_job(paths["jobs"] / row["job_id"] / "job.json")
                if row["active_paid"] and not _paid_checkpoint_exists(
                    workspace, job, row["active_stage"]
                ):
                    state = "uncertain"
                    error = (
                        f"worker stopped during paid {row['active_stage'] or 'operation'}; "
                        "fresh retry approval required"
                    )
            except Exception as exc:  # noqa: BLE001 - preserve other runnable jobs
                state = "failed"
                error = _safe_error(exc, workspace)
            connection.execute(
                """
                UPDATE jobs
                SET state = ?, active_stage = NULL, active_paid = 0, last_error = ?
                WHERE job_id = ?
                """,
                (state, error, row["job_id"]),
            )
        connection.commit()


def _claim_next(workspace: Path) -> _Claim | None:
    with _connect(workspace, create=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT job_id, approved_retry_attempt, server_id, item_version,
                   attachment_version
            FROM jobs
            WHERE state = 'queued'
            ORDER BY queue_position
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            connection.commit()
            return None
        changed = connection.execute(
            """
            UPDATE jobs
            SET state = 'running', attempts = attempts + 1,
                active_stage = NULL, active_paid = 0, last_error = NULL
            WHERE job_id = ? AND state = 'queued'
            """,
            (row["job_id"],),
        ).rowcount
        if changed != 1:
            connection.rollback()
            return None
        connection.commit()
        return _Claim(
            job_id=row["job_id"],
            discovery=DiscoveryProvenance(
                server_id=row["server_id"],
                item_version=row["item_version"],
                attachment_version=row["attachment_version"],
            ),
            paid_retry_attempt=row["approved_retry_attempt"],
        )


def _record_stage(
    workspace: Path,
    job_id: str,
    event: worker.StageEvent,
    stage: JobStage,
    paid: bool,
) -> None:
    with _connect(workspace, create=True) as connection:
        if event == "started":
            connection.execute(
                "UPDATE jobs SET active_stage = ?, active_paid = ? WHERE job_id = ? AND state = 'running'",
                (stage, paid, job_id),
            )
        elif event == "paid-request-started":
            connection.execute(
                "UPDATE jobs SET active_stage = ?, active_paid = 1 WHERE job_id = ? AND state = 'running'",
                (stage, job_id),
            )
        elif event == "paid-response-saved":
            connection.execute(
                "UPDATE jobs SET active_paid = 0 WHERE job_id = ? AND state = 'running'",
                (job_id,),
            )
        elif event == "checkpointed":
            connection.execute(
                "UPDATE jobs SET active_stage = NULL, active_paid = 0 WHERE job_id = ? AND state = 'running'",
                (job_id,),
            )
        connection.commit()


def _finish_job(
    workspace: Path, job_id: str, state: JobState, error: str | None = None
) -> None:
    with _connect(workspace, create=True) as connection:
        connection.execute(
            """
            UPDATE jobs
            SET state = ?, active_stage = NULL, active_paid = 0, last_error = ?
            WHERE job_id = ? AND state = 'running'
            """,
            (state, error, job_id),
        )
        connection.commit()


def _active_operation(workspace: Path, job_id: str) -> tuple[str | None, bool]:
    with _connect(workspace, create=False, readonly=True) as connection:
        row = connection.execute(
            "SELECT active_stage, active_paid FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return row["active_stage"], bool(row["active_paid"])


def _conversion_options(job: ApprovedJob) -> ConversionOptions:
    settings = dict(job.conversion.settings)
    expected = {
        "cleanup_max_retries",
        "force_ocr",
        "highres_dpi",
        "mode",
        "model",
        "ocr_inline_math",
        "redo_inline_math",
        "use_llm",
    }
    if set(settings) != expected:
        raise ValueError("approved conversion settings are unsupported by this worker")
    mode = settings["mode"]
    if mode is not None and mode not in {"balanced", "fast"}:
        raise ValueError("approved conversion mode is invalid")
    cleanup_max_retries = settings["cleanup_max_retries"]
    if type(cleanup_max_retries) is not int or cleanup_max_retries != 0:
        raise ValueError("approved cleanup retry count must be zero")
    for name in ("force_ocr", "redo_inline_math", "use_llm"):
        if type(settings[name]) is not bool:
            raise ValueError(f"approved conversion setting {name} must be boolean")
    inline_math = settings["ocr_inline_math"]
    if inline_math is not None and type(inline_math) is not bool:
        raise ValueError("approved conversion setting ocr_inline_math must be boolean")
    dpi = settings["highres_dpi"]
    if dpi is not None and (type(dpi) is not int or dpi <= 0):
        raise ValueError("approved conversion setting highres_dpi is invalid")
    use_llm = bool(settings["use_llm"])
    model = settings["model"]
    if use_llm and (not isinstance(model, str) or not model.strip()):
        raise ValueError("approved LLM conversion requires a model")
    if not use_llm and model is not None:
        raise ValueError("non-LLM conversion must not approve a model")
    _check_runtime_version("marker-pdf", job.conversion.marker_version)
    _check_runtime_version("paper-extract", job.conversion.paper_extract_version)
    return ConversionOptions(
        mode=mode if isinstance(mode, str) else None,
        force_ocr=bool(settings["force_ocr"]),
        ocr_inline_math=inline_math if isinstance(inline_math, bool) else None,
        highres_dpi=dpi if isinstance(dpi, int) else None,
        use_llm=use_llm,
        redo_inline_math=bool(settings["redo_inline_math"]),
        model=model if isinstance(model, str) else "unused/model",
        cleanup_max_retries=cleanup_max_retries,
    )


def _check_runtime_version(package: str, approved: str | None) -> None:
    if approved is None:
        return
    try:
        actual = metadata.version(package)
    except metadata.PackageNotFoundError as exc:
        raise ValueError(f"approved runtime package is unavailable: {package}") from exc
    if actual != approved:
        raise ValueError(
            f"approved {package} version {approved} does not match worker version {actual}"
        )


def _process_claim(
    workspace: Path, claim: _Claim, runtime: _ExecutionRuntime
) -> JobState:
    paths = _workspace_paths(workspace)
    job: ApprovedJob | None = None
    try:
        job = load_job(paths["jobs"] / claim.job_id / "job.json")
        progress = _load_progress(workspace, job)
        needs_conversion = not (
            progress is not None
            and progress.manifest is not None
            and progress.manifest.status.converted
        )
        converter = (
            runtime.converter(job)
            if needs_conversion and "conversion" in job.requested_stages
            else None
        )
        prompt = None
        card_client_factory: Callable[[], object | None] | None = None
        if "card" in job.requested_stages:
            assert job.card is not None
            prompt = (paths["objects"] / job.card.prompt_sha256).read_text(
                encoding="utf-8"
            )
            response_state = worker.card_response_state(progress, job.card)
            has_card = bool(
                progress is not None
                and progress.manifest is not None
                and progress.manifest.artifacts.cards
            )
            needs_request = not has_card and (
                response_state == "none"
                or (response_state == "invalid" and claim.paid_retry_attempt > 0)
            )
            card_client_factory = runtime.client if needs_request else None

        def observe(
            event: worker.StageEvent, stage: JobStage, paid: bool = False
        ) -> None:
            _record_stage(workspace, job.job_id, event, stage, paid)

        result = worker.execute_job(
            job,
            checkpoint_root=paths["work"],
            discovery=claim.discovery,
            source_path=paths["objects"] / job.document.sha256,
            converter=converter,
            card_client=None,
            card_prompt=prompt,
            allow_card_retry=claim.paid_retry_attempt > 0,
            seed=progress,
            on_stage_event=observe,
            card_client_factory=card_client_factory,
        )
        state: JobState = "ready" if result.manifest.status.complete else "incomplete"
        _finish_job(workspace, job.job_id, state)
        return state
    except Exception as exc:
        stage, active_paid = _active_operation(workspace, claim.job_id)
        if active_paid and (
            job is None or not _paid_checkpoint_exists(workspace, job, stage)
        ):
            state = "uncertain"
        else:
            state = "failed"
        _finish_job(workspace, claim.job_id, state, _safe_error(exc, workspace))
        return state


def revalidate_card(workspace: Path, job_id: str) -> None:
    """Revalidate a failed accepted job's saved response, without scheduling work."""
    paths = _workspace_paths(workspace)
    with _connect(workspace, create=False) as connection, _runner_lock(workspace):
        # Acceptance can approve a paid retry for a failed row. Serialize against it
        # and keep the durable state failed until all local artifacts are verified.
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT state, job_sha256, server_id, item_version, attachment_version
            FROM jobs WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown accepted job {job_id}")
        if row["state"] != "failed":
            raise ValueError(
                f"card revalidation requires a failed job, not {row['state']}"
            )
        try:
            payload = paths["jobs"] / job_id / "job.json"
            if _sha256_file(payload)[0] != row["job_sha256"]:
                raise ValueError(
                    "retained job payload does not match its accepted hash"
                )
            job = load_job(payload)
            if job.job_id != job_id:
                raise ValueError("retained job does not match the accepted identifier")
            if job.card is None:
                raise ValueError("accepted job has no card recipe")
            prompt_path = paths["objects"] / job.card.prompt_sha256
            worker.revalidate_saved_card(
                paths["work"] / job_id,
                job,
                DiscoveryProvenance(
                    row["server_id"], row["item_version"], row["attachment_version"]
                ),
                source_path=paths["objects"] / job.document.sha256,
                prompt=prompt_path.read_bytes().decode("utf-8"),
            )
        except Exception as exc:
            connection.execute(
                "UPDATE jobs SET last_error = ? WHERE job_id = ? AND state = 'failed'",
                (_safe_error(exc, workspace), job_id),
            )
            connection.commit()
            raise
        connection.execute(
            "UPDATE jobs SET state = 'ready', last_error = NULL WHERE job_id = ? AND state = 'failed'",
            (job_id,),
        )
        connection.commit()


def run_worker(
    workspace: Path,
    *,
    api_key: str | None,
    card_base_url: str,
    stop_when_idle: bool,
    poll_seconds: float = 2.0,
    converter_factory: Callable[[ConversionOptions, str | None], object] | None = None,
    card_client_factory: Callable[[str, str], object] | None = None,
) -> RunSummary:
    """Run one exclusive worker until idle or continuously when service-managed."""
    if poll_seconds <= 0:
        raise ValueError("worker poll interval must be positive")
    if converter_factory is None:
        from .convert import create_converter

        converter_factory = create_converter
    if card_client_factory is None:
        from .card import create_client

        card_client_factory = create_client
    runtime = _ExecutionRuntime(
        api_key,
        card_base_url,
        converter_factory,
        card_client_factory,
    )
    processed = ready = incomplete = failed = uncertain = 0
    with _runner_lock(workspace):
        _recover_interrupted(workspace)
        while True:
            claim = _claim_next(workspace)
            if claim is None:
                if stop_when_idle:
                    break
                time.sleep(poll_seconds)
                continue
            state = _process_claim(workspace, claim, runtime)
            processed += 1
            ready += int(state == "ready")
            incomplete += int(state == "incomplete")
            failed += int(state == "failed")
            uncertain += int(state == "uncertain")
    return RunSummary(processed, ready, incomplete, failed, uncertain)
