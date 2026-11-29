"""Read-only checks for adopting machine-local v1 state into portable manifests."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Sequence

from rich.console import Console

from .catalog import PaperState, load_state
from .config import Config
from .manifest import (
    MANIFEST_SCHEMA_VERSION,
    ArtifactInventory,
    CardArtifact,
    ConversionProvenance,
    DiscoveryProvenance,
    ManifestStatus,
    PaperManifest,
    SelectedDocument,
    SourceIdentity,
    artifact_file,
    content_fingerprint,
    manifest_path,
    verify_artifacts,
    write_manifest,
)


@dataclass(frozen=True, slots=True)
class MigrationAssessment:
    slug: str
    manifest: PaperManifest | None
    problems: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return self.manifest is not None and not self.problems


def _package_version(package: str) -> str | None:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def _matches(state: PaperState, source: Any) -> bool:
    if state.source.kind != source.kind:
        return False
    if source.kind == "zotero":
        return (
            state.source.library_type,
            state.source.library_id,
            state.source.item_key,
        ) == (source.library_type, source.library_id, source.item_key)
    return state.source.identity == source.identity


def _source_identity(source: Any) -> SourceIdentity:
    return SourceIdentity(
        kind=source.kind,
        canonical_id=source.identity,
        library_type=source.library_type,
        library_id=source.library_id,
        item_key=source.item_key,
        item_type=source.item_type,
    )


def _artifact_inventory(paper_dir: Path, state: PaperState) -> ArtifactInventory:
    def one(path: str | None):
        return artifact_file(paper_dir / path, root=paper_dir) if path else None

    return ArtifactInventory(
        markdown=one(state.artifacts.markdown),
        metadata=one(state.artifacts.metadata),
        images=tuple(one(path) for path in state.artifacts.images),  # type: ignore[misc]
        cards=tuple(
            CardArtifact(
                artifact=one(path),  # type: ignore[arg-type]
                model=None,
                prompt_sha256=None,
                input_sha256=None,
                provenance="legacy-observed",
            )
            for path in state.artifacts.cards
        ),
        results=tuple(one(path) for path in state.artifacts.results),  # type: ignore[misc]
    )


def assess_paper(paper_dir: Path, sources: Sequence[Any]) -> MigrationAssessment:
    slug = paper_dir.name
    legacy_paths = tuple(sorted(paper_dir.glob("*_paper.json")))
    if len(legacy_paths) != 1:
        return MigrationAssessment(
            slug,
            None,
            ("expected exactly one legacy *_paper.json record",),
        )
    try:
        state = load_state(legacy_paths[0])
    except ValueError as exc:
        return MigrationAssessment(slug, None, (str(exc),))
    problems: list[str] = []
    if state.slug != slug or legacy_paths[0].name != f"{slug}_paper.json":
        problems.append("legacy state slug does not match its directory")
    matches = [source for source in sources if _matches(state, source)]
    if len(matches) != 1:
        problems.append("current source identity did not match exactly once")
        return MigrationAssessment(slug, None, tuple(problems))
    source = matches[0]
    if source.path is None or source.current_fingerprint is None:
        problems.append(source.attachment_resolution or "current source is unavailable")
    if state.converted_fingerprint is None:
        problems.append("legacy state has no converted PDF fingerprint")
    elif source.current_fingerprint is not None and (
        state.converted_fingerprint.sha256 != source.current_fingerprint.sha256
    ):
        problems.append("current PDF bytes do not match the converted fingerprint")
    if source.kind == "zotero" and (
        not state.primary_attachment_key
        or state.primary_attachment_key != source.primary_attachment_key
    ):
        problems.append("selected attachment does not match the converted attachment")
    if problems:
        return MigrationAssessment(slug, None, tuple(problems))

    try:
        artifacts = _artifact_inventory(paper_dir, state)
    except ValueError as exc:
        return MigrationAssessment(slug, None, (str(exc),))
    assert source.current_fingerprint is not None
    complete = (
        artifacts.markdown is not None
        and artifacts.metadata is not None
        and bool(artifacts.cards)
        and any(item.path == "results/INDEX.md" for item in artifacts.results)
    )
    if not complete:
        problems.append(
            "legacy bundle is missing Markdown, metadata, a card, or results/INDEX.md"
        )
    attachment_version = next(
        (
            attachment.local_version
            for attachment in source.attachments
            if attachment.key == source.primary_attachment_key
        ),
        None,
    )
    manifest = PaperManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        source=_source_identity(source),
        discovery=DiscoveryProvenance(
            server_id=source.server_id,
            item_version=source.item_version,
            attachment_version=attachment_version,
        ),
        slug=slug,
        bibliography=source.bibliography,
        document=SelectedDocument(
            source.primary_attachment_key,
            content_fingerprint(state.converted_fingerprint),
        ),
        artifacts=artifacts,
        status=ManifestStatus(
            source_available=True,
            converted=True,
            complete=complete,
            stale=False,
            unresolved=not complete,
            active=True,
            last_outcome="legacy bundle verified for migration",
        ),
        conversion=ConversionProvenance(
            settings=state.provenance.conversion,
            marker_version=state.provenance.marker_version,
            paper_extract_version=state.provenance.paper_extract_version,
            provenance="legacy-observed",
        ),
    )
    problems.extend(verify_artifacts(paper_dir, manifest))
    return MigrationAssessment(slug, manifest, tuple(problems))


def _sources(config: Config) -> tuple[Any, ...]:
    from .sync import manual_source, scan_zotero_sources

    workspace = config.source.parent if config.source else Path.cwd()
    pdfs_dir = Path(config.paths.pdfs)
    sources = list(
        scan_zotero_sources(Path(config.zotero.attachment_selections))
        if config.zotero is not None
        else ()
    )
    sources.extend(
        manual_source(path, workspace=workspace)
        for path in sorted(pdfs_dir.glob("*.pdf"))
    )
    return tuple(sources)


def _legacy_directories(config: Config, *, slug: str | None) -> tuple[Path, ...]:
    out_dir = Path(config.paths.out)
    if not out_dir.is_dir():
        return ()
    return tuple(
        path
        for path in sorted(out_dir.iterdir())
        if path.is_dir()
        and not path.name.startswith(".paper-extract-")
        and (slug is None or path.name == slug)
        and tuple(path.glob("*_paper.json"))
        and not tuple(path.glob("*_manifest.json"))
    )


def _missing_bundle(slug: str) -> SystemExit:
    return SystemExit(f"error: no unmigrated legacy bundle found for {slug!r}")


def run(config: Config, *, slug: str | None = None) -> None:
    """Check legacy bundles against current sources without writing or model calls."""
    directories = _legacy_directories(config, slug=slug)
    if slug is not None and not directories:
        raise _missing_bundle(slug)
    sources = _sources(config)
    console = Console()
    blocked = 0
    for paper_dir in directories:
        assessment = assess_paper(paper_dir, sources)
        if assessment.ready:
            console.print(f"[green]READY[/] {assessment.slug}")
        else:
            blocked += 1
            console.print(
                f"[red]BLOCKED[/] {assessment.slug}: " + "; ".join(assessment.problems)
            )
    console.print(
        f"Migration check: ready={len(directories) - blocked} blocked={blocked}"
    )
    if blocked:
        raise SystemExit(1)


def adopt(config: Config, *, slug: str) -> Path:
    """Reassess and atomically adopt one verified legacy bundle."""
    directories = _legacy_directories(config, slug=slug)
    if not directories:
        raise _missing_bundle(slug)
    if len(directories) != 1:
        raise SystemExit(f"error: multiple legacy bundles found for {slug!r}")

    paper_dir = directories[0]
    assessment = assess_paper(paper_dir, _sources(config))
    if not assessment.ready:
        Console().print(
            f"[red]BLOCKED[/] {assessment.slug}: " + "; ".join(assessment.problems)
        )
        raise SystemExit(1)
    assert assessment.manifest is not None

    destination = manifest_path(paper_dir, slug)
    write_manifest(destination, assessment.manifest)
    Console().print(f"[green]ADOPTED[/] {slug}: {destination}")
    return destination
