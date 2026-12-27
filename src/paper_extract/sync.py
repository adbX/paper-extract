"""Transactional source planning and single-paper orchestration."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import sys
import time
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path
from typing import Any, TYPE_CHECKING

from rich.console import Console

from . import worker
from .catalog import (
    AttachmentState,
    Bibliography,
    CreatorState,
    FileFingerprint,
    IdentifierState,
    TagState,
    prepend_frontmatter,
    write_frontmatter,
)
from .jobs import (
    JOB_SCHEMA_VERSION,
    ApprovedJob,
    CardRecipe,
    ConversionRecipe,
    JobStage,
    finalize_job,
)
from .manifest import (
    MANIFEST_SCHEMA_VERSION,
    ArtifactInventory,
    ConversionProvenance,
    DiscoveryProvenance,
    ManifestStatus,
    PaperManifest,
    SelectedDocument,
    SourceIdentity,
    content_fingerprint,
    load_manifest,
    manifest_path,
    record_markdown_artifact,
    refresh_artifacts,
    sha256_text,
    write_manifest,
)
from .selections import (
    AttachmentSelection,
    load_selections,
    save_selection,
    zotero_identity,
)
from .convert import ConversionArtifacts, ConversionOptions, convert_one, sanitize_stem

if TYPE_CHECKING:
    from .config import Config
    from .coordinator import Remote


@dataclass(frozen=True, slots=True)
class PaperSource:
    kind: str
    identity: str
    path: Path | None
    slug_hint: str
    bibliography: Bibliography
    current_fingerprint: FileFingerprint | None
    attachments: tuple[AttachmentState, ...]
    primary_attachment_key: str | None
    attachment_resolution: str | None
    server_id: str | None = None
    library_type: str | None = None
    library_id: int | None = None
    item_key: str | None = None
    item_version: int | None = None
    item_type: str | None = None


@dataclass(frozen=True, slots=True)
class PlannedPaper:
    source: PaperSource
    slug: str
    destination: Path
    existing: PaperManifest | None


@dataclass(frozen=True, slots=True)
class SyncPlan:
    papers: tuple[PlannedPaper, ...]


@dataclass(frozen=True, slots=True)
class PublishedPaper:
    state: PaperManifest
    conversion: ConversionArtifacts


def fingerprint_file(path: Path) -> FileFingerprint:
    """Hash one stable nonempty regular file and retain cheap identity fields."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
                raise ValueError("source is not a nonempty regular file")
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
            after = os.fstat(source.fileno())
        current = path.stat()
    except OSError:
        raise OSError("cannot fingerprint source") from None

    expected = (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    if expected != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ) or expected != (
        current.st_dev,
        current.st_ino,
        current.st_size,
        current.st_mtime_ns,
    ):
        raise OSError("source changed while being fingerprinted")
    return FileFingerprint(
        sha256=digest.hexdigest(),
        size=before.st_size,
        mtime_ns=before.st_mtime_ns,
        device=before.st_dev,
        inode=before.st_ino,
    )


def _same_file(path: Path, fingerprint: FileFingerprint) -> bool:
    try:
        current = path.stat()
    except OSError:
        return False
    return (
        current.st_dev,
        current.st_ino,
        current.st_size,
        current.st_mtime_ns,
    ) == (
        fingerprint.device,
        fingerprint.inode,
        fingerprint.size,
        fingerprint.mtime_ns,
    )


def safe_error(exc: BaseException, private_path: Path | None = None) -> str:
    """Return a useful one-line error without exposing a source path."""
    message = str(exc) or type(exc).__name__
    if private_path is not None:
        for value in {str(private_path), str(private_path.absolute())}:
            message = message.replace(value, "<source>")
    return message.replace("\n", " ")


def manual_identity(path: Path, *, workspace: Path) -> str:
    relative = Path(os.path.relpath(path.absolute(), workspace.absolute())).as_posix()
    return f"manual:{relative}"


def manual_source(path: Path, *, workspace: Path) -> PaperSource:
    """Create one manual-inbox source without importing ZotMD or Marker."""
    absolute = path.absolute()
    fingerprint = fingerprint_file(absolute)
    bibliography = Bibliography(title=path.stem)
    attachment = AttachmentState(
        key=None,
        filename=path.name,
        content_type="application/pdf",
        link_mode="manual",
        availability="available",
        path=str(absolute),
        fingerprint=fingerprint,
        local_size=fingerprint.size,
        local_mtime_ns=fingerprint.mtime_ns,
        local_device=fingerprint.device,
        local_inode=fingerprint.inode,
    )
    return PaperSource(
        kind="manual",
        identity=manual_identity(absolute, workspace=workspace),
        path=absolute,
        slug_hint=path.stem,
        bibliography=bibliography,
        current_fingerprint=fingerprint,
        attachments=(attachment,),
        primary_attachment_key=None,
        attachment_resolution=None,
    )


def scan_manual_sources(workspace: Path, pdfs_dir: Path) -> tuple[PaperSource, ...]:
    return tuple(
        manual_source(path, workspace=workspace)
        for path in sorted(pdfs_dir.glob("*.pdf"))
    )


def existing_output_complete(
    destination: Path, *, slug: str, source_identity: str
) -> bool:
    """Return whether an existing directory is converted and owned by this source."""
    path = manifest_path(destination, slug)
    if not destination.is_dir() or not path.is_file():
        return False
    manifest = load_manifest(path)
    markdown = manifest.artifacts.markdown
    metadata_file = manifest.artifacts.metadata
    if (
        manifest.slug != slug
        or manifest.source.canonical_id != source_identity
        or not manifest.status.converted
        or markdown is None
        or metadata_file is None
    ):
        return False
    return (destination / markdown.path).is_file() and (
        destination / metadata_file.path
    ).is_file()


def _existing_states(out_dir: Path) -> dict[str, PaperManifest]:
    manifests: dict[str, PaperManifest] = {}
    if not out_dir.is_dir():
        return manifests
    for paper_dir in sorted(
        path
        for path in out_dir.iterdir()
        if path.is_dir() and not path.name.startswith(".paper-extract-")
    ):
        path = manifest_path(paper_dir, paper_dir.name)
        if not path.exists():
            continue
        manifest = load_manifest(path)
        if manifest.slug != paper_dir.name:
            raise ValueError(f"manifest slug does not match directory: {path}")
        identity = manifest.source.canonical_id
        if identity in manifests:
            raise ValueError(f"duplicate source identity in manifests: {identity}")
        manifests[identity] = manifest
    return manifests


def plan_sources(
    sources: Sequence[PaperSource],
    out_dir: Path,
    *,
    retained_slugs: dict[str, str] | None = None,
) -> SyncPlan:
    """Assign stable slugs and reject collisions before expensive operations."""
    existing = _existing_states(out_dir)
    retained = retained_slugs or {}
    used = {manifest.slug: identity for identity, manifest in existing.items()}
    for identity, slug in retained.items():
        if identity not in existing:
            owner = used.setdefault(slug, identity)
            if owner != identity:
                raise ValueError(
                    f"retained slug {slug!r} collides for {owner!r} and {identity!r}"
                )
    seen_identities: set[str] = set()
    planned: list[PlannedPaper] = []

    for source in sorted(sources, key=lambda value: (value.kind, value.identity)):
        if source.identity in seen_identities:
            raise ValueError(f"duplicate source identity: {source.identity}")
        seen_identities.add(source.identity)
        prior = existing.get(source.identity)
        slug = (
            prior.slug
            if prior
            else retained.get(source.identity, sanitize_stem(source.slug_hint))
        )
        owner = used.get(slug)
        if owner is not None and owner != source.identity:
            key = source.bibliography.zotero_key
            if source.kind != "zotero" or not key:
                raise ValueError(
                    f"source slug {slug!r} collides for {owner!r} and {source.identity!r}"
                )
            slug = f"{slug}-{sanitize_stem(key)}"
            owner = used.get(slug)
            if owner is not None and owner != source.identity:
                raise ValueError(
                    f"source slug remains ambiguous after key suffix: {slug}"
                )

        destination = out_dir / slug
        if destination.exists() and prior is None:
            raise ValueError(
                f"output already exists without matching state: {destination}"
            )
        used[slug] = source.identity
        planned.append(
            PlannedPaper(
                source=source,
                slug=slug,
                destination=destination,
                existing=prior,
            )
        )
    return SyncPlan(tuple(planned))


def _package_version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def _source_identity(source: PaperSource) -> SourceIdentity:
    return SourceIdentity(
        kind=source.kind,  # type: ignore[arg-type]
        canonical_id=source.identity,
        library_type=source.library_type,
        library_id=source.library_id,
        item_key=source.item_key,
        item_type=source.item_type,
    )


def _discovery_provenance(source: PaperSource) -> DiscoveryProvenance:
    attachment_version = next(
        (
            attachment.local_version
            for attachment in source.attachments
            if attachment.key == source.primary_attachment_key
        ),
        None,
    )
    return DiscoveryProvenance(
        server_id=source.server_id,
        item_version=source.item_version,
        attachment_version=attachment_version,
    )


def _completed_state(
    planned: PlannedPaper,
    stage: Path,
    conversion: ConversionArtifacts,
    options: ConversionOptions,
) -> PaperManifest:
    source = planned.source
    if source.path is None or source.current_fingerprint is None:
        raise ValueError("conversion source is unavailable")
    manifest = PaperManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        source=_source_identity(source),
        discovery=_discovery_provenance(source),
        slug=planned.slug,
        bibliography=source.bibliography,
        document=SelectedDocument(
            attachment_key=source.primary_attachment_key,
            fingerprint=content_fingerprint(source.current_fingerprint),
        ),
        artifacts=ArtifactInventory(markdown=None, metadata=None),
        status=ManifestStatus(
            source_available=True,
            converted=True,
            complete=False,
            stale=False,
            unresolved=True,
            active=True,
            last_outcome="converted; complete bundle pending",
        ),
        conversion=ConversionProvenance(
            settings=options.state_values(),
            marker_version=_package_version("marker-pdf"),
            paper_extract_version=_package_version("paper-extract"),
        ),
    )
    return refresh_artifacts(stage, manifest)


def pending_state(planned: PlannedPaper, *, reason: str) -> PaperManifest:
    """Build a portable unresolved manifest without inventing source bytes."""
    source = planned.source
    return PaperManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        source=_source_identity(source),
        discovery=_discovery_provenance(source),
        slug=planned.slug,
        bibliography=source.bibliography,
        document=None,
        artifacts=ArtifactInventory(markdown=None, metadata=None),
        status=ManifestStatus(
            source_available=(
                source.path is not None and source.current_fingerprint is not None
            ),
            converted=False,
            complete=False,
            stale=False,
            unresolved=True,
            active=True,
            last_outcome=reason,
        ),
        conversion=ConversionProvenance(settings=()),
    )


def publish_pending_paper(planned: PlannedPaper, *, reason: str) -> PaperManifest:
    """Publish one unresolved manifest without inventing artifacts."""
    if planned.existing is not None or planned.destination.exists():
        raise FileExistsError(f"paper output already exists for slug {planned.slug!r}")
    stage = _new_stage(planned.destination)
    try:
        manifest = pending_state(planned, reason=reason)
        write_manifest(manifest_path(stage, planned.slug), manifest)
        os.replace(stage, planned.destination)
        return manifest
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _convert_in_stage(
    planned: PlannedPaper,
    stage: Path,
    converter: object,
    options: ConversionOptions,
) -> tuple[PaperManifest, ConversionArtifacts]:
    source = planned.source
    if source.path is None or source.current_fingerprint is None:
        raise ValueError("conversion source is unavailable")
    if not _same_file(source.path, source.current_fingerprint):
        raise OSError("source changed after discovery")
    try:
        conversion = convert_one(converter, source.path, stage, planned.slug)
    except Exception as exc:
        raise RuntimeError(
            f"conversion failed: {safe_error(exc, source.path)}"
        ) from None
    if not _same_file(source.path, source.current_fingerprint):
        raise OSError("source changed during conversion")
    prepend_frontmatter(
        conversion.markdown,
        source.bibliography,
        stale=False,
    )
    return _completed_state(planned, stage, conversion, options), conversion


def _new_stage(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    return Path(
        tempfile.mkdtemp(
            prefix=f".paper-extract-{destination.name}-",
            dir=destination.parent,
        )
    )


def _published_conversion(
    conversion: ConversionArtifacts, stage: Path, destination: Path
) -> ConversionArtifacts:
    return ConversionArtifacts(
        markdown=destination / conversion.markdown.relative_to(stage),
        metadata=destination / conversion.metadata.relative_to(stage),
        images=tuple(
            destination / image.relative_to(stage) for image in conversion.images
        ),
        pages=conversion.pages,
        figures=conversion.figures,
    )


def publish_new_paper(
    planned: PlannedPaper,
    *,
    converter: object,
    options: ConversionOptions,
) -> PublishedPaper:
    """Publish a new paper only after all required files and state are complete."""
    if planned.existing is not None or planned.destination.exists():
        raise FileExistsError(f"paper output already exists: {planned.destination}")
    stage = _new_stage(planned.destination)
    try:
        state, conversion = _convert_in_stage(planned, stage, converter, options)
        write_manifest(manifest_path(stage, planned.slug), state)
        os.replace(stage, planned.destination)
        return PublishedPaper(
            state,
            _published_conversion(conversion, stage, planned.destination),
        )
    finally:
        if stage.exists():
            shutil.rmtree(stage)


CardOperation = Callable[[Path, str], Path]


def _refresh_message(
    slug: str, card_operation: CardOperation | None, harvest_results: bool
) -> str:
    phases = ["conversion"]
    omitted = []
    if card_operation is not None:
        phases.append("card")
    else:
        omitted.append("cards")
    if harvest_results:
        phases.append("curated results")
    else:
        omitted.append("results")
    message = f"Refreshing {slug} rebuilds {', '.join(phases)}."
    if omitted:
        message += f" Existing {' and '.join(omitted)} are not retained."
    return message


def refresh_paper(
    planned: PlannedPaper,
    *,
    converter: object,
    options: ConversionOptions,
    card_operation: CardOperation | None = None,
    harvest_results: bool = True,
    console: Console | None = None,
) -> PublishedPaper:
    """Build a replacement; phases omitted by the caller are not retained."""
    output = console or Console()
    backup = planned.destination.parent / f".paper-extract-{planned.slug}-backup"
    if backup.exists():
        if planned.destination.exists():
            shutil.rmtree(backup)
        else:
            os.replace(backup, planned.destination)
            raise RuntimeError("restored an interrupted refresh; rerun the operation")
    if planned.existing is None or not planned.destination.is_dir():
        raise FileNotFoundError(f"paper output does not exist for {planned.slug!r}")
    output.print(
        f"[yellow]{_refresh_message(planned.slug, card_operation, harvest_results)}[/]"
    )
    stage = _new_stage(planned.destination)

    try:
        state, conversion = _convert_in_stage(planned, stage, converter, options)
        manifest_file = manifest_path(stage, planned.slug)
        write_manifest(manifest_file, state)
        if card_operation is not None:
            card_operation(stage, planned.slug)
        if harvest_results:
            from .results import harvest_one

            harvest_one(
                stage,
                planned.slug,
                force=True,
                allowed_images=conversion.images,
            )
        state = refresh_artifacts(
            stage,
            load_manifest(manifest_file),
            last_outcome="complete" if card_operation and harvest_results else None,
        )
        write_manifest(manifest_file, state)

        os.replace(planned.destination, backup)
        try:
            os.replace(stage, planned.destination)
        except BaseException:
            os.replace(backup, planned.destination)
            raise
        try:
            shutil.rmtree(backup)
        except OSError:
            output.print(
                f"[yellow]Refresh completed, but the old backup for {planned.slug} "
                "could not be removed.[/]"
            )
        return PublishedPaper(
            state,
            _published_conversion(conversion, stage, planned.destination),
        )
    finally:
        if stage.exists():
            shutil.rmtree(stage)


ZOTERO_INSTALL_COMMAND = (
    "uv tool install 'paper-extract[zotero] @ "
    "git+https://github.com/adbX/paper-extract.git'"
)


def _year(publication_date: str | None) -> int | None:
    if publication_date is None:
        return None
    match = re.match(r"\s*(\d{4})", publication_date)
    return int(match.group(1)) if match else None


def _zotero_fingerprint(value: Any) -> FileFingerprint:
    return FileFingerprint(
        sha256=value.sha256,
        md5=value.md5,
        size=value.size,
        mtime_ns=value.mtime_ns,
        device=value.device,
        inode=value.inode,
    )


def _zotero_reason(paper: Any, *, resolved_multiple: bool = False) -> str:
    codes = {
        diagnostic.code
        for diagnostic in paper.diagnostics
        if diagnostic.blocking
        and not (resolved_multiple and diagnostic.code == "multiple-pdf-candidates")
    }
    if not paper.pdf_attachments:
        codes.add("no-pdf-attachment")
    return ", ".join(sorted(codes)) or "no unambiguous local PDF"


def _selected_pdf(
    paper: Any, selections: dict[str, str]
) -> tuple[Any | None, str | None]:
    identity = zotero_identity(paper.library_type, paper.library_id, paper.key)
    selected_key = selections.get(identity)
    if selected_key is not None:
        selected = next(
            (
                attachment
                for attachment in paper.pdf_attachments
                if attachment.key == selected_key
            ),
            None,
        )
        if selected is None:
            return None, "selected-attachment-missing"
        paper_reason = _zotero_reason(paper, resolved_multiple=True)
        if paper_reason != "no unambiguous local PDF":
            return None, paper_reason
        if not selected.conversion_eligible:
            codes = sorted(
                diagnostic.code
                for diagnostic in selected.diagnostics
                if diagnostic.blocking
            )
            return None, ", ".join(codes) or "selected-attachment-ineligible"
        return selected, None
    if len(paper.pdf_attachments) == 1 and paper.primary_pdf is not None:
        return paper.primary_pdf, None
    return None, _zotero_reason(paper)


def zotero_source(paper: Any, selections: dict[str, str] | None = None) -> PaperSource:
    """Translate one public ZotMD paper record and explicit attachment choice."""
    primary, reason = _selected_pdf(paper, selections or {})
    fingerprint = None
    path = None
    if primary is not None:
        try:
            fingerprint = _zotero_fingerprint(primary.fingerprint())
            path = primary.path
        except (OSError, ValueError) as exc:
            reason = f"fingerprint-failed: {safe_error(exc, primary.path)}"

    attachments = []
    for attachment in paper.pdf_attachments:
        attachment_fingerprint = (
            fingerprint if primary is attachment and fingerprint is not None else None
        )
        availability = getattr(
            attachment.availability, "value", attachment.availability
        )
        attachments.append(
            AttachmentState(
                key=attachment.key,
                filename=attachment.filename,
                content_type=attachment.content_type,
                link_mode=attachment.link_mode,
                availability=str(availability),
                path=str(attachment.path) if attachment.path is not None else None,
                diagnostics=tuple(
                    diagnostic.code for diagnostic in attachment.diagnostics
                ),
                fingerprint=attachment_fingerprint,
                local_version=attachment.version,
                parent_key=attachment.parent_key,
                title=attachment.title,
                enclosure_uri=attachment.enclosure_uri,
                zotero_md5=attachment.zotero_md5,
                zotero_mtime=attachment.zotero_mtime,
                local_size=attachment.local_size,
                local_mtime_ns=attachment.local_mtime_ns,
                local_device=attachment.local_device,
                local_inode=attachment.local_inode,
            )
        )

    creators = tuple(
        CreatorState(
            creator_type=creator.creator_type,
            first_name=creator.first_name or "",
            last_name=creator.last_name or "",
            name=creator.name or "",
        )
        for creator in paper.creators
    )
    authors = tuple(
        creator.display_name
        for creator in paper.creators
        if creator.creator_type in {"author", "bookAuthor"} and creator.display_name
    )
    identifiers = tuple(
        IdentifierState(
            kind=identifier.kind,
            raw=identifier.raw,
            normalized=identifier.normalized,
            aliases=identifier.aliases,
            source=identifier.source,
        )
        for identifier in paper.identifiers
    )
    doi = next(
        (
            identifier.raw
            for identifier in paper.identifiers
            if identifier.kind == "doi"
        ),
        None,
    )
    bibliography = Bibliography(
        title=paper.title,
        authors=authors,
        creators=creators,
        publication_date=paper.publication_date,
        year=_year(paper.publication_date),
        venue_fields=paper.venues,
        venue=paper.venue,
        url=paper.url,
        doi=doi,
        citation_key=paper.citation_key,
        zotero_key=paper.key,
        zotero_uri=paper.zotero_uri,
        tags=tuple(TagState(tag.name, tag.type) for tag in paper.tags),
        collection_keys=paper.collection_keys,
        identifiers=identifiers,
    )
    return PaperSource(
        kind="zotero",
        identity=zotero_identity(paper.library_type, paper.library_id, paper.key),
        path=path,
        slug_hint=paper.citation_key or paper.key,
        bibliography=bibliography,
        current_fingerprint=fingerprint,
        attachments=tuple(attachments),
        primary_attachment_key=primary.key if path is not None else None,
        attachment_resolution=reason,
        server_id=paper.server_id,
        library_type=paper.library_type,
        library_id=paper.library_id,
        item_key=paper.key,
        item_version=paper.version,
        item_type=paper.item_type,
    )


def _zotero_papers() -> tuple[Any, ...]:
    try:
        import zotmd
    except ModuleNotFoundError as exc:
        if exc.name != "zotmd":
            raise
        raise SystemExit(
            "error: Zotero discovery requires paper-extract[zotero]. "
            f"Install it with: {ZOTERO_INSTALL_COMMAND}"
        ) from exc
    return tuple(zotmd.iter_papers())


def scan_zotero_sources(selection_path: Path) -> tuple[PaperSource, ...]:
    """Read one complete all-library snapshot and apply explicit PDF choices."""
    selections = load_selections(selection_path)
    return tuple(zotero_source(paper, selections) for paper in _zotero_papers())


def select_attachment(config: Config, item_key: str, attachment_key: str) -> None:
    """Validate and persist one Zotero parent-to-PDF selection without mutation."""
    if config.zotero is None:
        raise SystemExit("error: select-attachment requires a [zotero] configuration")
    papers = [paper for paper in _zotero_papers() if paper.key == item_key]
    if len(papers) != 1:
        raise SystemExit(f"error: Zotero item key {item_key!r} was not found")
    paper = papers[0]
    attachments = [
        attachment
        for attachment in paper.pdf_attachments
        if attachment.key == attachment_key
    ]
    if len(attachments) != 1:
        raise SystemExit(
            f"error: attachment {attachment_key!r} is not a PDF child of {item_key!r}"
        )
    if not attachments[0].conversion_eligible:
        codes = ", ".join(
            sorted(
                diagnostic.code
                for diagnostic in attachments[0].diagnostics
                if diagnostic.blocking
            )
        )
        raise SystemExit(
            f"error: attachment {attachment_key!r} is not conversion eligible"
            + (f": {codes}" if codes else "")
        )
    selection = AttachmentSelection(
        zotero_identity(paper.library_type, paper.library_id, paper.key),
        attachment_key,
    )
    destination = Path(config.zotero.attachment_selections)
    save_selection(destination, selection)
    Console().print(
        f"Selected {attachment_key} for {selection.paper_id} -> {destination.resolve()}"
    )


def _without_duplicate_manual_sources(
    sources: Sequence[PaperSource],
) -> tuple[tuple[PaperSource, ...], int]:
    zotero_hashes = {
        source.current_fingerprint.sha256
        for source in sources
        if source.kind == "zotero" and source.current_fingerprint is not None
    }
    retained = tuple(
        source
        for source in sources
        if not (
            source.kind == "manual"
            and source.current_fingerprint is not None
            and source.current_fingerprint.sha256 in zotero_hashes
        )
    )
    return retained, len(sources) - len(retained)


def _discover_sources(
    config: Config,
    *,
    workspace: Path,
    pdfs_dir: Path,
    source_ids: tuple[str, ...],
    console: Console,
) -> tuple[tuple[PaperSource, ...], int]:
    sources = list(
        scan_zotero_sources(Path(config.zotero.attachment_selections))
        if config.zotero is not None
        else ()
    )
    requested = set(source_ids)
    discovery_failures = 0
    for pdf in sorted(pdfs_dir.glob("*.pdf")):
        if requested and manual_identity(pdf, workspace=workspace) not in requested:
            continue
        try:
            sources.append(manual_source(pdf, workspace=workspace))
        except Exception as exc:  # noqa: BLE001 - report every selected source
            discovery_failures += 1
            console.print(
                f"[red]FAILED[/] {sanitize_stem(pdf.stem)}: {safe_error(exc, pdf)}"
            )
    return tuple(sources), discovery_failures


def _select_sources(
    sources: Sequence[PaperSource], source_ids: tuple[str, ...]
) -> tuple[PaperSource, ...]:
    if not source_ids:
        return tuple(sources)
    discovered: dict[str, PaperSource] = {}
    for source in sources:
        if source.identity in discovered:
            raise ValueError(f"duplicate source identity: {source.identity}")
        discovered[source.identity] = source
    requested = tuple(dict.fromkeys(source_ids))
    missing = tuple(identity for identity in requested if identity not in discovered)
    if missing:
        raise ValueError(
            "requested source identity was not discovered or eligible: "
            + ", ".join(missing)
        )
    return tuple(discovered[identity] for identity in requested)


def _reconcile_existing(planned: PlannedPaper) -> PaperManifest:
    manifest = planned.existing
    if manifest is None:
        raise ValueError("cannot reconcile paper without an existing manifest")
    source = planned.source
    available = source.path is not None and source.current_fingerprint is not None
    stale = manifest.status.stale
    if manifest.status.converted and manifest.document and source.current_fingerprint:
        stale = (
            manifest.document.fingerprint.sha256 != source.current_fingerprint.sha256
        )
    outcome = (
        source.attachment_resolution or "source unavailable"
        if not available
        else "source changed"
        if stale
        else "source unchanged"
    )
    document = manifest.document
    if available and not stale and source.current_fingerprint is not None:
        document = SelectedDocument(
            source.primary_attachment_key,
            content_fingerprint(source.current_fingerprint),
        )
    updated = replace(
        manifest,
        source=_source_identity(source),
        discovery=_discovery_provenance(source),
        bibliography=source.bibliography,
        document=document,
        status=replace(
            manifest.status,
            source_available=available,
            stale=stale,
            unresolved=not manifest.status.complete,
            active=True,
            last_outcome=outcome,
        ),
    )
    if updated == manifest:
        return manifest

    markdown_path = (
        planned.destination / manifest.artifacts.markdown.path
        if manifest.status.converted and manifest.artifacts.markdown is not None
        else None
    )
    previous_markdown = markdown_path.read_bytes() if markdown_path else None
    if markdown_path is not None:
        write_frontmatter(markdown_path, updated.bibliography, stale=stale)
        updated = record_markdown_artifact(planned.destination, updated)
    try:
        write_manifest(manifest_path(planned.destination, planned.slug), updated)
    except BaseException:
        if markdown_path is not None and previous_markdown is not None:
            from .catalog import atomic_write

            atomic_write(markdown_path, previous_markdown)
        raise
    return updated


def _mark_inactive(out_dir: Path, manifest: PaperManifest) -> PaperManifest:
    updated = replace(
        manifest,
        status=replace(
            manifest.status,
            source_available=False,
            active=False,
            last_outcome="source inactive",
        ),
    )
    if updated != manifest:
        write_manifest(manifest_path(out_dir / manifest.slug, manifest.slug), updated)
    return updated


@dataclass(frozen=True, slots=True)
class _SyncWork:
    convert: tuple[PlannedPaper, ...]
    pending: tuple[PlannedPaper, ...]
    refresh: tuple[PlannedPaper, ...]
    stale: tuple[PlannedPaper, ...]
    ready: tuple[PlannedPaper, ...]
    inactive: tuple[PaperManifest, ...]
    cards: tuple[PlannedPaper, ...]
    results: tuple[PlannedPaper, ...]
    duplicates: int


def _build_work(
    sources: Sequence[PaperSource],
    out_dir: Path,
    *,
    refresh_changed: bool,
    generate_cards: bool,
    harvest_results: bool,
    duplicates: int,
    retained_slugs: dict[str, str] | None = None,
    mark_inactive: bool = True,
) -> _SyncWork:
    planned = plan_sources(sources, out_dir, retained_slugs=retained_slugs).papers
    active_identities = {paper.source.identity for paper in planned}
    inactive = (
        tuple(
            state
            for identity, state in _existing_states(out_dir).items()
            if identity not in active_identities
        )
        if mark_inactive
        else ()
    )
    convert: list[PlannedPaper] = []
    pending: list[PlannedPaper] = []
    refresh: list[PlannedPaper] = []
    stale: list[PlannedPaper] = []
    ready: list[PlannedPaper] = []
    for paper in planned:
        available = (
            paper.source.path is not None
            and paper.source.current_fingerprint is not None
        )
        if paper.existing is None or not paper.existing.status.converted:
            (convert if available else pending).append(paper)
            continue
        changed = (
            paper.existing.document is not None
            and paper.source.current_fingerprint is not None
            and paper.existing.document.fingerprint.sha256
            != paper.source.current_fingerprint.sha256
        )
        known_stale = changed or (not available and paper.existing.status.stale)
        if known_stale and refresh_changed and available:
            refresh.append(paper)
        elif known_stale:
            stale.append(paper)
        else:
            ready.append(paper)

    cards = (
        tuple(convert)
        + tuple(refresh)
        + tuple(
            paper
            for paper in ready
            if paper.existing is not None and not paper.existing.artifacts.cards
        )
        if generate_cards
        else ()
    )
    results = (
        tuple(convert)
        + tuple(refresh)
        + tuple(
            paper
            for paper in ready
            if paper.existing is not None
            and not any(
                item.path == "results/INDEX.md"
                for item in paper.existing.artifacts.results
            )
        )
        if harvest_results
        else ()
    )
    return _SyncWork(
        convert=tuple(convert),
        pending=tuple(pending),
        refresh=tuple(refresh),
        stale=tuple(stale),
        ready=tuple(ready),
        inactive=inactive,
        cards=cards,
        results=results,
        duplicates=duplicates,
    )


@dataclass(frozen=True, slots=True)
class _LocalJob:
    paper: PlannedPaper
    job: ApprovedJob
    seed: worker.CheckpointProgress | None
    existing_bundle: Path | None
    retry_card: bool
    provider_request: bool
    action: str


@dataclass(frozen=True, slots=True)
class _RecoveredLocal:
    paper: PlannedPaper
    progress: worker.CheckpointProgress


def _document_for(paper: PlannedPaper):
    if paper.source.current_fingerprint is not None:
        return content_fingerprint(paper.source.current_fingerprint)
    if paper.existing is not None and paper.existing.document is not None:
        return paper.existing.document.fingerprint
    return None


def _conversion_recipe(
    options: ConversionOptions, manifest: PaperManifest | None
) -> ConversionRecipe:
    if manifest is not None and manifest.status.converted:
        provenance = manifest.conversion
        return ConversionRecipe(
            settings=provenance.settings,
            marker_version=provenance.marker_version,
            paper_extract_version=provenance.paper_extract_version,
        )
    return ConversionRecipe(
        settings=options.state_values(),
        marker_version=_package_version("marker-pdf"),
        paper_extract_version=_package_version("paper-extract"),
    )


def _plan_local_jobs(
    work: _SyncWork,
    checkpoints: tuple[worker.CheckpointProgress, ...],
    *,
    options: ConversionOptions,
    card_model: str,
    card_max_tokens: int,
    card_max_retries: int,
    prompt: str | None,
) -> tuple[tuple[_LocalJob, ...], tuple[_RecoveredLocal, ...], int]:
    converting = {paper.source.identity for paper in work.convert}
    refreshing = {paper.source.identity for paper in work.refresh}
    carding = {paper.source.identity for paper in work.cards}
    harvesting = {paper.source.identity for paper in work.results}
    ordered: dict[str, PlannedPaper] = {}
    for paper in (*work.convert, *work.refresh, *work.ready):
        ordered.setdefault(paper.source.identity, paper)

    plans: list[_LocalJob] = []
    recovered: list[_RecoveredLocal] = []
    deferred = 0
    for identity, paper in ordered.items():
        document = _document_for(paper)
        if document is None:
            continue
        progress = worker.find_checkpoint(
            checkpoints,
            canonical_id=identity,
            document_sha256=document.sha256,
        )
        progress_manifest = progress.manifest if progress is not None else None
        stages: list[JobStage] = []
        if identity in converting or identity in refreshing:
            stages.append("conversion")
        if identity in carding:
            stages.append("card")
        if identity in harvesting:
            stages.append("results")

        if progress_manifest is not None and progress_manifest.status.converted:
            if "conversion" in stages:
                stages.remove("conversion")
            if progress_manifest.artifacts.cards and "card" in stages:
                stages.remove("card")
            if (
                any(
                    item.path == "results/INDEX.md"
                    for item in progress_manifest.artifacts.results
                )
                and "results" in stages
            ):
                stages.remove("results")

        if not stages:
            if (
                progress is not None
                and progress_manifest is not None
                and progress_manifest.status.complete
            ):
                recovered.append(_RecoveredLocal(paper, progress))
            elif progress is not None and progress_manifest is not None:
                deferred += 1
            continue

        conversion_manifest = (
            progress_manifest
            if progress_manifest is not None and progress_manifest.status.converted
            else paper.existing
            if "conversion" not in stages
            else None
        )
        card_recipe = None
        if "card" in stages:
            if prompt is None:
                raise ValueError("card work has no prompt")
            card_recipe = CardRecipe(
                model=card_model,
                prompt_sha256=sha256_text(prompt),
                request_settings=(("max_tokens", card_max_tokens),),
                max_retries=card_max_retries,
            )
        job = finalize_job(
            ApprovedJob(
                schema_version=JOB_SCHEMA_VERSION,
                job_id="",
                source=_source_identity(paper.source),
                slug=paper.slug,
                bibliography=paper.source.bibliography,
                attachment_key=paper.source.primary_attachment_key,
                document=document,
                requested_stages=tuple(stages),
                conversion=_conversion_recipe(options, conversion_manifest),
                card=card_recipe,
            )
        )
        response_state = worker.card_response_state(progress, card_recipe)
        plans.append(
            _LocalJob(
                paper=paper,
                job=job,
                seed=progress,
                existing_bundle=(
                    paper.destination
                    if paper.destination.is_dir()
                    and "conversion" not in stages
                    and progress is None
                    else None
                ),
                retry_card=response_state == "invalid",
                provider_request=(
                    card_recipe is not None and response_state != "received"
                ),
                action=(
                    "refresh"
                    if identity in refreshing
                    else "resume"
                    if progress is not None or paper.existing is not None
                    else "new"
                ),
            )
        )
    return tuple(plans), tuple(recovered), deferred


def _print_plan(
    console: Console,
    work: _SyncWork,
    jobs: tuple[_LocalJob, ...],
    recovered: tuple[_RecoveredLocal, ...],
    *,
    deferred: int,
    discovery_failures: int,
    conversion_model: str,
) -> None:
    conversions = sum("conversion" in plan.job.requested_stages for plan in jobs)
    refreshes = sum(
        plan.action == "refresh" and "conversion" in plan.job.requested_stages
        for plan in jobs
    )
    paid_cards = sum(plan.provider_request for plan in jobs)
    saved_cards = sum(
        "card" in plan.job.requested_stages and not plan.provider_request
        for plan in jobs
    )
    results = sum("results" in plan.job.requested_stages for plan in jobs)
    console.print(
        "Plan: "
        f"convert={conversions} "
        f"refresh={refreshes} "
        f"paid-cards={paid_cards} "
        f"saved-card-responses={saved_cards} "
        f"results={results} "
        f"recover={len(recovered)} "
        f"deferred={deferred} "
        f"stale={len(work.stale) + len(work.refresh)} "
        f"unresolved={len(work.pending)} "
        f"inactive={len(work.inactive)} "
        f"duplicates={work.duplicates} "
        f"failed={discovery_failures}"
    )
    for paper in work.pending:
        console.print(
            f"[yellow]UNRESOLVED[/] {paper.slug}: "
            f"{paper.source.attachment_resolution or 'source unavailable'}"
        )
    for paper in work.stale:
        console.print(f"[yellow]STALE[/] {paper.slug}: rerun with --refresh-changed")
    for plan in jobs:
        stages = ",".join(plan.job.requested_stages)
        details = [
            f"job={plan.job.job_id}",
            f"action={plan.action}",
            f"stages={stages}",
            f"document-sha256={plan.job.document.sha256}",
        ]
        if "conversion" in plan.job.requested_stages:
            settings = ",".join(
                f"{key}={value!r}" for key, value in plan.job.conversion.settings
            )
            details.append(f"conversion=({settings})")
        if plan.job.card is not None:
            state = (
                "retry"
                if plan.retry_card
                else "request"
                if plan.provider_request
                else "saved-response"
            )
            request = ",".join(
                f"{key}={value!r}" for key, value in plan.job.card.request_settings
            )
            details.extend(
                (
                    f"card={state}",
                    f"card-model={plan.job.card.model}",
                    f"prompt-sha256={plan.job.card.prompt_sha256}",
                    f"card-max-retries={plan.job.card.max_retries}",
                    f"card-request=({request})",
                )
            )
        console.print(f"[cyan]PROCESS[/] {plan.paper.slug}: " + " ".join(details))
    paid_conversion = any(
        "conversion" in plan.job.requested_stages
        and bool(dict(plan.job.conversion.settings).get("use_llm"))
        for plan in jobs
    )
    if paid_cards or paid_conversion:
        models = [
            f"card={model}"
            for model in sorted(
                {
                    plan.job.card.model
                    for plan in jobs
                    if plan.provider_request and plan.job.card is not None
                }
            )
        ]
        if paid_conversion:
            models.append(f"cleanup={conversion_model}")
        console.print(
            "Paid models: "
            + ", ".join(models)
            + ". Cost estimate unavailable; Marker cleanup request counts are data-dependent."
        )


def _approve_local_batch(*, yes: bool, location: str = "local") -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit(
            "error: processing batch requires approval; rerun with --yes after reviewing the plan"
        )
    answer = (
        input(f"Approve this {location} processing batch? [y/N] ").strip().casefold()
    )
    if answer not in {"y", "yes"}:
        raise SystemExit("aborted: processing batch was not approved")


@dataclass(frozen=True, slots=True)
class _LocalProgress:
    console: Console
    label: str
    started: float
    provider_request: bool = False

    def line(self, message: str, style: str | None = None) -> None:
        self.console.print(
            f"{self.label}  {message}", style=style, markup=False, highlight=False
        )

    def observe(self, event: worker.StageEvent, stage: JobStage, _paid: bool) -> None:
        if event != "started":
            return
        if stage == "conversion":
            self.line("Converting PDF…")
        elif stage == "card":
            self.line(
                "Generating card…"
                if self.provider_request
                else "Using saved card response…"
            )
        elif stage == "results":
            self.line("Extracting tables and figures…")

    def elapsed(self) -> str:
        minutes, seconds = divmod(int(time.monotonic() - self.started), 60)
        if minutes:
            return f"{minutes}m {seconds}s"
        return f"{seconds}s" if seconds else "<1s"

    def published(self, warning: str | None) -> None:
        self.line(f"Published in {self.elapsed()}.", "green")
        if warning:
            self.line(f"Could not remove the checkpoint: {warning}", "yellow")

    def failed(self, exc: Exception, source: Path | None) -> None:
        self.line(f"FAILED after {self.elapsed()}: {safe_error(exc, source)}", "red")


def run(
    config: Config,
    *,
    dry_run: bool,
    refresh_changed: bool,
    generate_cards: bool,
    harvest_results: bool,
    api_key: str | None,
    card_base_url: str,
    yes: bool = False,
    source_ids: tuple[str, ...] = (),
) -> None:
    """Reconcile configured sources and execute approved work on the local worker."""
    from . import card, library
    from .convert import create_converter

    console = Console()
    workspace = config.source.parent if config.source else Path.cwd()
    pdfs_dir = Path(config.paths.pdfs)
    out_dir = Path(config.paths.out)
    catalog_path = Path(config.paths.catalog)
    checkpoint_root = out_dir / ".paper-extract-work"
    try:
        checkpoints = worker.list_checkpoints(checkpoint_root)
        retained_slugs = worker.checkpoint_slugs(checkpoints)
    except ValueError as exc:
        raise SystemExit(f"error: {safe_error(exc, workspace)}") from exc

    sources, discovery_failures = _discover_sources(
        config,
        workspace=workspace,
        pdfs_dir=pdfs_dir,
        source_ids=source_ids,
        console=console,
    )
    deduplicated, duplicates = _without_duplicate_manual_sources(sources)
    try:
        selected = _select_sources(deduplicated, source_ids)
        work = _build_work(
            selected,
            out_dir,
            refresh_changed=refresh_changed,
            generate_cards=generate_cards,
            harvest_results=harvest_results,
            duplicates=duplicates,
            retained_slugs=retained_slugs,
            mark_inactive=not source_ids,
        )
    except ValueError as exc:
        raise SystemExit(f"error: {safe_error(exc, workspace)}") from exc

    options = ConversionOptions(
        mode=config.convert.mode,
        force_ocr=config.convert.force_ocr,
        ocr_inline_math=config.convert.ocr_inline_math,
        highres_dpi=config.convert.highres_dpi,
        use_llm=config.convert.use_llm and api_key is not None,
        redo_inline_math=config.convert.redo_inline_math,
        model=config.convert.model,
    )
    prompt = (
        card.load_prompt(config.card.prompt, config.card.context)
        if work.cards
        else None
    )
    try:
        jobs, recovered, deferred = _plan_local_jobs(
            work,
            checkpoints,
            options=options,
            card_model=config.card.model,
            card_max_tokens=card.CARD_MAX_TOKENS,
            card_max_retries=card.CARD_MAX_RETRIES,
            prompt=prompt,
        )
    except ValueError as exc:
        raise SystemExit(f"error: {safe_error(exc, workspace)}") from exc
    if source_ids:
        console.print(
            "Scope: " + ", ".join(f"source-id={value}" for value in source_ids)
        )
    _print_plan(
        console,
        work,
        jobs,
        recovered,
        deferred=deferred,
        discovery_failures=discovery_failures,
        conversion_model=config.convert.model,
    )
    if dry_run:
        return

    provider_requests = sum(plan.provider_request for plan in jobs)
    if provider_requests and not api_key:
        raise SystemExit(
            "error: OPENROUTER_API_KEY not set "
            "(required for missing cards; use --no-card to skip them)."
        )
    needs_conversion = any("conversion" in plan.job.requested_stages for plan in jobs)
    if needs_conversion and config.convert.use_llm and api_key is None:
        console.print(
            "[yellow]OPENROUTER_API_KEY not set; conversion LLM cleanup is disabled.[/]"
        )
    if jobs:
        _approve_local_batch(yes=yes)

    failed = discovery_failures
    converted = refreshed = generated = harvested = retained = 0

    for state in work.inactive:
        try:
            _mark_inactive(out_dir, state)
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(f"[red]FAILED[/] {state.slug}: {safe_error(exc)}")

    for paper in (*work.pending, *work.stale, *work.ready, *work.refresh):
        try:
            _reconcile_existing(paper) if paper.existing is not None else (
                publish_pending_paper(
                    paper,
                    reason=paper.source.attachment_resolution or "source unavailable",
                )
            )
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(
                f"[red]FAILED[/] {paper.slug}: {safe_error(exc, paper.source.path)}"
            )

    converter = None
    if needs_conversion:
        console.print("Loading Marker…")
        converter = create_converter(options, api_key)
    client = (
        card.create_client(card_base_url, api_key, card.CARD_MAX_RETRIES)
        if provider_requests and api_key is not None
        else None
    )

    for item in recovered:
        progress = _LocalProgress(
            console, f"Recovery: {item.paper.slug}", time.monotonic()
        )
        try:
            assert item.progress.manifest is not None
            result = worker.WorkerResult(
                checkpoint=item.progress.checkpoint,
                bundle=item.progress.checkpoint / "bundle",
                manifest=item.progress.manifest,
                conversion=None,
                converted=False,
                card_generated=False,
                results_harvested=False,
            )
            warning = worker.publish_local(result, item.paper.destination)
            progress.published(warning)
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            progress.failed(exc, item.paper.source.path)

    # All new card requests in this plan use the same configured model.
    model_unavailable = False
    model_skipped = 0
    for position, plan in enumerate(jobs, 1):
        paper = plan.paper
        label = f"[{position}/{len(jobs)}] {paper.slug}"
        if model_unavailable and plan.provider_request:
            model_skipped += 1
            console.print(
                f"{label}  SKIPPED: card model unavailable.",
                style="yellow",
                markup=False,
                highlight=False,
            )
            continue
        progress = _LocalProgress(
            console, label, time.monotonic(), provider_request=plan.provider_request
        )
        try:
            result = worker.execute_job(
                plan.job,
                checkpoint_root=checkpoint_root,
                discovery=_discovery_provenance(paper.source),
                source_path=paper.source.path,
                converter=converter,
                card_client=client,
                card_prompt=prompt,
                allow_card_retry=plan.retry_card,
                seed=plan.seed,
                existing_bundle=plan.existing_bundle,
                on_stage_event=progress.observe,
            )
            converted += int(result.converted)
            generated += int(result.card_generated)
            harvested += int(result.results_harvested)
            if result.manifest.status.complete:
                warning = worker.publish_local(result, paper.destination)
                refreshed += int(plan.action == "refresh")
                progress.published(warning)
            else:
                retained += 1
                progress.line(
                    f"CHECKPOINTED in {progress.elapsed()}. "
                    "Still needs a card or results.",
                    "yellow",
                )
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            if isinstance(exc, card.CardModelUnavailable):
                model_unavailable = True
            progress.failed(exc, paper.source.path)

    entries = library.rebuild(
        workspace,
        out_dir,
        catalog_path,
        preferred_model=config.card.model,
    )
    console.print(
        "[bold]Done.[/] "
        f"converted={converted} refreshed={refreshed} "
        f"cards={generated} results={harvested} retained={retained + deferred} "
        f"unresolved={len(work.pending)} inactive={len(work.inactive)} "
        f"duplicates={work.duplicates} failed={failed} model-skipped={model_skipped} "
        f"catalog={len(entries)} -> {catalog_path.resolve()}"
    )
    if model_unavailable:
        raise SystemExit(1)


def _print_collection(console: Console, summary: Any) -> None:
    if summary.collected:
        console.print(
            "Collected: "
            f"ready={summary.collected} published={summary.acknowledged} "
            f"conflicts={summary.conflicts}"
        )
    for error in summary.errors:
        console.print(f"[red]COLLECTION FAILED[/] {error}")


def _remote_counts(statuses: tuple[dict[str, object], ...]) -> dict[str, int]:
    counts = {
        state: 0
        for state in ("queued", "running", "ready", "incomplete", "failed", "uncertain")
    }
    for batch in statuses:
        values = batch.get("counts")
        if not isinstance(values, dict):
            raise ValueError("worker batch counts are invalid")
        for state in counts:
            value = values.get(state, 0)
            if type(value) is not int or value < 0:
                raise ValueError("worker batch count is invalid")
            counts[state] += value
    return counts


def _reconcile_remote_metadata(console: Console, work: _SyncWork, out_dir: Path) -> int:
    failed = 0
    for state in work.inactive:
        try:
            _mark_inactive(out_dir, state)
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(f"[red]FAILED[/] {state.slug}: {safe_error(exc)}")
    for paper in (*work.pending, *work.stale, *work.ready, *work.refresh):
        try:
            _reconcile_existing(paper) if paper.existing is not None else (
                publish_pending_paper(
                    paper,
                    reason=paper.source.attachment_resolution or "source unavailable",
                )
            )
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(
                f"[red]FAILED[/] {paper.slug}: {safe_error(exc, paper.source.path)}"
            )
    return failed


def run_remote(
    config: Config,
    *,
    remote: Remote,
    dry_run: bool,
    fetch_only: bool,
    batch_id: str | None,
    wait: bool,
    refresh_changed: bool,
    generate_cards: bool,
    harvest_results: bool,
    yes: bool = False,
    source_ids: tuple[str, ...] = (),
) -> None:
    """Submit approved work and collect complete bundles through a remote worker."""
    from . import card, coordinator, library

    if fetch_only and dry_run:
        raise SystemExit("error: --fetch-only cannot be combined with --dry-run")
    if fetch_only and wait:
        raise SystemExit("error: --fetch-only cannot be combined with --wait")
    if fetch_only and (
        refresh_changed or not generate_cards or not harvest_results or yes
    ):
        raise SystemExit(
            "error: --fetch-only cannot be combined with processing or approval flags"
        )
    if fetch_only and source_ids:
        raise SystemExit("error: --fetch-only cannot be combined with --source-id")
    if not fetch_only and batch_id is not None:
        raise SystemExit("error: --batch requires --fetch-only")
    if wait and dry_run:
        raise SystemExit("error: --wait cannot be combined with --dry-run")

    console = Console()
    workspace = config.source.parent if config.source else Path.cwd()
    pdfs_dir = Path(config.paths.pdfs)
    out_dir = Path(config.paths.out)
    catalog_path = Path(config.paths.catalog)
    state_root = coordinator.coordinator_root(out_dir)

    if fetch_only:
        summary = coordinator.collect_ready(
            remote,
            state_root,
            workspace=workspace,
            out_dir=out_dir,
            catalog_path=catalog_path,
            preferred_model=config.card.model,
            batch_id=batch_id,
        )
        _print_collection(console, summary)
        if summary.conflicts or summary.errors:
            raise SystemExit(
                "error: remote collection requires conflict or failure resolution"
            )
        if not summary.collected:
            console.print("No ready remote bundles.")
        return

    try:
        statuses = coordinator.known_statuses(state_root, remote)
        if not dry_run:
            prior = coordinator.collect_ready(
                remote,
                state_root,
                workspace=workspace,
                out_dir=out_dir,
                catalog_path=catalog_path,
                preferred_model=config.card.model,
            )
            _print_collection(console, prior)
            if prior.conflicts or prior.errors:
                raise SystemExit(
                    "error: resolve remote collection failures before submitting new work"
                )
            statuses = prior.status
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"error: remote worker: {safe_error(exc)}") from exc

    sources, discovery_failures = _discover_sources(
        config,
        workspace=workspace,
        pdfs_dir=pdfs_dir,
        source_ids=source_ids,
        console=console,
    )
    deduplicated, duplicates = _without_duplicate_manual_sources(sources)
    try:
        selected_sources = _select_sources(deduplicated, source_ids)
        work = _build_work(
            selected_sources,
            out_dir,
            refresh_changed=refresh_changed,
            generate_cards=generate_cards,
            harvest_results=harvest_results,
            duplicates=duplicates,
            mark_inactive=not source_ids,
        )
    except ValueError as exc:
        raise SystemExit(f"error: {safe_error(exc, workspace)}") from exc

    options = ConversionOptions(
        mode=config.convert.mode,
        force_ocr=config.convert.force_ocr,
        ocr_inline_math=config.convert.ocr_inline_math,
        highres_dpi=config.convert.highres_dpi,
        use_llm=config.convert.use_llm,
        redo_inline_math=config.convert.redo_inline_math,
        model=config.convert.model,
    )
    prompt = (
        card.load_prompt(config.card.prompt, config.card.context)
        if work.cards
        else None
    )
    try:
        planned, recovered, deferred = _plan_local_jobs(
            work,
            (),
            options=options,
            card_model=config.card.model,
            card_max_tokens=card.CARD_MAX_TOKENS,
            card_max_retries=card.CARD_MAX_RETRIES,
            prompt=prompt,
        )
        job_states = coordinator.latest_job_states(statuses)
        selected = []
        waiting = 0
        for item in planned:
            status = job_states.get(item.job.job_id)
            state = status.get("state") if status is not None else None
            if state in {"queued", "running", "ready", "incomplete"}:
                waiting += 1
                continue
            attempt = 0
            if state in {"failed", "uncertain"}:
                assert status is not None
                prior_attempt = status.get("paid_retry_attempt", 0)
                if type(prior_attempt) is not int or prior_attempt < 0:
                    raise ValueError("worker paid retry state is invalid")
                attempt = prior_attempt + 1
                item = replace(item, retry_card=True, action="retry")
            if (
                "conversion" not in item.job.requested_stages
                and not coordinator.has_submitted_source(state_root, item.job)
            ):
                raise ValueError(
                    f"{item.paper.slug} needs an existing conversion that has not "
                    "been migrated to this worker"
                )
            selected.append((item, attempt))
    except ValueError as exc:
        raise SystemExit(f"error: {safe_error(exc, workspace)}") from exc

    if source_ids:
        console.print(
            "Scope: " + ", ".join(f"source-id={value}" for value in source_ids)
        )
    _print_plan(
        console,
        work,
        tuple(item for item, _attempt in selected),
        recovered,
        deferred=deferred + waiting,
        discovery_failures=discovery_failures,
        conversion_model=config.convert.model,
    )
    counts = _remote_counts(statuses)
    if any(counts.values()):
        console.print(
            "Remote: "
            + " ".join(f"{state}={count}" for state, count in counts.items() if count)
        )
    if dry_run:
        return

    failed = discovery_failures + _reconcile_remote_metadata(console, work, out_dir)
    entries = library.rebuild(
        workspace,
        out_dir,
        catalog_path,
        preferred_model=config.card.model,
    )
    if not selected:
        console.print(
            f"No new remote batch. failed={failed} catalog={len(entries)} "
            f"-> {catalog_path.resolve()}"
        )
        return

    _approve_local_batch(yes=yes, location="remote")
    submissions = tuple(
        coordinator.SubmissionJob(
            job=item.job,
            source_path=item.paper.source.path,
            card_prompt=prompt if "card" in item.job.requested_stages else None,
            discovery=_discovery_provenance(item.paper.source),
            paid_retry_attempt=attempt,
            slug=item.paper.slug,
            action=item.action,
            destination=item.paper.destination,
        )
        for item, attempt in selected
        if item.paper.source.path is not None
    )
    if len(submissions) != len(selected):
        raise SystemExit("error: approved remote batch contains an unavailable source")
    try:
        record = coordinator.stage_submission(state_root, submissions)
        record, cleanup_warning = coordinator.submit(remote, record)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"error: remote submission: {safe_error(exc)}") from exc
    accepted = record.accepted
    assert accepted is not None
    console.print(
        f"Submitted {accepted['accepted_jobs']} jobs as {record.batch_id}; "
        "the worker continues without this coordinator."
    )
    if cleanup_warning:
        console.print(
            f"[yellow]Accepted, but remote upload staging cleanup failed: "
            f"{cleanup_warning}[/]"
        )
    if not wait:
        return

    while True:
        summary = coordinator.collect_ready(
            remote,
            state_root,
            workspace=workspace,
            out_dir=out_dir,
            catalog_path=catalog_path,
            preferred_model=config.card.model,
            batch_id=record.batch_id,
        )
        _print_collection(console, summary)
        if summary.conflicts or summary.errors:
            raise SystemExit(
                "error: remote collection requires conflict or failure resolution"
            )
        batch = coordinator.inspect_batch(remote, record.batch_id)
        values = batch.get("counts")
        if not isinstance(values, dict):
            raise SystemExit("error: worker batch counts are invalid")
        if not values.get("queued") and not values.get("running"):
            terminal = " ".join(
                f"{state}={count}" for state, count in values.items() if count
            )
            console.print(f"Remote batch terminal: {terminal or 'empty'}")
            return
        time.sleep(5)
