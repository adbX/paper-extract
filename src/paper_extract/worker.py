"""Portable single-paper execution with resumable local checkpoints."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Literal

from .catalog import atomic_write, prepend_frontmatter, write_frontmatter
from .convert import ConversionArtifacts, convert_one
from .jobs import ApprovedJob, CardRecipe, JobStage, load_job, validate_job, write_job
from .manifest import (
    MANIFEST_SCHEMA_VERSION,
    ArtifactInventory,
    ConversionProvenance,
    DiscoveryProvenance,
    ManifestStatus,
    PaperManifest,
    SelectedDocument,
    load_manifest,
    manifest_path,
    record_markdown_artifact,
    refresh_artifacts,
    sha256_text,
    verify_artifacts,
    write_manifest,
)

_RESPONSE_PREFIX = "card-response-"
_RESPONSE_SUFFIX = ".json"
StageEvent = Literal[
    "started", "paid-request-started", "paid-response-saved", "checkpointed"
]
StageObserver = Callable[[StageEvent, JobStage, bool], None]


def _emit_stage(
    observer: StageObserver | None,
    event: StageEvent,
    stage: JobStage,
    *,
    paid: bool = False,
) -> None:
    if observer is not None:
        observer(event, stage, paid)


@dataclass(frozen=True, slots=True)
class CheckpointProgress:
    checkpoint: Path
    job: ApprovedJob
    manifest: PaperManifest | None


@dataclass(frozen=True, slots=True)
class WorkerResult:
    checkpoint: Path
    bundle: Path
    manifest: PaperManifest
    conversion: ConversionArtifacts | None
    converted: bool
    card_generated: bool
    results_harvested: bool


@dataclass(frozen=True, slots=True)
class _InputSnapshot:
    size: int
    mtime_ns: int
    device: int
    inode: int


def _snapshot(path: Path) -> _InputSnapshot:
    value = path.stat()
    if not path.is_file() or value.st_size <= 0:
        raise ValueError("worker input must be a nonempty regular file")
    return _InputSnapshot(value.st_size, value.st_mtime_ns, value.st_dev, value.st_ino)


def _matches_snapshot(path: Path, snapshot: _InputSnapshot) -> bool:
    try:
        return _snapshot(path) == snapshot
    except OSError:
        return False


def _verify_input(path: Path, job: ApprovedJob) -> _InputSnapshot:
    snapshot = _snapshot(path)
    if snapshot.size != job.document.size:
        raise ValueError("worker input size does not match the approved document")
    digest = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False) if job.document.md5 is not None else None
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            if md5 is not None:
                md5.update(chunk)
    if digest.hexdigest() != job.document.sha256 or (
        md5 is not None and md5.hexdigest() != job.document.md5
    ):
        raise ValueError("worker input hash does not match the approved document")
    if not _matches_snapshot(path, snapshot):
        raise OSError("worker input changed while it was verified")
    return snapshot


def _load_progress(checkpoint: Path) -> CheckpointProgress:
    job = load_job(checkpoint / "job.json")
    bundle = checkpoint / "bundle"
    persisted = manifest_path(bundle, job.slug)
    manifest = load_manifest(persisted) if persisted.is_file() else None
    if manifest is not None:
        if (
            manifest.source != job.source
            or manifest.slug != job.slug
            or manifest.document is None
            or manifest.document.attachment_key != job.attachment_key
            or manifest.document.fingerprint != job.document
        ):
            raise ValueError(f"checkpoint {job.job_id} does not match its approved job")
        problems = verify_artifacts(bundle, manifest)
        if problems:
            raise ValueError(f"checkpoint {job.job_id} is corrupt: {problems[0]}")
    return CheckpointProgress(checkpoint, job, manifest)


def list_checkpoints(root: Path) -> tuple[CheckpointProgress, ...]:
    """Load every strict worker checkpoint without creating the runtime root."""
    if not root.is_dir():
        return ()
    progress = []
    for checkpoint in sorted(path for path in root.iterdir() if path.is_dir()):
        if checkpoint.name in {"superseded-responses", "superseded-jobs"}:
            continue
        job_path = checkpoint / "job.json"
        if job_path.is_file():
            progress.append(_load_progress(checkpoint))
    return tuple(progress)


def find_checkpoint(
    checkpoints: tuple[CheckpointProgress, ...],
    *,
    canonical_id: str,
    document_sha256: str,
) -> CheckpointProgress | None:
    """Find one unambiguous reusable checkpoint for exact paper bytes."""
    matches = tuple(
        item
        for item in checkpoints
        if item.job.source.canonical_id == canonical_id
        and item.job.document.sha256 == document_sha256
    )
    if not matches:
        return None
    if len(matches) > 1:
        identifiers = ", ".join(item.job.job_id for item in matches)
        raise ValueError(
            f"multiple reusable checkpoints for {canonical_id!r}: {identifiers}"
        )
    return matches[0]


def checkpoint_slugs(
    checkpoints: tuple[CheckpointProgress, ...],
) -> dict[str, str]:
    """Return retained source labels, rejecting competing labels."""
    labels: dict[str, str] = {}
    for item in checkpoints:
        identity = item.job.source.canonical_id
        prior = labels.setdefault(identity, item.job.slug)
        if prior != item.job.slug:
            raise ValueError(f"checkpoint slugs conflict for {identity!r}")
    return labels


def _response_paths(checkpoint: Path) -> tuple[Path, ...]:
    responses = checkpoint / "responses"
    return (
        tuple(sorted(responses.glob(f"{_RESPONSE_PREFIX}*{_RESPONSE_SUFFIX}")))
        if responses.is_dir()
        else ()
    )


def _response_error(path: Path) -> Path:
    return path.with_suffix(".error.txt")


def card_response_state(
    progress: CheckpointProgress | None, recipe: CardRecipe | None
) -> Literal["none", "received", "invalid"]:
    """Classify the latest response only when it belongs to the same card recipe."""
    if progress is None or recipe is None or progress.job.card != recipe:
        return "none"
    responses = _response_paths(progress.checkpoint)
    if not responses:
        return "none"
    return "invalid" if _response_error(responses[-1]).is_file() else "received"


def _prepare_checkpoint(
    root: Path,
    job: ApprovedJob,
    *,
    seed: CheckpointProgress | None,
    existing_bundle: Path | None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    checkpoint = root / job.job_id
    if checkpoint.exists():
        if load_job(checkpoint / "job.json") != job:
            raise ValueError(f"checkpoint {job.job_id} does not match its job")
    elif seed is not None:
        os.replace(seed.checkpoint, checkpoint)
        old_job = checkpoint / "job.json"
        archive = checkpoint / "superseded-jobs" / f"{seed.job.job_id}.json"
        archive.parent.mkdir(parents=True, exist_ok=True)
        os.replace(old_job, archive)
        if seed.job.card != job.card:
            responses = checkpoint / "responses"
            if responses.exists():
                superseded = checkpoint / "superseded-responses" / seed.job.job_id
                superseded.parent.mkdir(parents=True, exist_ok=True)
                os.replace(responses, superseded)
        write_job(old_job, job)
    else:
        checkpoint.mkdir()
        write_job(checkpoint / "job.json", job)

    bundle = checkpoint / "bundle"
    if existing_bundle is not None and not bundle.exists():
        os.replace(existing_bundle, bundle)
    return checkpoint


def _new_manifest(
    job: ApprovedJob, discovery: DiscoveryProvenance, *, source_available: bool
) -> PaperManifest:
    return PaperManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        source=job.source,
        discovery=discovery,
        slug=job.slug,
        bibliography=job.bibliography,
        document=SelectedDocument(job.attachment_key, job.document),
        artifacts=ArtifactInventory(markdown=None, metadata=None),
        status=ManifestStatus(
            source_available=source_available,
            converted=True,
            complete=False,
            stale=False,
            unresolved=True,
            active=True,
            last_outcome="converted; complete bundle pending",
        ),
        conversion=ConversionProvenance(
            settings=job.conversion.settings,
            marker_version=job.conversion.marker_version,
            paper_extract_version=job.conversion.paper_extract_version,
        ),
    )


def _conversion_artifacts(bundle: Path, manifest: PaperManifest) -> ConversionArtifacts:
    inventory = manifest.artifacts
    if inventory.markdown is None or inventory.metadata is None:
        raise ValueError("checkpoint has no complete conversion")
    return ConversionArtifacts(
        markdown=bundle / inventory.markdown.path,
        metadata=bundle / inventory.metadata.path,
        images=tuple(bundle / item.path for item in inventory.images),
        pages=0,
        figures=len(inventory.images),
    )


def _check_conversion_recipe(manifest: PaperManifest, job: ApprovedJob) -> None:
    conversion = manifest.conversion
    approved = job.conversion
    if (
        conversion.settings != approved.settings
        or conversion.marker_version != approved.marker_version
        or conversion.paper_extract_version != approved.paper_extract_version
    ):
        raise ValueError("worker checkpoint conversion recipe does not match its job")


def _reconcile_manifest(
    bundle: Path,
    manifest: PaperManifest,
    job: ApprovedJob,
    discovery: DiscoveryProvenance,
    *,
    source_available: bool,
) -> PaperManifest:
    updated = replace(
        manifest,
        source=job.source,
        discovery=discovery,
        bibliography=job.bibliography,
        document=SelectedDocument(job.attachment_key, job.document),
        status=replace(
            manifest.status,
            source_available=source_available,
            stale=False,
            active=True,
        ),
    )
    markdown = updated.artifacts.markdown
    if markdown is not None and updated != manifest:
        write_frontmatter(bundle / markdown.path, updated.bibliography, stale=False)
        updated = record_markdown_artifact(bundle, updated)
    write_manifest(manifest_path(bundle, job.slug), updated)
    return updated


def _run_conversion(
    checkpoint: Path,
    job: ApprovedJob,
    discovery: DiscoveryProvenance,
    *,
    source_path: Path,
    converter: object,
) -> tuple[PaperManifest, ConversionArtifacts]:
    snapshot = _verify_input(source_path, job)
    staging = Path(tempfile.mkdtemp(prefix="conversion-", dir=checkpoint))
    try:
        conversion = convert_one(converter, source_path, staging, job.slug)
        if not _matches_snapshot(source_path, snapshot):
            raise OSError("worker input changed during conversion")
        prepend_frontmatter(conversion.markdown, job.bibliography, stale=False)
        manifest = refresh_artifacts(
            staging,
            _new_manifest(job, discovery, source_available=True),
        )
        write_manifest(manifest_path(staging, job.slug), manifest)
        bundle = checkpoint / "bundle"
        if bundle.exists():
            raise FileExistsError(f"worker bundle already exists for {job.job_id}")
        os.replace(staging, bundle)
        return manifest, _conversion_artifacts(bundle, manifest)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _next_response_path(checkpoint: Path) -> Path:
    responses = checkpoint / "responses"
    responses.mkdir(parents=True, exist_ok=True)
    attempt = len(_response_paths(checkpoint)) + 1
    return responses / f"{_RESPONSE_PREFIX}{attempt:04d}{_RESPONSE_SUFFIX}"


def _check_card_prompt(prompt: str, recipe: CardRecipe) -> None:
    if sha256_text(prompt) != recipe.prompt_sha256:
        raise ValueError("card prompt does not match the approved job")


def _run_card(
    checkpoint: Path,
    bundle: Path,
    job: ApprovedJob,
    *,
    client: object | None,
    client_factory: Callable[[], object | None] | None,
    prompt: str,
    allow_retry: bool,
    on_stage_event: StageObserver | None,
) -> bool:
    from . import card

    assert job.card is not None
    _check_card_prompt(prompt, job.card)
    markdown = (bundle / f"{job.slug}.md").read_text(encoding="utf-8")
    responses = _response_paths(checkpoint)
    latest = responses[-1] if responses else None
    if latest is not None and not _response_error(latest).is_file():
        response_path = latest
    else:
        if latest is not None and not allow_retry:
            raise RuntimeError("failed card response requires a newly approved retry")
        if client is None and client_factory is not None:
            client = client_factory()
        if client is None:
            raise ValueError("card client is required for an approved provider request")
        _emit_stage(on_stage_event, "paid-request-started", "card", paid=True)
        response = card.request_completion(
            client,
            model=job.card.model,
            prompt=prompt,
            markdown=markdown,
            request_settings=job.card.request_settings,
        )
        response_path = _next_response_path(checkpoint)
        atomic_write(response_path, card.response_bytes(response))
        _emit_stage(on_stage_event, "paid-response-saved", "card")

    _publish_response(response_path, bundle, job, prompt, markdown)
    return True


def _publish_response(
    response_path: Path, bundle: Path, job: ApprovedJob, prompt: str, markdown: str
) -> None:
    from . import card

    assert job.card is not None
    try:
        content = card.response_content(response_path)
        card.publish_completion(
            content,
            paper_dir=bundle,
            slug=job.slug,
            model=job.card.model,
            prompt=prompt,
            request_settings=job.card.request_settings,
            force=True,
            generation_input=markdown,
        )
    except Exception as exc:
        atomic_write(
            _response_error(response_path), f"{type(exc).__name__}: {exc}\n".encode()
        )
        raise


def execute_job(
    job: ApprovedJob,
    *,
    checkpoint_root: Path,
    discovery: DiscoveryProvenance,
    source_path: Path | None,
    converter: object | None,
    card_client: object | None,
    card_prompt: str | None,
    allow_card_retry: bool,
    seed: CheckpointProgress | None = None,
    existing_bundle: Path | None = None,
    on_stage_event: StageObserver | None = None,
    card_client_factory: Callable[[], object | None] | None = None,
) -> WorkerResult:
    """Execute one approved job and retain all incomplete work in its checkpoint."""
    validate_job(job)
    if source_path is not None and "conversion" not in job.requested_stages:
        _verify_input(source_path, job)
    checkpoint = _prepare_checkpoint(
        checkpoint_root, job, seed=seed, existing_bundle=existing_bundle
    )
    bundle = checkpoint / "bundle"
    persisted = manifest_path(bundle, job.slug)
    manifest = load_manifest(persisted) if persisted.is_file() else None
    conversion = None
    converted = card_generated = False

    if manifest is None or not manifest.status.converted:
        if "conversion" not in job.requested_stages:
            raise ValueError("approved job has no reusable conversion checkpoint")
        if source_path is None or converter is None:
            raise ValueError("conversion requires an approved input and converter")
        _emit_stage(
            on_stage_event,
            "started",
            "conversion",
            paid=dict(job.conversion.settings).get("use_llm") is True,
        )
        manifest, conversion = _run_conversion(
            checkpoint,
            job,
            discovery,
            source_path=source_path,
            converter=converter,
        )
        _emit_stage(on_stage_event, "checkpointed", "conversion")
        bundle = checkpoint / "bundle"
        converted = True
    else:
        problems = verify_artifacts(bundle, manifest)
        if problems:
            raise ValueError(f"worker checkpoint is corrupt: {problems[0]}")
        _check_conversion_recipe(manifest, job)
        manifest = _reconcile_manifest(
            bundle,
            manifest,
            job,
            discovery,
            source_available=source_path is not None,
        )
        conversion = _conversion_artifacts(bundle, manifest)

    if "card" in job.requested_stages and not manifest.artifacts.cards:
        if job.card is None or card_prompt is None:
            raise ValueError("card stage requires its approved recipe and prompt")
        _emit_stage(on_stage_event, "started", "card")
        card_generated = _run_card(
            checkpoint,
            bundle,
            job,
            client=card_client,
            client_factory=card_client_factory,
            prompt=card_prompt,
            allow_retry=allow_card_retry,
            on_stage_event=on_stage_event,
        )
        manifest = load_manifest(persisted)
        _emit_stage(on_stage_event, "checkpointed", "card")

    manifest, results_harvested = _finish_bundle(
        job, bundle, manifest, conversion, on_stage_event
    )
    return WorkerResult(
        checkpoint,
        bundle,
        manifest,
        conversion,
        converted,
        card_generated,
        results_harvested,
    )


def _finish_bundle(
    job: ApprovedJob,
    bundle: Path,
    manifest: PaperManifest,
    conversion: ConversionArtifacts | None,
    on_stage_event: StageObserver | None,
) -> tuple[PaperManifest, bool]:
    persisted = manifest_path(bundle, job.slug)
    results_harvested = False
    if "results" in job.requested_stages and not any(
        item.path == "results/INDEX.md" for item in manifest.artifacts.results
    ):
        from .results import harvest_one

        _emit_stage(on_stage_event, "started", "results")

        harvest_one(
            bundle,
            job.slug,
            force=True,
            allowed_images=conversion.images if conversion is not None else None,
        )
        results_harvested = True
        _emit_stage(on_stage_event, "checkpointed", "results")
        manifest = load_manifest(persisted)

    manifest = refresh_artifacts(
        bundle,
        manifest,
        last_outcome="complete" if manifest.status.complete else None,
    )
    write_manifest(persisted, manifest)
    problems = verify_artifacts(bundle, manifest)
    if problems:
        raise ValueError(f"worker bundle validation failed: {problems[0]}")
    return manifest, results_harvested


def revalidate_saved_card(
    checkpoint: Path,
    job: ApprovedJob,
    discovery: DiscoveryProvenance,
    *,
    source_path: Path,
    prompt: str,
) -> None:
    """Finish an existing exact-job checkpoint using only its latest saved response."""
    if "card" not in job.requested_stages or job.card is None:
        raise ValueError("approved job has no card stage")
    _check_card_prompt(prompt, job.card)
    _verify_input(source_path, job)
    progress = _load_progress(checkpoint)
    if progress.job != job:
        raise ValueError("card response checkpoint belongs to a different approved job")
    manifest = progress.manifest
    if manifest is None or not manifest.status.converted:
        raise ValueError("card response checkpoint has no completed conversion")
    if manifest.bibliography != job.bibliography or manifest.discovery != discovery:
        raise ValueError("card response checkpoint does not match the accepted input")
    _check_conversion_recipe(manifest, job)
    bundle = checkpoint / "bundle"
    conversion = _conversion_artifacts(bundle, manifest)
    if conversion.markdown != bundle / f"{job.slug}.md":
        raise ValueError("card response checkpoint has the wrong Markdown input")
    responses = _response_paths(checkpoint)
    if not responses:
        raise ValueError("card response checkpoint has no saved card response")
    response = responses[-1]
    markdown = conversion.markdown.read_text(encoding="utf-8")
    _publish_response(response, bundle, job, prompt, markdown)
    _response_error(response).unlink(missing_ok=True)
    manifest, _ = _finish_bundle(
        job, bundle, load_manifest(manifest_path(bundle, job.slug)), conversion, None
    )
    if not manifest.status.complete:
        raise ValueError("card revalidation did not produce a complete worker bundle")


def publish_local(result: WorkerResult, destination: Path) -> str | None:
    """Atomically publish one complete bundle and remove its successful checkpoint."""
    if not result.manifest.status.complete:
        raise ValueError("incomplete worker bundle cannot be published")
    problems = verify_artifacts(result.bundle, result.manifest)
    if problems:
        raise ValueError(f"worker bundle validation failed: {problems[0]}")

    previous = result.checkpoint / "previous-bundle"
    if previous.exists():
        raise FileExistsError("worker checkpoint already contains a previous bundle")
    if destination.exists():
        os.replace(destination, previous)
    try:
        os.replace(result.bundle, destination)
    except BaseException:
        if previous.exists():
            os.replace(previous, destination)
        raise

    try:
        shutil.rmtree(result.checkpoint)
    except OSError as exc:
        return str(exc).replace("\n", " ")
    return None
