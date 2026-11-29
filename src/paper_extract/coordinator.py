"""Coordinator-side remote submission, collection, and publication recovery."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Protocol

from . import library
from .batches import StagedJob, stage_batch
from .catalog import atomic_write
from .delivery import (
    DeliveryItem,
    DeliveryReceipt,
    delivery_bytes,
    finalize_delivery,
    load_delivery,
)
from .jobs import ApprovedJob, load_job
from .manifest import (
    DiscoveryProvenance,
    load_manifest,
    manifest_path,
    verify_artifacts,
)

COORDINATOR_SCHEMA_VERSION = 1
IMPORT_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class SubmissionJob:
    job: ApprovedJob
    source_path: Path
    card_prompt: str | None
    discovery: DiscoveryProvenance
    paid_retry_attempt: int
    slug: str
    action: str
    destination: Path


@dataclass(frozen=True, slots=True)
class FileState:
    path: str
    kind: str
    sha256: str | None
    size: int | None


@dataclass(frozen=True, slots=True)
class StoredJob:
    job_id: str
    slug: str
    action: str
    paid_retry_attempt: int
    expected_destination: tuple[FileState, ...]


@dataclass(frozen=True, slots=True)
class SubmissionRecord:
    batch_id: str
    accepted: dict[str, object] | None
    jobs: tuple[StoredJob, ...]
    root: Path


@dataclass(frozen=True, slots=True)
class CollectionSummary:
    collected: int
    conflicts: int
    acknowledged: int
    errors: tuple[str, ...]
    status: tuple[dict[str, object], ...]


class Remote(Protocol):
    def submit(self, staged: Path, batch_id: str) -> dict[str, object]: ...

    def cleanup_submission(self, batch_id: str) -> None: ...

    def inspect(self, batch_id: str | None = None) -> dict[str, object]: ...

    def fetch_bundle(self, job_id: str, destination: Path) -> None: ...

    def acknowledge(self, receipt: DeliveryReceipt) -> None: ...


class SSHRemote:
    """OpenSSH control commands with rsync data transfer."""

    def __init__(
        self,
        ssh_host: str,
        workspace: str,
        executable: str = "paper-extract",
        rsync_path: str = "rsync",
    ) -> None:
        self.ssh_host = ssh_host
        self.workspace = workspace.rstrip("/") or "/"
        self.executable = executable
        self.rsync_path = rsync_path

    def _remote_path(self, *parts: str) -> str:
        root = self.workspace.rstrip("/")
        return "/".join((root, *parts)) if root else "/" + "/".join(parts)

    def _ssh(
        self, arguments: list[str], *, input_data: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        command = shlex.join(arguments)
        try:
            return subprocess.run(
                ["ssh", self.ssh_host, command],
                input=input_data,
                capture_output=True,
                check=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("ssh is required for remote execution") from exc
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode(errors="replace").strip()
            raise RuntimeError(
                f"remote command failed with exit code {exc.returncode}"
                + (f": {detail}" if detail else "")
            ) from exc

    def _rsync(self, source: str, destination: str, *options: str) -> None:
        try:
            subprocess.run(
                [
                    "rsync",
                    "--archive",
                    "--partial",
                    "--delay-updates",
                    "--protect-args",
                    f"--rsync-path={self.rsync_path}",
                    *options,
                    "--",
                    source,
                    destination,
                ],
                capture_output=True,
                check=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("rsync is required for remote execution") from exc
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode(errors="replace").strip()
            raise RuntimeError(
                f"rsync failed with exit code {exc.returncode}"
                + (f": {detail}" if detail else "")
            ) from exc

    def submit(self, staged: Path, batch_id: str) -> dict[str, object]:
        incoming = self._remote_path("incoming", batch_id)
        self._ssh(["mkdir", "-p", self._remote_path("incoming")])
        self._rsync(
            f"{staged}/",
            f"{self.ssh_host}:{incoming}/",
            f"--link-dest={self.workspace}",
        )
        result = self._ssh(
            [
                self.executable,
                "worker",
                "accept",
                "--workspace",
                self.workspace,
                "--batch-dir",
                incoming,
            ]
        )
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("worker returned an invalid acceptance receipt") from exc
        if not isinstance(value, dict):
            raise RuntimeError("worker returned an invalid acceptance receipt")
        return value

    def cleanup_submission(self, batch_id: str) -> None:
        self._ssh(["rm", "-rf", "--", self._remote_path("incoming", batch_id)])

    def inspect(self, batch_id: str | None = None) -> dict[str, object]:
        arguments = [
            self.executable,
            "worker",
            "inspect",
            "--workspace",
            self.workspace,
            "--json",
        ]
        if batch_id is not None:
            arguments.extend(("--batch", batch_id))
        result = self._ssh(arguments)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("worker returned invalid status JSON") from exc
        if not isinstance(value, dict):
            raise RuntimeError("worker returned invalid status JSON")
        return value

    def fetch_bundle(self, job_id: str, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        source = self._remote_path("work", job_id, "bundle")
        self._rsync(
            f"{self.ssh_host}:{source}/",
            f"{destination}/",
        )

    def acknowledge(self, receipt: DeliveryReceipt) -> None:
        result = self._ssh(
            [
                self.executable,
                "worker",
                "acknowledge",
                "--workspace",
                self.workspace,
            ],
            input_data=delivery_bytes(receipt),
        )
        try:
            returned = load_delivery(result.stdout)
        except ValueError as exc:
            raise RuntimeError("worker returned an invalid delivery receipt") from exc
        if returned != receipt:
            raise RuntimeError("worker acknowledged a different delivery receipt")


def coordinator_root(out_dir: Path) -> Path:
    return out_dir / ".paper-extract-coordinator"


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def snapshot_directory(path: Path) -> tuple[FileState, ...]:
    """Fingerprint one destination without following symlinks."""
    if path.is_symlink():
        raise ValueError(f"publication destination is a symlink: {path}")
    if not path.exists():
        return ()
    if not path.is_dir():
        raise ValueError(f"publication destination is not a regular directory: {path}")
    entries = []
    for item in sorted(path.rglob("*")):
        relative = item.relative_to(path).as_posix()
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise ValueError(f"publication destination contains a symlink: {relative}")
        if stat.S_ISDIR(mode):
            entries.append(FileState(relative, "directory", None, None))
        elif stat.S_ISREG(mode):
            digest, size = _sha256_file(item)
            entries.append(FileState(relative, "file", digest, size))
        else:
            raise ValueError(
                f"publication destination contains an unsupported entry: {relative}"
            )
    return tuple(entries)


def _file_state_dict(value: FileState) -> dict[str, object]:
    return {
        "kind": value.kind,
        "path": value.path,
        "sha256": value.sha256,
        "size": value.size,
    }


def _record_dict(record: SubmissionRecord) -> dict[str, object]:
    return {
        "accepted": record.accepted,
        "batch_id": record.batch_id,
        "jobs": [
            {
                "action": item.action,
                "expected_destination": [
                    _file_state_dict(entry) for entry in item.expected_destination
                ],
                "job_id": item.job_id,
                "paid_retry_attempt": item.paid_retry_attempt,
                "slug": item.slug,
            }
            for item in record.jobs
        ],
        "schema_version": COORDINATOR_SCHEMA_VERSION,
    }


def _write_record(record: SubmissionRecord) -> None:
    data = (
        json.dumps(
            _record_dict(record), ensure_ascii=False, indent=2, sort_keys=True
        ).encode()
        + b"\n"
    )
    atomic_write(record.root / "record.json", data)


def _identifier(value: object, prefix: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith(f"{prefix}-")
        or len(value) != len(prefix) + 25
        or any(character not in "0123456789abcdef" for character in value[-24:])
    ):
        raise ValueError(f"invalid {prefix} identifier")
    return value


def _file_state(value: object) -> FileState:
    if not isinstance(value, dict) or set(value) != {"kind", "path", "sha256", "size"}:
        raise ValueError("invalid coordinator destination entry")
    path_value = value["path"]
    if not isinstance(path_value, str):
        raise ValueError("invalid coordinator destination path")
    path = PurePosixPath(path_value)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("unsafe coordinator destination path")
    kind = value["kind"]
    digest = value["sha256"]
    size = value["size"]
    if kind == "directory":
        if digest is not None or size is not None:
            raise ValueError("invalid coordinator directory entry")
    elif kind == "file":
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            or type(size) is not int
            or size < 0
        ):
            raise ValueError("invalid coordinator file entry")
    else:
        raise ValueError("invalid coordinator destination entry kind")
    return FileState(path_value, kind, digest, size)


def load_record(path: Path) -> SubmissionRecord:
    try:
        value = json.loads((path / "record.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load coordinator record {path}: {exc}") from exc
    if not isinstance(value, dict) or set(value) != {
        "accepted",
        "batch_id",
        "jobs",
        "schema_version",
    }:
        raise ValueError(f"coordinator record {path} has invalid fields")
    if value["schema_version"] != COORDINATOR_SCHEMA_VERSION:
        raise ValueError("unsupported coordinator record schema")
    jobs_value = value["jobs"]
    if not isinstance(jobs_value, list) or not jobs_value:
        raise ValueError("coordinator record jobs are invalid")
    jobs = []
    for item in jobs_value:
        if not isinstance(item, dict) or set(item) != {
            "action",
            "expected_destination",
            "job_id",
            "paid_retry_attempt",
            "slug",
        }:
            raise ValueError("coordinator job record is invalid")
        expected = item["expected_destination"]
        if not isinstance(expected, list):
            raise ValueError("coordinator expected destination is invalid")
        action = item["action"]
        slug = item["slug"]
        attempt = item["paid_retry_attempt"]
        if (
            not isinstance(action, str)
            or not isinstance(slug, str)
            or not slug
            or type(attempt) is not int
            or attempt < 0
        ):
            raise ValueError("coordinator job metadata is invalid")
        jobs.append(
            StoredJob(
                job_id=_identifier(item["job_id"], "job"),
                slug=slug,
                action=action,
                paid_retry_attempt=attempt,
                expected_destination=tuple(_file_state(entry) for entry in expected),
            )
        )
    accepted = value["accepted"]
    if accepted is not None and not isinstance(accepted, dict):
        raise ValueError("coordinator acceptance receipt is invalid")
    return SubmissionRecord(
        batch_id=_identifier(value["batch_id"], "batch"),
        accepted=accepted,
        jobs=tuple(jobs),
        root=path,
    )


def records(root: Path) -> tuple[SubmissionRecord, ...]:
    batches = root / "batches"
    if not batches.is_dir():
        return ()
    return tuple(
        load_record(path)
        for path in sorted(batches.iterdir())
        if path.is_dir() and (path / "record.json").is_file()
    )


def stage_submission(
    root: Path, submissions: tuple[SubmissionJob, ...]
) -> SubmissionRecord:
    if not submissions:
        raise ValueError("cannot submit an empty remote batch")
    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".paper-extract-submit-", dir=root))
    staged = temporary / "batch"
    try:
        batch = stage_batch(
            staged,
            tuple(
                StagedJob(
                    job=item.job,
                    source_path=item.source_path,
                    card_prompt=item.card_prompt,
                    discovery=item.discovery,
                    paid_retry_attempt=item.paid_retry_attempt,
                )
                for item in submissions
            ),
        )
        batch_root = root / "batches" / batch.batch_id
        candidate = SubmissionRecord(
            batch_id=batch.batch_id,
            accepted=None,
            jobs=tuple(
                StoredJob(
                    job_id=item.job.job_id,
                    slug=item.slug,
                    action=item.action,
                    paid_retry_attempt=item.paid_retry_attempt,
                    expected_destination=snapshot_directory(item.destination),
                )
                for item in submissions
            ),
            root=batch_root,
        )
        if (batch_root / "record.json").is_file():
            existing = load_record(batch_root)
            if replace(existing, accepted=None) != replace(candidate, accepted=None):
                raise ValueError(f"coordinator batch {batch.batch_id} conflicts")
            return existing
        batch_root.mkdir(parents=True)
        os.replace(staged, batch_root / "batch")
        _write_record(candidate)
        return candidate
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def _validate_acceptance(
    value: dict[str, object], batch_id: str, job_count: int
) -> dict[str, object]:
    if set(value) != {"accepted_at", "accepted_jobs", "batch_id", "schema_version"}:
        raise ValueError("worker acceptance receipt has invalid fields")
    if (
        value["schema_version"] != 1
        or value["batch_id"] != batch_id
        or value["accepted_jobs"] != job_count
        or not isinstance(value["accepted_at"], str)
        or not value["accepted_at"]
    ):
        raise ValueError("worker acceptance receipt does not match submitted batch")
    return value


def submit(
    remote: Remote, record: SubmissionRecord
) -> tuple[SubmissionRecord, str | None]:
    if record.accepted is not None:
        return record, None
    receipt = _validate_acceptance(
        remote.submit(record.root / "batch", record.batch_id),
        record.batch_id,
        len(record.jobs),
    )
    accepted = replace(record, accepted=receipt)
    _write_record(accepted)
    objects = accepted.root / "batch" / "objects"
    if objects.exists():
        shutil.rmtree(objects)
    warning = None
    try:
        remote.cleanup_submission(record.batch_id)
    except Exception as exc:  # noqa: BLE001 - acceptance is already durable
        warning = str(exc).replace("\n", " ")
    return accepted, warning


def _status_batches(value: dict[str, object]) -> tuple[dict[str, object], ...]:
    if value.get("schema_version") not in {1, 2}:
        raise ValueError("worker status schema is unsupported")
    batches = value.get("batches")
    if not isinstance(batches, list):
        raise ValueError("worker status batches are invalid")
    validated = []
    for batch in batches:
        if not isinstance(batch, dict) or not isinstance(batch.get("jobs"), list):
            raise ValueError("worker batch status is invalid")
        _identifier(batch.get("batch_id"), "batch")
        for job in batch["jobs"]:
            if not isinstance(job, dict):
                raise ValueError("worker job status is invalid")
            _identifier(job.get("job_id"), "job")
            if job.get("state") not in {
                "queued",
                "running",
                "ready",
                "incomplete",
                "failed",
                "uncertain",
            }:
                raise ValueError("worker job state is invalid")
        validated.append(batch)
    return tuple(validated)


def inspect_batch(remote: Remote, batch_id: str) -> dict[str, object]:
    batches = _status_batches(remote.inspect(batch_id))
    if len(batches) != 1 or batches[0].get("batch_id") != batch_id:
        raise ValueError(f"worker status does not match batch {batch_id}")
    return batches[0]


def known_statuses(root: Path, remote: Remote) -> tuple[dict[str, object], ...]:
    statuses: list[dict[str, object]] = []
    for record in records(root):
        if record.accepted is not None:
            statuses.extend(_status_batches(remote.inspect(record.batch_id)))
    return tuple(statuses)


def has_submitted_source(root: Path, job: ApprovedJob) -> bool:
    for record in records(root):
        if record.accepted is None:
            continue
        for stored in record.jobs:
            prior = load_job(
                record.root / "batch" / "jobs" / stored.job_id / "job.json"
            )
            if (
                prior.source.canonical_id == job.source.canonical_id
                and prior.document.sha256 == job.document.sha256
            ):
                return True
    return False


def latest_job_states(
    statuses: tuple[dict[str, object], ...],
) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for batch in statuses:
        jobs = batch["jobs"]
        assert isinstance(jobs, list)
        for job in jobs:
            assert isinstance(job, dict)
            job_id = str(job["job_id"])
            attempt = job.get("paid_retry_attempt")
            if type(attempt) is not int or attempt < 0:
                raise ValueError("worker paid retry state is invalid")
            current = result.get(job_id)
            if current is None:
                result[job_id] = job
                continue
            current_attempt = current.get("paid_retry_attempt")
            if type(current_attempt) is not int or current_attempt < 0:
                raise ValueError("worker paid retry state is invalid")
            if attempt > current_attempt:
                result[job_id] = job
    return result


def _safe_download_tree(path: Path) -> None:
    for item in path.rglob("*"):
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ValueError(f"downloaded bundle contains unsafe entry {item.name}")


def _validate_download(path: Path, job: ApprovedJob) -> tuple[str, str]:
    _safe_download_tree(path)
    persisted = manifest_path(path, job.slug)
    manifest = load_manifest(persisted)
    if (
        manifest.source != job.source
        or manifest.slug != job.slug
        or manifest.document is None
        or manifest.document.attachment_key != job.attachment_key
        or manifest.document.fingerprint != job.document
    ):
        raise ValueError(f"downloaded bundle does not match approved job {job.job_id}")
    if not manifest.status.complete:
        raise ValueError(f"downloaded bundle is incomplete for {job.job_id}")
    problems = verify_artifacts(path, manifest)
    if problems:
        raise ValueError(
            f"downloaded bundle is corrupt for {job.job_id}: {problems[0]}"
        )
    return _sha256_file(persisted)[0], manifest.source.canonical_id


def _import_path(root: Path, batch_id: str, job_id: str) -> Path:
    return root / "imports" / batch_id / job_id


def _write_import(path: Path, value: dict[str, object]) -> None:
    value = {**value, "schema_version": IMPORT_SCHEMA_VERSION}
    atomic_write(
        path / "import.json",
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode()
        + b"\n",
    )


def _load_import(path: Path) -> dict[str, object] | None:
    record = path / "import.json"
    if not record.is_file():
        return None
    try:
        value = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load import transaction {path}: {exc}") from exc
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != IMPORT_SCHEMA_VERSION
    ):
        raise ValueError(f"import transaction {path} is invalid")
    return value


def _states(value: object, name: str) -> tuple[FileState, ...]:
    if not isinstance(value, list):
        raise ValueError(f"import transaction {name} is invalid")
    return tuple(_file_state(item) for item in value)


def _state_dicts(values: tuple[FileState, ...]) -> list[dict[str, object]]:
    return [_file_state_dict(value) for value in values]


def _destination_valid(destination: Path, slug: str, expected_sha256: str) -> bool:
    path = manifest_path(destination, slug)
    if not path.is_file() or _sha256_file(path)[0] != expected_sha256:
        return False
    try:
        manifest = load_manifest(path)
        return manifest.status.complete and not verify_artifacts(destination, manifest)
    except (OSError, ValueError):
        return False


def _only_missing(
    current: tuple[FileState, ...], published: tuple[FileState, ...]
) -> bool:
    expected = {item.path: item for item in published}
    return all(expected.get(item.path) == item for item in current)


def _receipt_for_import(
    path: Path, batch_id: str, job_id: str, manifest_sha256: str
) -> DeliveryReceipt:
    receipt_path = path / "delivery.json"
    if receipt_path.is_file():
        return load_delivery(receipt_path.read_bytes())
    receipt = finalize_delivery(
        batch_id,
        (DeliveryItem(job_id, manifest_sha256),),
        delivered_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    atomic_write(receipt_path, delivery_bytes(receipt))
    return receipt


def _collect_job(
    remote: Remote,
    root: Path,
    record: SubmissionRecord,
    stored: StoredJob,
    *,
    workspace: Path,
    out_dir: Path,
    catalog_path: Path,
    preferred_model: str | None,
) -> str:
    path = _import_path(root, record.batch_id, stored.job_id)
    path.mkdir(parents=True, exist_ok=True)
    transaction = _load_import(path) or {
        "batch_id": record.batch_id,
        "job_id": stored.job_id,
        "state": "planned",
    }
    job = load_job(record.root / "batch" / "jobs" / stored.job_id / "job.json")
    destination = out_dir / stored.slug
    download = path / "download"
    manifest_sha256 = transaction.get("manifest_sha256")
    state = transaction.get("state")
    if state == "acknowledged":
        if not isinstance(manifest_sha256, str):
            raise ValueError(f"import transaction has no manifest hash: {path}")
        published = _states(
            transaction.get("published_destination"), "published_destination"
        )
        current = snapshot_directory(destination)
        if current == published and _destination_valid(
            destination, stored.slug, manifest_sha256
        ):
            return "already-acknowledged"
        transaction["state"] = "planned"
        if _only_missing(current, published):
            transaction["repair_expected"] = _state_dicts(current)
        else:
            transaction.pop("repair_expected", None)
        _write_import(path, transaction)
        state = "planned"
    if state in {"published", "cataloged"}:
        if not isinstance(manifest_sha256, str) or not _destination_valid(
            destination, stored.slug, manifest_sha256
        ):
            raise ValueError(
                f"published destination changed during import for {stored.slug}"
            )
    else:
        remote.fetch_bundle(stored.job_id, download)
        manifest_sha256, canonical_id = _validate_download(download, job)
        download_state = snapshot_directory(download)
        transaction.update(
            {
                "canonical_id": canonical_id,
                "manifest_sha256": manifest_sha256,
                "state": "downloaded",
            }
        )
        _write_import(path, transaction)

        current = snapshot_directory(destination)
        repair_expected = transaction.get("repair_expected")
        expected = (
            _states(repair_expected, "repair_expected")
            if repair_expected is not None
            else stored.expected_destination
        )
        previous = path / "previous"
        if current != expected:
            if current == download_state:
                transaction["published_destination"] = _state_dicts(current)
                transaction["state"] = "published"
                _write_import(path, transaction)
            elif (
                not destination.exists()
                and previous.is_dir()
                and snapshot_directory(previous) == expected
                and download.is_dir()
            ):
                os.replace(download, destination)
                transaction["published_destination"] = _state_dicts(
                    snapshot_directory(destination)
                )
                transaction["state"] = "published"
                _write_import(path, transaction)
            else:
                transaction["state"] = "conflict"
                _write_import(path, transaction)
                return "conflict"
        else:
            if previous.exists():
                raise ValueError(
                    f"import transaction already has a previous bundle: {path}"
                )
            if destination.exists():
                os.replace(destination, previous)
            try:
                os.replace(download, destination)
            except BaseException:
                if previous.exists() and not destination.exists():
                    os.replace(previous, destination)
                raise
            transaction["published_destination"] = _state_dicts(
                snapshot_directory(destination)
            )
            transaction["state"] = "published"
            _write_import(path, transaction)

    if transaction.get("state") == "published":
        library.rebuild(
            workspace,
            out_dir,
            catalog_path,
            preferred_model=preferred_model,
        )
        transaction["state"] = "cataloged"
        _write_import(path, transaction)
    if transaction.get("state") == "cataloged":
        assert isinstance(manifest_sha256, str)
        receipt = _receipt_for_import(
            path, record.batch_id, stored.job_id, manifest_sha256
        )
        remote.acknowledge(receipt)
        transaction["delivery_id"] = receipt.delivery_id
        transaction["state"] = "acknowledged"
        _write_import(path, transaction)
    previous = path / "previous"
    if transaction.get("state") == "acknowledged" and previous.exists():
        shutil.rmtree(previous)
    return "acknowledged"


def collect_ready(
    remote: Remote,
    root: Path,
    *,
    workspace: Path,
    out_dir: Path,
    catalog_path: Path,
    preferred_model: str | None,
    batch_id: str | None = None,
) -> CollectionSummary:
    selected = tuple(
        record
        for record in records(root)
        if record.accepted is not None
        and (batch_id is None or record.batch_id == batch_id)
    )
    if batch_id is not None and not selected:
        raise ValueError(f"unknown coordinator batch {batch_id}")
    collected = conflicts = acknowledged = 0
    errors = []
    statuses = []
    for record in selected:
        batches = _status_batches(remote.inspect(record.batch_id))
        if len(batches) != 1 or batches[0].get("batch_id") != record.batch_id:
            raise ValueError(f"worker status does not match batch {record.batch_id}")
        batch = batches[0]
        statuses.append(batch)
        jobs = batch["jobs"]
        assert isinstance(jobs, list)
        by_id = {str(item["job_id"]): item for item in jobs if isinstance(item, dict)}
        for stored in record.jobs:
            status = by_id.get(stored.job_id)
            if status is None:
                errors.append(f"{stored.job_id}: absent from worker status")
                continue
            if status.get("state") != "ready":
                continue
            try:
                outcome = _collect_job(
                    remote,
                    root,
                    record,
                    stored,
                    workspace=workspace,
                    out_dir=out_dir,
                    catalog_path=catalog_path,
                    preferred_model=preferred_model,
                )
                if outcome == "already-acknowledged":
                    continue
                collected += 1
                if outcome == "conflict":
                    conflicts += 1
                else:
                    acknowledged += 1
            except Exception as exc:  # noqa: BLE001 - collect independent ready jobs
                errors.append(f"{stored.job_id}: {str(exc).replace(chr(10), ' ')}")
    return CollectionSummary(
        collected=collected,
        conflicts=conflicts,
        acknowledged=acknowledged,
        errors=tuple(errors),
        status=tuple(statuses),
    )
