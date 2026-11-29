"""Portable per-paper manifest and artifact-integrity contracts."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from .catalog import Bibliography, CreatorState, IdentifierState, TagState

MANIFEST_SCHEMA_VERSION = 1
PROVENANCE_KINDS = {"recorded", "legacy-observed"}
IMAGE_SUFFIXES = {".gif", ".jpeg", ".jpg", ".png", ".webp"}


@dataclass(frozen=True, slots=True)
class ContentFingerprint:
    sha256: str
    size: int
    md5: str | None = None


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    kind: Literal["manual", "zotero"]
    canonical_id: str
    library_type: str | None = None
    library_id: int | None = None
    item_key: str | None = None
    item_type: str | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryProvenance:
    server_id: str | None = None
    item_version: int | None = None
    attachment_version: int | None = None


@dataclass(frozen=True, slots=True)
class SelectedDocument:
    attachment_key: str | None
    fingerprint: ContentFingerprint


@dataclass(frozen=True, slots=True)
class ArtifactFile:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class CardArtifact:
    artifact: ArtifactFile
    model: str | None
    prompt_sha256: str | None
    input_sha256: str | None
    request_settings: tuple[tuple[str, str | int | bool | None], ...] = ()
    provenance: Literal["recorded", "legacy-observed"] = "recorded"


@dataclass(frozen=True, slots=True)
class ArtifactInventory:
    markdown: ArtifactFile | None
    metadata: ArtifactFile | None
    images: tuple[ArtifactFile, ...] = ()
    cards: tuple[CardArtifact, ...] = ()
    results: tuple[ArtifactFile, ...] = ()


@dataclass(frozen=True, slots=True)
class ConversionProvenance:
    settings: tuple[tuple[str, str | int | bool | None], ...]
    marker_version: str | None = None
    paper_extract_version: str | None = None
    provenance: Literal["recorded", "legacy-observed"] = "recorded"


@dataclass(frozen=True, slots=True)
class ManifestStatus:
    source_available: bool
    converted: bool
    complete: bool
    stale: bool
    unresolved: bool
    active: bool
    last_outcome: str


@dataclass(frozen=True, slots=True)
class PaperManifest:
    schema_version: int
    source: SourceIdentity
    discovery: DiscoveryProvenance
    slug: str
    bibliography: Bibliography
    document: SelectedDocument | None
    artifacts: ArtifactInventory
    status: ManifestStatus
    conversion: ConversionProvenance


def manifest_path(paper_dir: Path, slug: str) -> Path:
    return paper_dir / f"{slug}_manifest.json"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".paper-extract-{path.name}.",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(value: str) -> str:
    return _digest_bytes(value.encode())


def content_fingerprint(value: object) -> ContentFingerprint:
    return ContentFingerprint(
        sha256=str(value.sha256),
        size=int(value.size),
        md5=str(value.md5) if getattr(value, "md5", None) is not None else None,
    )


def _artifact_path(value: str, name: str) -> PurePosixPath:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"manifest {name} must be a nonempty string")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise ValueError(f"manifest {name} must be a normalized relative path")
    return path


def artifact_file(path: Path, *, root: Path) -> ArtifactFile:
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError("artifact is outside its paper directory") from exc
    _artifact_path(relative, "artifact.path")
    candidate = root
    for part in PurePosixPath(relative).parts:
        candidate /= part
        if candidate.is_symlink():
            raise ValueError(f"artifact path contains a symbolic link: {relative}")
    if not path.is_file():
        raise ValueError(f"artifact is not a regular file: {relative}")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as artifact:
            before = os.fstat(artifact.fileno())
            if before.st_size <= 0:
                raise ValueError(f"artifact is empty: {relative}")
            while chunk := artifact.read(1024 * 1024):
                digest.update(chunk)
            after = os.fstat(artifact.fileno())
    except OSError as exc:
        raise ValueError(f"cannot read artifact: {relative}") from exc
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError(f"artifact changed while hashing: {relative}")
    return ArtifactFile(relative, digest.hexdigest(), before.st_size)


def bibliography_dict(value: Bibliography) -> dict[str, object]:
    return {
        "authors": list(value.authors),
        "citation_key": value.citation_key,
        "collection_keys": list(value.collection_keys),
        "creators": [
            {
                "creator_type": creator.creator_type,
                "first_name": creator.first_name,
                "last_name": creator.last_name,
                "name": creator.name,
            }
            for creator in value.creators
        ],
        "doi": value.doi,
        "identifiers": [
            {
                "aliases": list(identifier.aliases),
                "kind": identifier.kind,
                "normalized": identifier.normalized,
                "raw": identifier.raw,
                "source": identifier.source,
            }
            for identifier in value.identifiers
        ],
        "publication_date": value.publication_date,
        "tags": [{"name": tag.name, "type": tag.type} for tag in value.tags],
        "title": value.title,
        "url": value.url,
        "venue": value.venue,
        "venue_fields": [list(field) for field in value.venue_fields],
        "year": value.year,
        "zotero_key": value.zotero_key,
        "zotero_uri": value.zotero_uri,
    }


def _artifact_dict(value: ArtifactFile) -> dict[str, object]:
    return {"path": value.path, "sha256": value.sha256, "size": value.size}


def manifest_dict(manifest: PaperManifest) -> dict[str, object]:
    document = manifest.document
    return {
        "artifacts": {
            "cards": [
                {
                    "artifact": _artifact_dict(card.artifact),
                    "input_sha256": card.input_sha256,
                    "model": card.model,
                    "prompt_sha256": card.prompt_sha256,
                    "provenance": card.provenance,
                    "request_settings": dict(card.request_settings),
                }
                for card in manifest.artifacts.cards
            ],
            "images": [_artifact_dict(item) for item in manifest.artifacts.images],
            "markdown": (
                _artifact_dict(manifest.artifacts.markdown)
                if manifest.artifacts.markdown
                else None
            ),
            "metadata": (
                _artifact_dict(manifest.artifacts.metadata)
                if manifest.artifacts.metadata
                else None
            ),
            "results": [_artifact_dict(item) for item in manifest.artifacts.results],
        },
        "bibliography": bibliography_dict(manifest.bibliography),
        "conversion": {
            "marker_version": manifest.conversion.marker_version,
            "paper_extract_version": manifest.conversion.paper_extract_version,
            "provenance": manifest.conversion.provenance,
            "settings": dict(manifest.conversion.settings),
        },
        "discovery": {
            "attachment_version": manifest.discovery.attachment_version,
            "item_version": manifest.discovery.item_version,
            "server_id": manifest.discovery.server_id,
        },
        "document": (
            {
                "attachment_key": document.attachment_key,
                "fingerprint": {
                    "md5": document.fingerprint.md5,
                    "sha256": document.fingerprint.sha256,
                    "size": document.fingerprint.size,
                },
            }
            if document
            else None
        ),
        "schema_version": manifest.schema_version,
        "slug": manifest.slug,
        "source": {
            "canonical_id": manifest.source.canonical_id,
            "item_key": manifest.source.item_key,
            "item_type": manifest.source.item_type,
            "kind": manifest.source.kind,
            "library_id": manifest.source.library_id,
            "library_type": manifest.source.library_type,
        },
        "status": {
            "active": manifest.status.active,
            "complete": manifest.status.complete,
            "converted": manifest.status.converted,
            "last_outcome": manifest.status.last_outcome,
            "source_available": manifest.status.source_available,
            "stale": manifest.status.stale,
            "unresolved": manifest.status.unresolved,
        },
    }


def _string(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"manifest {name} must be a nonempty string")
    return value


def _required_string(value: object, name: str) -> str:
    result = _string(value, name)
    assert result is not None
    return result


def _integer(value: object, name: str, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"manifest {name} must be a nonnegative integer")
    return value


def _boolean(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"manifest {name} must be true or false")
    return value


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"manifest {name} must be an object")
    return value


def _check_keys(data: dict[str, Any], allowed: set[str], name: str) -> None:
    unexpected = sorted(set(data) - allowed)
    if unexpected:
        raise ValueError(f"manifest {name} has unexpected field {unexpected[0]}")


def _sequence(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"manifest {name} must be an array")
    return value


def _optional_strings(value: object, name: str) -> tuple[str, ...]:
    return tuple(_required_string(item, name) for item in _sequence(value, name))


def _settings(
    value: object, name: str
) -> tuple[tuple[str, str | int | bool | None], ...]:
    data = _mapping(value, name)
    allowed = (str, int, bool)
    if any(
        not isinstance(key, str)
        or not key
        or (item is not None and not isinstance(item, allowed))
        for key, item in data.items()
    ):
        raise ValueError(f"manifest {name} is invalid")
    return tuple(sorted(data.items()))


def _hash(value: object, name: str, *, optional: bool = False) -> str | None:
    result = _string(value, name, optional=optional)
    if result is not None and (
        len(result) != 64
        or any(character not in "0123456789abcdef" for character in result)
    ):
        raise ValueError(f"manifest {name} must be a lowercase SHA-256")
    return result


def _md5(value: object, name: str, *, optional: bool = False) -> str | None:
    result = _string(value, name, optional=optional)
    if result is not None and (
        len(result) != 32
        or any(character not in "0123456789abcdef" for character in result)
    ):
        raise ValueError(f"manifest {name} must be a lowercase MD5")
    return result


def _artifact(value: object, name: str) -> ArtifactFile:
    data = _mapping(value, name)
    if set(data) != {"path", "sha256", "size"}:
        raise ValueError(f"manifest {name} has unexpected fields")
    path = _required_string(data["path"], f"{name}.path")
    _artifact_path(path, f"{name}.path")
    digest = _hash(data["sha256"], f"{name}.sha256")
    assert digest is not None
    size = _integer(data["size"], f"{name}.size")
    assert size is not None
    if size == 0:
        raise ValueError(f"manifest {name}.size must be positive")
    return ArtifactFile(path, digest, size)


def _optional_artifact(value: object, name: str) -> ArtifactFile | None:
    return None if value is None else _artifact(value, name)


def load_bibliography(value: object) -> Bibliography:
    data = _mapping(value, "bibliography")
    _check_keys(
        data,
        {
            "authors",
            "citation_key",
            "collection_keys",
            "creators",
            "doi",
            "identifiers",
            "publication_date",
            "tags",
            "title",
            "url",
            "venue",
            "venue_fields",
            "year",
            "zotero_key",
            "zotero_uri",
        },
        "bibliography",
    )
    creators = []
    for index, raw in enumerate(
        _sequence(data.get("creators", []), "bibliography.creators")
    ):
        creator = _mapping(raw, f"bibliography.creators[{index}]")
        _check_keys(
            creator,
            {"creator_type", "first_name", "last_name", "name"},
            f"bibliography.creators[{index}]",
        )
        creators.append(
            CreatorState(
                _required_string(creator.get("creator_type"), "creator.creator_type"),
                str(creator.get("first_name", "")),
                str(creator.get("last_name", "")),
                str(creator.get("name", "")),
            )
        )
    identifiers = []
    for index, raw in enumerate(
        _sequence(data.get("identifiers", []), "bibliography.identifiers")
    ):
        identifier = _mapping(raw, f"bibliography.identifiers[{index}]")
        _check_keys(
            identifier,
            {"aliases", "kind", "normalized", "raw", "source"},
            f"bibliography.identifiers[{index}]",
        )
        identifiers.append(
            IdentifierState(
                _required_string(identifier.get("kind"), "identifier.kind"),
                _required_string(identifier.get("raw"), "identifier.raw"),
                _string(
                    identifier.get("normalized"), "identifier.normalized", optional=True
                ),
                _optional_strings(identifier.get("aliases", []), "identifier.aliases"),
                _required_string(identifier.get("source"), "identifier.source"),
            )
        )
    tags = []
    for index, raw in enumerate(_sequence(data.get("tags", []), "bibliography.tags")):
        tag = _mapping(raw, f"bibliography.tags[{index}]")
        _check_keys(tag, {"name", "type"}, f"bibliography.tags[{index}]")
        tag_type = _integer(tag.get("type"), "tag.type")
        assert tag_type is not None
        tags.append(TagState(_required_string(tag.get("name"), "tag.name"), tag_type))
    raw_venues = _sequence(data.get("venue_fields", []), "bibliography.venue_fields")
    venues: list[tuple[str, str]] = []
    for field in raw_venues:
        if not isinstance(field, list) or len(field) != 2:
            raise ValueError("manifest bibliography.venue_fields is invalid")
        venues.append(
            (
                _required_string(field[0], "bibliography.venue_fields.name"),
                _required_string(field[1], "bibliography.venue_fields.value"),
            )
        )
    year = _integer(data.get("year"), "bibliography.year", optional=True)
    return Bibliography(
        title=_string(data.get("title"), "bibliography.title", optional=True),
        authors=_optional_strings(data.get("authors", []), "bibliography.authors"),
        creators=tuple(creators),
        publication_date=_string(
            data.get("publication_date"), "bibliography.publication_date", optional=True
        ),
        year=year,
        venue_fields=tuple(venues),
        venue=_string(data.get("venue"), "bibliography.venue", optional=True),
        url=_string(data.get("url"), "bibliography.url", optional=True),
        doi=_string(data.get("doi"), "bibliography.doi", optional=True),
        citation_key=_string(
            data.get("citation_key"), "bibliography.citation_key", optional=True
        ),
        zotero_key=_string(
            data.get("zotero_key"), "bibliography.zotero_key", optional=True
        ),
        zotero_uri=_string(
            data.get("zotero_uri"), "bibliography.zotero_uri", optional=True
        ),
        tags=tuple(tags),
        collection_keys=_optional_strings(
            data.get("collection_keys", []), "bibliography.collection_keys"
        ),
        identifiers=tuple(identifiers),
    )


def _validate_manifest(manifest: PaperManifest) -> None:
    if (
        type(manifest.schema_version) is not int
        or manifest.schema_version != MANIFEST_SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported manifest schema {manifest.schema_version}")
    _required_string(manifest.slug, "slug")
    _required_string(manifest.source.canonical_id, "source.canonical_id")
    if manifest.source.kind not in {"manual", "zotero"}:
        raise ValueError("manifest source.kind is invalid")
    if manifest.source.kind == "zotero" and (
        manifest.source.library_type is None
        or manifest.source.library_id is None
        or manifest.source.item_key is None
    ):
        raise ValueError("manifest Zotero identity is incomplete")
    if manifest.source.kind == "zotero":
        expected_identity = (
            f"zotero:{manifest.source.library_type}:"
            f"{manifest.source.library_id}:{manifest.source.item_key}"
        )
        if manifest.source.canonical_id != expected_identity:
            raise ValueError("manifest Zotero canonical identity is inconsistent")
        if manifest.status.converted and manifest.bibliography.citation_key is None:
            raise ValueError("converted Zotero manifest requires a citation key")
    if manifest.document is not None:
        _hash(manifest.document.fingerprint.sha256, "document.fingerprint.sha256")
        if manifest.document.fingerprint.size <= 0:
            raise ValueError("manifest document fingerprint size must be positive")
        _md5(
            manifest.document.fingerprint.md5,
            "document.fingerprint.md5",
            optional=True,
        )
        if (
            manifest.source.kind == "zotero"
            and manifest.document.attachment_key is None
        ):
            raise ValueError("converted Zotero manifest requires an attachment key")
    paths = []
    artifacts = manifest.artifacts
    for item in (
        *((artifacts.markdown,) if artifacts.markdown else ()),
        *((artifacts.metadata,) if artifacts.metadata else ()),
        *artifacts.images,
        *(card.artifact for card in artifacts.cards),
        *artifacts.results,
    ):
        _artifact_dict(item)
        _artifact_path(item.path, "artifact.path")
        _hash(item.sha256, "artifact.sha256")
        if item.size <= 0:
            raise ValueError("manifest artifact size must be positive")
        paths.append(item.path)
    if len(paths) != len(set(paths)):
        raise ValueError("manifest artifact paths must be unique")
    for card in artifacts.cards:
        if card.provenance not in PROVENANCE_KINDS:
            raise ValueError("manifest card provenance is invalid")
        _settings(dict(card.request_settings), "card.request_settings")
        _hash(card.prompt_sha256, "card.prompt_sha256", optional=True)
        _hash(card.input_sha256, "card.input_sha256", optional=True)
        if card.provenance == "recorded" and (
            card.model is None
            or card.prompt_sha256 is None
            or card.input_sha256 is None
        ):
            raise ValueError("recorded card provenance is incomplete")
    if manifest.conversion.provenance not in PROVENANCE_KINDS:
        raise ValueError("manifest conversion provenance is invalid")
    _settings(dict(manifest.conversion.settings), "conversion.settings")
    status = manifest.status
    if status.complete and (
        not status.converted
        or status.unresolved
        or artifacts.markdown is None
        or artifacts.metadata is None
        or not artifacts.cards
        or not any(item.path == "results/INDEX.md" for item in artifacts.results)
    ):
        raise ValueError("complete manifest does not contain a valid complete bundle")
    if status.stale and not status.converted:
        raise ValueError("unconverted manifest cannot be stale")


def write_manifest(path: Path, manifest: PaperManifest) -> None:
    _validate_manifest(manifest)
    payload = (
        json.dumps(
            manifest_dict(manifest), ensure_ascii=False, indent=2, sort_keys=True
        ).encode()
        + b"\n"
    )
    if path.is_file() and path.read_bytes() == payload:
        return
    _atomic_write(path, payload)


def load_manifest(path: Path) -> PaperManifest:
    try:
        root = _mapping(json.loads(path.read_text(encoding="utf-8")), "root")
        _check_keys(
            root,
            {
                "artifacts",
                "bibliography",
                "conversion",
                "discovery",
                "document",
                "schema_version",
                "slug",
                "source",
                "status",
            },
            "root",
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load manifest {path}: {exc}") from exc
    if root.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(f"unsupported manifest schema {root.get('schema_version')}")
    try:
        source = _mapping(root["source"], "source")
        discovery = _mapping(root["discovery"], "discovery")
        _check_keys(
            source,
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
        _check_keys(
            discovery,
            {"attachment_version", "item_version", "server_id"},
            "discovery",
        )
        document_value = root.get("document")
        document = None
        if document_value is not None:
            document_data = _mapping(document_value, "document")
            _check_keys(document_data, {"attachment_key", "fingerprint"}, "document")
            fingerprint = _mapping(document_data["fingerprint"], "document.fingerprint")
            _check_keys(fingerprint, {"md5", "sha256", "size"}, "document.fingerprint")
            sha256 = _hash(fingerprint.get("sha256"), "document.fingerprint.sha256")
            size = _integer(fingerprint.get("size"), "document.fingerprint.size")
            assert sha256 is not None and size is not None
            if size == 0:
                raise ValueError("manifest document fingerprint size must be positive")
            document = SelectedDocument(
                attachment_key=_string(
                    document_data.get("attachment_key"),
                    "document.attachment_key",
                    optional=True,
                ),
                fingerprint=ContentFingerprint(
                    sha256=sha256,
                    size=size,
                    md5=_md5(
                        fingerprint.get("md5"),
                        "document.fingerprint.md5",
                        optional=True,
                    ),
                ),
            )
        artifacts_data = _mapping(root["artifacts"], "artifacts")
        _check_keys(
            artifacts_data,
            {"cards", "images", "markdown", "metadata", "results"},
            "artifacts",
        )
        cards = []
        for index, raw in enumerate(
            _sequence(artifacts_data.get("cards", []), "artifacts.cards")
        ):
            card = _mapping(raw, f"artifacts.cards[{index}]")
            _check_keys(
                card,
                {
                    "artifact",
                    "input_sha256",
                    "model",
                    "prompt_sha256",
                    "provenance",
                    "request_settings",
                },
                f"artifacts.cards[{index}]",
            )
            provenance = _required_string(card.get("provenance"), "card.provenance")
            if provenance not in PROVENANCE_KINDS:
                raise ValueError("manifest card provenance is invalid")
            cards.append(
                CardArtifact(
                    artifact=_artifact(card.get("artifact"), "card.artifact"),
                    model=_string(card.get("model"), "card.model", optional=True),
                    prompt_sha256=_hash(
                        card.get("prompt_sha256"), "card.prompt_sha256", optional=True
                    ),
                    input_sha256=_hash(
                        card.get("input_sha256"), "card.input_sha256", optional=True
                    ),
                    request_settings=_settings(
                        card.get("request_settings", {}), "card.request_settings"
                    ),
                    provenance=provenance,  # type: ignore[arg-type]
                )
            )
        conversion_data = _mapping(root["conversion"], "conversion")
        _check_keys(
            conversion_data,
            {"marker_version", "paper_extract_version", "provenance", "settings"},
            "conversion",
        )
        conversion_provenance = _required_string(
            conversion_data.get("provenance"), "conversion.provenance"
        )
        if conversion_provenance not in PROVENANCE_KINDS:
            raise ValueError("manifest conversion provenance is invalid")
        status = _mapping(root["status"], "status")
        _check_keys(
            status,
            {
                "active",
                "complete",
                "converted",
                "last_outcome",
                "source_available",
                "stale",
                "unresolved",
            },
            "status",
        )
        manifest = PaperManifest(
            schema_version=MANIFEST_SCHEMA_VERSION,
            source=SourceIdentity(
                kind=_required_string(source.get("kind"), "source.kind"),  # type: ignore[arg-type]
                canonical_id=_required_string(
                    source.get("canonical_id"), "source.canonical_id"
                ),
                library_type=_string(
                    source.get("library_type"), "source.library_type", optional=True
                ),
                library_id=_integer(
                    source.get("library_id"), "source.library_id", optional=True
                ),
                item_key=_string(
                    source.get("item_key"), "source.item_key", optional=True
                ),
                item_type=_string(
                    source.get("item_type"), "source.item_type", optional=True
                ),
            ),
            discovery=DiscoveryProvenance(
                server_id=_string(
                    discovery.get("server_id"), "discovery.server_id", optional=True
                ),
                item_version=_integer(
                    discovery.get("item_version"),
                    "discovery.item_version",
                    optional=True,
                ),
                attachment_version=_integer(
                    discovery.get("attachment_version"),
                    "discovery.attachment_version",
                    optional=True,
                ),
            ),
            slug=_required_string(root.get("slug"), "slug"),
            bibliography=load_bibliography(root["bibliography"]),
            document=document,
            artifacts=ArtifactInventory(
                markdown=_optional_artifact(
                    artifacts_data.get("markdown"), "artifacts.markdown"
                ),
                metadata=_optional_artifact(
                    artifacts_data.get("metadata"), "artifacts.metadata"
                ),
                images=tuple(
                    _artifact(item, "artifacts.images")
                    for item in _sequence(
                        artifacts_data.get("images", []), "artifacts.images"
                    )
                ),
                cards=tuple(cards),
                results=tuple(
                    _artifact(item, "artifacts.results")
                    for item in _sequence(
                        artifacts_data.get("results", []), "artifacts.results"
                    )
                ),
            ),
            status=ManifestStatus(
                source_available=_boolean(
                    status.get("source_available"), "status.source_available"
                ),
                converted=_boolean(status.get("converted"), "status.converted"),
                complete=_boolean(status.get("complete"), "status.complete"),
                stale=_boolean(status.get("stale"), "status.stale"),
                unresolved=_boolean(status.get("unresolved"), "status.unresolved"),
                active=_boolean(status.get("active"), "status.active"),
                last_outcome=_required_string(
                    status.get("last_outcome"), "status.last_outcome"
                ),
            ),
            conversion=ConversionProvenance(
                settings=_settings(
                    conversion_data.get("settings", {}), "conversion.settings"
                ),
                marker_version=_string(
                    conversion_data.get("marker_version"),
                    "conversion.marker_version",
                    optional=True,
                ),
                paper_extract_version=_string(
                    conversion_data.get("paper_extract_version"),
                    "conversion.paper_extract_version",
                    optional=True,
                ),
                provenance=conversion_provenance,  # type: ignore[arg-type]
            ),
        )
        _validate_manifest(manifest)
        return manifest
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("manifest"):
            raise
        raise ValueError(f"manifest {path} is invalid") from exc


def _card_records(
    paper_dir: Path,
    slug: str,
    previous: tuple[CardArtifact, ...],
    recorded: CardArtifact | None,
) -> tuple[CardArtifact, ...]:
    prior = {card.artifact.path: card for card in previous}
    if recorded is not None:
        prior[recorded.artifact.path] = recorded
    records = []
    for path in sorted(paper_dir.glob(f"{slug}-card-*.md")):
        relative = path.relative_to(paper_dir).as_posix()
        existing = prior.get(relative)
        records.append(
            existing
            if existing is not None
            else CardArtifact(
                artifact=artifact_file(path, root=paper_dir),
                model=None,
                prompt_sha256=None,
                input_sha256=None,
                provenance="legacy-observed",
            )
        )
    return tuple(records)


def _with_artifacts(
    manifest: PaperManifest,
    artifacts: ArtifactInventory,
    *,
    last_outcome: str | None,
) -> PaperManifest:
    converted = (
        artifacts.markdown is not None
        and artifacts.metadata is not None
        and manifest.document is not None
    )
    complete = (
        converted
        and bool(artifacts.cards)
        and any(item.path == "results/INDEX.md" for item in artifacts.results)
    )
    return replace(
        manifest,
        artifacts=artifacts,
        status=replace(
            manifest.status,
            converted=converted,
            complete=complete,
            unresolved=not complete,
            last_outcome=last_outcome or manifest.status.last_outcome,
        ),
    )


def refresh_artifacts(
    paper_dir: Path,
    manifest: PaperManifest,
    *,
    recorded_card: CardArtifact | None = None,
    refresh_conversion: bool = True,
    refresh_cards: bool = True,
    refresh_results: bool = True,
    last_outcome: str | None = None,
) -> PaperManifest:
    prior = manifest.artifacts
    if refresh_conversion:
        markdown_path = paper_dir / f"{manifest.slug}.md"
        metadata_path = paper_dir / f"{manifest.slug}_meta.json"
        markdown = (
            artifact_file(markdown_path, root=paper_dir)
            if markdown_path.is_file()
            else None
        )
        metadata = (
            artifact_file(metadata_path, root=paper_dir)
            if metadata_path.is_file()
            else None
        )
        images = tuple(
            artifact_file(path, root=paper_dir)
            for path in sorted(paper_dir.iterdir())
            if path.is_file() and path.suffix.casefold() in IMAGE_SUFFIXES
        )
    else:
        markdown, metadata, images = prior.markdown, prior.metadata, prior.images
    cards = (
        _card_records(paper_dir, manifest.slug, prior.cards, recorded_card)
        if refresh_cards
        else prior.cards
    )
    if refresh_results:
        results_dir = paper_dir / "results"
        results = (
            tuple(
                artifact_file(path, root=paper_dir)
                for path in sorted(results_dir.rglob("*"))
                if path.is_file()
            )
            if results_dir.is_dir()
            else ()
        )
    else:
        results = prior.results
    return _with_artifacts(
        manifest,
        ArtifactInventory(markdown, metadata, images, cards, results),
        last_outcome=last_outcome,
    )


def record_card_artifact(
    paper_dir: Path,
    slug: str,
    *,
    card_path: Path,
    model: str,
    prompt: str,
    generation_input: str,
    request_settings: tuple[tuple[str, str | int | bool | None], ...],
) -> PaperManifest | None:
    path = manifest_path(paper_dir, slug)
    if not path.is_file():
        return None
    manifest = load_manifest(path)
    record = CardArtifact(
        artifact=artifact_file(card_path, root=paper_dir),
        model=model,
        prompt_sha256=sha256_text(prompt),
        input_sha256=sha256_text(generation_input),
        request_settings=tuple(sorted(request_settings)),
    )
    updated = refresh_artifacts(
        paper_dir,
        manifest,
        recorded_card=record,
        refresh_conversion=False,
        refresh_results=False,
        last_outcome="card generated",
    )
    write_manifest(path, updated)
    return updated


def record_results_artifacts(paper_dir: Path, slug: str) -> PaperManifest | None:
    path = manifest_path(paper_dir, slug)
    if not path.is_file():
        return None
    manifest = load_manifest(path)
    updated = refresh_artifacts(
        paper_dir,
        manifest,
        refresh_conversion=False,
        refresh_cards=False,
        last_outcome="results harvested",
    )
    write_manifest(path, updated)
    return updated


def record_markdown_artifact(paper_dir: Path, manifest: PaperManifest) -> PaperManifest:
    markdown_path = paper_dir / f"{manifest.slug}.md"
    artifacts = replace(
        manifest.artifacts,
        markdown=artifact_file(markdown_path, root=paper_dir),
    )
    return _with_artifacts(manifest, artifacts, last_outcome=None)


def verify_artifacts(paper_dir: Path, manifest: PaperManifest) -> tuple[str, ...]:
    problems: list[str] = []
    inventory = manifest.artifacts
    artifacts = (
        *((inventory.markdown,) if inventory.markdown else ()),
        *((inventory.metadata,) if inventory.metadata else ()),
        *inventory.images,
        *(card.artifact for card in inventory.cards),
        *inventory.results,
    )
    for expected in artifacts:
        path = paper_dir.joinpath(*PurePosixPath(expected.path).parts)
        try:
            actual = artifact_file(path, root=paper_dir)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if actual != expected:
            problems.append(f"artifact checksum mismatch: {expected.path}")
    if manifest.status.complete:
        if inventory.markdown is None or inventory.metadata is None:
            problems.append("complete bundle is missing conversion artifacts")
        if not inventory.cards:
            problems.append("complete bundle is missing a card")
        if not any(item.path == "results/INDEX.md" for item in inventory.results):
            problems.append("complete bundle is missing results/INDEX.md")
    return tuple(problems)
