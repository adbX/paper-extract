"""Transactional source planning and single-paper orchestration."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path
from typing import Any, TYPE_CHECKING

from rich.console import Console

from .catalog import (
    STATE_SCHEMA_VERSION,
    ArtifactState,
    AttachmentState,
    Bibliography,
    CreatorState,
    FileFingerprint,
    IdentifierState,
    PaperState,
    PaperStatus,
    Provenance,
    SourceState,
    TagState,
    load_state,
    prepend_frontmatter,
    state_path,
    write_frontmatter,
    write_state,
)
from .convert import ConversionArtifacts, ConversionOptions, convert_one, sanitize_stem

if TYPE_CHECKING:
    from .config import Config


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
    existing: PaperState | None


@dataclass(frozen=True, slots=True)
class SyncPlan:
    papers: tuple[PlannedPaper, ...]


@dataclass(frozen=True, slots=True)
class PublishedPaper:
    state: PaperState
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
    """Return whether an existing directory is complete and owned by this source."""
    path = state_path(destination, slug)
    if not destination.is_dir() or not path.is_file():
        return False
    state = load_state(path)
    if (
        state.slug != slug
        or state.source.identity != source_identity
        or not state.status.converted
        or state.artifacts.markdown is None
        or state.artifacts.metadata is None
    ):
        return False
    return (destination / state.artifacts.markdown).is_file() and (
        destination / state.artifacts.metadata
    ).is_file()


def _existing_states(out_dir: Path) -> dict[str, PaperState]:
    states: dict[str, PaperState] = {}
    if not out_dir.is_dir():
        return states
    for paper_dir in sorted(
        path
        for path in out_dir.iterdir()
        if path.is_dir() and not path.name.startswith(".paper-extract-")
    ):
        path = state_path(paper_dir, paper_dir.name)
        if not path.exists():
            continue
        state = load_state(path)
        if state.slug != paper_dir.name:
            raise ValueError(f"paper state slug does not match directory: {path}")
        if state.source.identity in states:
            raise ValueError(
                f"duplicate source identity in paper state: {state.source.identity}"
            )
        states[state.source.identity] = state
    return states


def plan_sources(sources: Sequence[PaperSource], out_dir: Path) -> SyncPlan:
    """Assign stable slugs and reject collisions before expensive operations."""
    existing = _existing_states(out_dir)
    used = {state.slug: identity for identity, state in existing.items()}
    seen_identities: set[str] = set()
    planned: list[PlannedPaper] = []

    for source in sorted(sources, key=lambda value: (value.kind, value.identity)):
        if source.identity in seen_identities:
            raise ValueError(f"duplicate source identity: {source.identity}")
        seen_identities.add(source.identity)
        prior = existing.get(source.identity)
        slug = prior.slug if prior else sanitize_stem(source.slug_hint)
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


def _artifacts(
    stage: Path, slug: str, conversion: ConversionArtifacts
) -> ArtifactState:
    cards = tuple(sorted(path.name for path in stage.glob(f"{slug}-card-*.md")))
    results_dir = stage / "results"
    results = (
        tuple(
            sorted(
                path.relative_to(stage).as_posix()
                for path in results_dir.rglob("*")
                if path.is_file()
            )
        )
        if results_dir.is_dir()
        else ()
    )
    return ArtifactState(
        markdown=conversion.markdown.relative_to(stage).as_posix(),
        metadata=conversion.metadata.relative_to(stage).as_posix(),
        images=tuple(path.relative_to(stage).as_posix() for path in conversion.images),
        cards=cards,
        results=results,
    )


def _completed_state(
    planned: PlannedPaper,
    stage: Path,
    conversion: ConversionArtifacts,
    options: ConversionOptions,
) -> PaperState:
    source = planned.source
    if source.path is None or source.current_fingerprint is None:
        raise ValueError("conversion source is unavailable")
    return PaperState(
        schema_version=STATE_SCHEMA_VERSION,
        source=SourceState(
            kind=source.kind,
            identity=source.identity,
            path=str(source.path),
            server_id=source.server_id,
            library_type=source.library_type,
            library_id=source.library_id,
            item_key=source.item_key,
            item_version=source.item_version,
            item_type=source.item_type,
        ),
        slug=planned.slug,
        bibliography=source.bibliography,
        attachments=source.attachments,
        primary_attachment_key=source.primary_attachment_key,
        attachment_resolution=source.attachment_resolution,
        converted_fingerprint=source.current_fingerprint,
        current_fingerprint=source.current_fingerprint,
        artifacts=_artifacts(stage, planned.slug, conversion),
        status=PaperStatus(
            selected=True,
            source_available=True,
            converted=True,
            stale=False,
            unresolved=False,
            active=True,
            last_outcome="converted",
        ),
        provenance=Provenance(
            conversion=options.state_values(),
            marker_version=_package_version("marker-pdf"),
            paper_extract_version=_package_version("paper-extract"),
        ),
    )


def pending_state(planned: PlannedPaper, *, reason: str) -> PaperState:
    """Build an honest state record for a selected source that cannot convert."""
    source = planned.source
    return PaperState(
        schema_version=STATE_SCHEMA_VERSION,
        source=SourceState(
            kind=source.kind,
            identity=source.identity,
            path=str(source.path) if source.path is not None else None,
            server_id=source.server_id,
            library_type=source.library_type,
            library_id=source.library_id,
            item_key=source.item_key,
            item_version=source.item_version,
            item_type=source.item_type,
        ),
        slug=planned.slug,
        bibliography=source.bibliography,
        attachments=source.attachments,
        primary_attachment_key=source.primary_attachment_key,
        attachment_resolution=source.attachment_resolution or reason,
        converted_fingerprint=None,
        current_fingerprint=source.current_fingerprint,
        artifacts=ArtifactState(markdown=None, metadata=None),
        status=PaperStatus(
            selected=True,
            source_available=(
                source.path is not None and source.current_fingerprint is not None
            ),
            converted=False,
            stale=False,
            unresolved=True,
            active=True,
            last_outcome=reason,
        ),
        provenance=Provenance(conversion=()),
    )


def publish_pending_paper(planned: PlannedPaper, *, reason: str) -> PaperState:
    """Publish state for one unresolved source without inventing artifacts."""
    if planned.existing is not None or planned.destination.exists():
        raise FileExistsError(f"paper output already exists for slug {planned.slug!r}")
    stage = _new_stage(planned.destination)
    try:
        state = pending_state(planned, reason=reason)
        write_state(state_path(stage, planned.slug), state)
        os.replace(stage, planned.destination)
        return state
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _convert_in_stage(
    planned: PlannedPaper,
    stage: Path,
    converter: object,
    options: ConversionOptions,
) -> tuple[PaperState, ConversionArtifacts]:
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
        write_state(state_path(stage, planned.slug), state)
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
        write_state(state_path(stage, planned.slug), state)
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
        state = _completed_state(planned, stage, conversion, options)
        write_state(state_path(stage, planned.slug), state)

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


def _zotero_reason(paper: Any) -> str:
    codes = {diagnostic.code for diagnostic in paper.diagnostics if diagnostic.blocking}
    codes.update(
        diagnostic.code
        for attachment in paper.pdf_attachments
        for diagnostic in attachment.diagnostics
        if diagnostic.blocking
    )
    if not paper.pdf_attachments:
        codes.add("no-pdf-attachment")
    return ", ".join(sorted(codes)) or "no unambiguous local PDF"


def zotero_source(paper: Any) -> PaperSource:
    """Translate one public ZotMD paper record into private runtime state."""
    primary = paper.primary_pdf
    fingerprint = None
    path = None
    reason = None
    if primary is None:
        reason = _zotero_reason(paper)
    else:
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
        identity=(
            f"zotero:{paper.server_id}:{paper.library_type}:"
            f"{paper.library_id}:{paper.key}"
        ),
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


def scan_zotero_sources(tag: str) -> tuple[PaperSource, ...]:
    """Read one complete ZotMD snapshot without importing ZotMD for base commands."""
    try:
        import zotmd
    except ModuleNotFoundError as exc:
        if exc.name != "zotmd":
            raise
        raise SystemExit(
            "error: Zotero discovery requires paper-extract[zotero]. "
            f"Install it with: {ZOTERO_INSTALL_COMMAND}"
        ) from exc
    return tuple(zotero_source(paper) for paper in zotmd.iter_papers(tag=tag))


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


def _source_state(source: PaperSource) -> SourceState:
    return SourceState(
        kind=source.kind,
        identity=source.identity,
        path=str(source.path) if source.path is not None else None,
        server_id=source.server_id,
        library_type=source.library_type,
        library_id=source.library_id,
        item_key=source.item_key,
        item_version=source.item_version,
        item_type=source.item_type,
    )


def _reconcile_existing(planned: PlannedPaper) -> PaperState:
    state = planned.existing
    if state is None:
        raise ValueError("cannot reconcile paper without existing state")
    source = planned.source
    available = source.path is not None and source.current_fingerprint is not None
    stale = state.status.stale
    if (
        state.status.converted
        and state.converted_fingerprint is not None
        and source.current_fingerprint is not None
    ):
        stale = state.converted_fingerprint.sha256 != source.current_fingerprint.sha256
    outcome = (
        "source unavailable"
        if not available
        else "source changed"
        if stale
        else "source unchanged"
    )
    updated = replace(
        state,
        source=_source_state(source),
        bibliography=source.bibliography,
        attachments=source.attachments,
        primary_attachment_key=source.primary_attachment_key,
        attachment_resolution=source.attachment_resolution,
        current_fingerprint=source.current_fingerprint,
        status=replace(
            state.status,
            selected=True,
            source_available=available,
            stale=stale,
            unresolved=not state.status.converted,
            active=True,
            last_outcome=outcome,
        ),
    )
    if updated == state:
        return state

    markdown_path = (
        planned.destination / state.artifacts.markdown
        if state.status.converted and state.artifacts.markdown is not None
        else None
    )
    previous_markdown = markdown_path.read_bytes() if markdown_path else None
    if markdown_path is not None:
        write_frontmatter(markdown_path, updated.bibliography, stale=stale)
    try:
        write_state(state_path(planned.destination, planned.slug), updated)
    except BaseException:
        if markdown_path is not None and previous_markdown is not None:
            from .catalog import atomic_write

            atomic_write(markdown_path, previous_markdown)
        raise
    return updated


def _mark_inactive(out_dir: Path, state: PaperState) -> PaperState:
    updated = replace(
        state,
        status=replace(
            state.status,
            selected=False,
            source_available=False,
            active=False,
            last_outcome="source inactive",
        ),
    )
    if updated != state:
        write_state(state_path(out_dir / state.slug, state.slug), updated)
    return updated


@dataclass(frozen=True, slots=True)
class _SyncWork:
    convert: tuple[PlannedPaper, ...]
    pending: tuple[PlannedPaper, ...]
    refresh: tuple[PlannedPaper, ...]
    stale: tuple[PlannedPaper, ...]
    ready: tuple[PlannedPaper, ...]
    inactive: tuple[PaperState, ...]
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
    card_model: str,
    duplicates: int,
) -> _SyncWork:
    planned = plan_sources(sources, out_dir).papers
    active_identities = {paper.source.identity for paper in planned}
    inactive = tuple(
        state
        for identity, state in _existing_states(out_dir).items()
        if identity not in active_identities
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
            paper.existing.converted_fingerprint is not None
            and paper.source.current_fingerprint is not None
            and paper.existing.converted_fingerprint.sha256
            != paper.source.current_fingerprint.sha256
        )
        known_stale = changed or (not available and paper.existing.status.stale)
        if known_stale and refresh_changed and available:
            refresh.append(paper)
        elif known_stale:
            stale.append(paper)
        else:
            ready.append(paper)

    from .card import card_path

    cards = (
        tuple(convert)
        + tuple(refresh)
        + tuple(
            paper
            for paper in ready
            if not card_path(paper.destination, paper.slug, card_model).is_file()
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
            if not (paper.destination / "results" / "INDEX.md").is_file()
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


def _print_plan(console: Console, work: _SyncWork, *, discovery_failures: int) -> None:
    console.print(
        "Plan: "
        f"convert={len(work.convert)} "
        f"refresh={len(work.refresh)} "
        f"paid-cards={len(work.cards)} "
        f"results={len(work.results)} "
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


def run(
    config: Config,
    *,
    dry_run: bool,
    refresh_changed: bool,
    generate_cards: bool,
    harvest_results: bool,
    api_key: str | None,
    card_base_url: str,
) -> None:
    """Reconcile configured sources and run every requested missing stage."""
    from . import card, library, results
    from .convert import create_converter

    console = Console()
    workspace = config.source.parent if config.source else Path.cwd()
    pdfs_dir = Path(config.paths.pdfs)
    out_dir = Path(config.paths.out)
    catalog_path = Path(config.paths.catalog)

    sources = list(
        scan_zotero_sources(config.zotero.tag) if config.zotero is not None else ()
    )
    discovery_failures = 0
    for pdf in sorted(pdfs_dir.glob("*.pdf")):
        try:
            sources.append(manual_source(pdf, workspace=workspace))
        except Exception as exc:  # noqa: BLE001 - report every source in a dry run
            discovery_failures += 1
            console.print(
                f"[red]FAILED[/] {sanitize_stem(pdf.stem)}: {safe_error(exc, pdf)}"
            )
    deduplicated, duplicates = _without_duplicate_manual_sources(sources)
    try:
        work = _build_work(
            deduplicated,
            out_dir,
            refresh_changed=refresh_changed,
            generate_cards=generate_cards,
            harvest_results=harvest_results,
            card_model=config.card.model,
            duplicates=duplicates,
        )
    except ValueError as exc:
        raise SystemExit(f"error: {safe_error(exc, workspace)}") from exc
    _print_plan(console, work, discovery_failures=discovery_failures)
    if dry_run:
        return

    if work.cards and not api_key:
        raise SystemExit(
            "error: OPENROUTER_API_KEY not set "
            "(required for missing cards; use --no-card to skip them)."
        )

    options = ConversionOptions(
        mode=config.convert.mode,
        force_ocr=config.convert.force_ocr,
        ocr_inline_math=config.convert.ocr_inline_math,
        highres_dpi=config.convert.highres_dpi,
        use_llm=config.convert.use_llm and api_key is not None,
        redo_inline_math=config.convert.redo_inline_math,
        model=config.convert.model,
    )
    if (work.convert or work.refresh) and config.convert.use_llm and api_key is None:
        console.print(
            "[yellow]OPENROUTER_API_KEY not set; conversion LLM cleanup is disabled.[/]"
        )

    prompt = (
        card.load_prompt(config.card.prompt, config.card.context)
        if work.cards
        else None
    )
    client = (
        card.create_client(card_base_url, api_key)
        if work.cards and api_key is not None
        else None
    )
    converter = (
        create_converter(options, api_key) if work.convert or work.refresh else None
    )
    card_identities = {paper.source.identity for paper in work.cards}
    result_identities = {paper.source.identity for paper in work.results}

    def generate_card(paper_dir: Path, slug: str) -> Path:
        assert client is not None and prompt is not None
        return card.generate_one(
            client,
            paper_dir=paper_dir,
            slug=slug,
            model=config.card.model,
            prompt=prompt,
            force=True,
        )

    failed = discovery_failures
    converted = refreshed = generated = harvested = 0

    for state in work.inactive:
        try:
            _mark_inactive(out_dir, state)
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(f"[red]FAILED[/] {state.slug}: {safe_error(exc)}")

    for paper in (*work.pending, *work.stale, *work.ready):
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

    assert converter is not None or not (work.convert or work.refresh)
    for paper in work.convert:
        try:
            if paper.existing is None:
                published = publish_new_paper(
                    paper,
                    converter=converter,
                    options=options,
                )
                converted += 1
                if paper.source.identity in card_identities:
                    try:
                        generate_card(paper.destination, paper.slug)
                        generated += 1
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        console.print(
                            f"[red]FAILED[/] {paper.slug} card: {safe_error(exc)}"
                        )
                if paper.source.identity in result_identities:
                    try:
                        results.harvest_one(
                            paper.destination,
                            paper.slug,
                            force=True,
                            allowed_images=published.conversion.images,
                        )
                        harvested += 1
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        console.print(
                            f"[red]FAILED[/] {paper.slug} results: {safe_error(exc)}"
                        )
            else:
                refresh_paper(
                    paper,
                    converter=converter,
                    options=options,
                    card_operation=(
                        generate_card
                        if paper.source.identity in card_identities
                        else None
                    ),
                    harvest_results=paper.source.identity in result_identities,
                    console=console,
                )
                converted += 1
                generated += int(paper.source.identity in card_identities)
                harvested += int(paper.source.identity in result_identities)
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(
                f"[red]FAILED[/] {paper.slug}: {safe_error(exc, paper.source.path)}"
            )

    for paper in work.refresh:
        try:
            refresh_paper(
                paper,
                converter=converter,
                options=options,
                card_operation=(
                    generate_card if paper.source.identity in card_identities else None
                ),
                harvest_results=paper.source.identity in result_identities,
                console=console,
            )
            refreshed += 1
            generated += int(paper.source.identity in card_identities)
            harvested += int(paper.source.identity in result_identities)
        except Exception as exc:  # noqa: BLE001 - continue independent records
            failed += 1
            console.print(
                f"[red]FAILED[/] {paper.slug}: {safe_error(exc, paper.source.path)}"
            )

    for paper in work.ready:
        if paper.source.identity in card_identities:
            try:
                generate_card(paper.destination, paper.slug)
                generated += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                console.print(f"[red]FAILED[/] {paper.slug} card: {safe_error(exc)}")
        if paper.source.identity in result_identities:
            try:
                results.harvest_one(paper.destination, paper.slug, force=False)
                harvested += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                console.print(f"[red]FAILED[/] {paper.slug} results: {safe_error(exc)}")

    entries = library.rebuild(
        workspace,
        out_dir,
        catalog_path,
        preferred_model=config.card.model,
    )
    console.print(
        "[bold]Done.[/] "
        f"converted={converted} refreshed={refreshed} "
        f"cards={generated} results={harvested} "
        f"unresolved={len(work.pending)} inactive={len(work.inactive)} "
        f"duplicates={work.duplicates} failed={failed} "
        f"catalog={len(entries)} -> {catalog_path.resolve()}"
    )
