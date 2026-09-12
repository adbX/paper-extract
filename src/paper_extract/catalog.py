"""Per-paper state, generated frontmatter, and catalog record contracts."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class CreatorState:
    creator_type: str
    first_name: str
    last_name: str
    name: str


@dataclass(frozen=True, slots=True)
class TagState:
    name: str
    type: int


@dataclass(frozen=True, slots=True)
class IdentifierState:
    kind: str
    raw: str
    normalized: str | None
    aliases: tuple[str, ...]
    source: str


@dataclass(frozen=True, slots=True)
class Bibliography:
    title: str | None = None
    authors: tuple[str, ...] = ()
    creators: tuple[CreatorState, ...] = ()
    publication_date: str | None = None
    year: int | None = None
    venue_fields: tuple[tuple[str, str], ...] = ()
    venue: str | None = None
    url: str | None = None
    doi: str | None = None
    citation_key: str | None = None
    zotero_key: str | None = None
    zotero_uri: str | None = None
    tags: tuple[TagState, ...] = ()
    collection_keys: tuple[str, ...] = ()
    identifiers: tuple[IdentifierState, ...] = ()


@dataclass(frozen=True, slots=True)
class FileFingerprint:
    sha256: str
    size: int
    mtime_ns: int
    device: int
    inode: int
    md5: str | None = None


@dataclass(frozen=True, slots=True)
class SourceState:
    kind: str
    identity: str
    path: str | None
    server_id: str | None = None
    library_type: str | None = None
    library_id: int | None = None
    item_key: str | None = None
    item_version: int | None = None
    item_type: str | None = None


@dataclass(frozen=True, slots=True)
class AttachmentState:
    key: str | None
    filename: str | None
    content_type: str | None
    link_mode: str | None
    availability: str
    path: str | None
    diagnostics: tuple[str, ...] = ()
    fingerprint: FileFingerprint | None = None
    local_version: int | None = None
    parent_key: str | None = None
    title: str | None = None
    enclosure_uri: str | None = None
    zotero_md5: str | None = None
    zotero_mtime: int | None = None
    local_size: int | None = None
    local_mtime_ns: int | None = None
    local_device: int | None = None
    local_inode: int | None = None


@dataclass(frozen=True, slots=True)
class ArtifactState:
    markdown: str | None
    metadata: str | None
    images: tuple[str, ...] = ()
    cards: tuple[str, ...] = ()
    results: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PaperStatus:
    selected: bool
    source_available: bool
    converted: bool
    stale: bool
    unresolved: bool
    active: bool
    last_outcome: str


@dataclass(frozen=True, slots=True)
class Provenance:
    conversion: tuple[tuple[str, str | int | bool | None], ...]
    marker_version: str | None = None
    paper_extract_version: str | None = None


@dataclass(frozen=True, slots=True)
class PaperState:
    schema_version: int
    source: SourceState
    slug: str
    bibliography: Bibliography
    attachments: tuple[AttachmentState, ...]
    primary_attachment_key: str | None
    attachment_resolution: str | None
    converted_fingerprint: FileFingerprint | None
    current_fingerprint: FileFingerprint | None
    artifacts: ArtifactState
    status: PaperStatus
    provenance: Provenance


@dataclass(frozen=True, slots=True)
class CatalogRecord:
    schema_version: int
    canonical_id: str
    source_kind: str
    slug: str
    bibliography: Bibliography
    artifact_directory: str | None
    markdown: str | None
    cards: tuple[str, ...]
    results: tuple[str, ...]
    active: bool
    source_available: bool
    converted: bool
    stale: bool
    unresolved: bool


def atomic_write(path: Path, data: bytes) -> None:
    """Atomically replace one file with fully written bytes."""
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


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_frontmatter(bibliography: Bibliography, *, stale: bool) -> bytes:
    """Render producer-owned YAML with stable ordering and no empty values."""
    lines = ["---"]
    if bibliography.title:
        lines.append(f"title: {_quoted(bibliography.title)}")
    if bibliography.authors:
        lines.append("authors:")
        lines.extend(f"  - {_quoted(author)}" for author in bibliography.authors)
    scalar_values: tuple[tuple[str, str | int | None], ...] = (
        ("year", bibliography.year),
        ("venue", bibliography.venue),
        ("doi", bibliography.doi),
        ("citation-key", bibliography.citation_key),
        ("zotero-key", bibliography.zotero_key),
        ("zotero-uri", bibliography.zotero_uri),
    )
    for key, value in scalar_values:
        if value is None or value == "":
            continue
        lines.append(f"{key}: {_quoted(value) if isinstance(value, str) else value}")
    lines.append(f"paper-extract-stale: {'true' if stale else 'false'}")
    lines.extend(("---", ""))
    return ("\n".join(lines) + "\n").encode()


def _marker_body(markdown: bytes) -> bytes:
    if not markdown.startswith(b"---\n"):
        return markdown
    closing = markdown.find(b"\n---\n\n", 4)
    if closing < 0:
        raise ValueError("existing Markdown starts with malformed frontmatter")
    header = markdown[4:closing]
    if b"paper-extract-stale:" not in header:
        raise ValueError("existing Markdown frontmatter is not owned by paper-extract")
    return markdown[closing + len(b"\n---\n\n") :]


def prepend_frontmatter(
    markdown_path: Path, bibliography: Bibliography, *, stale: bool
) -> None:
    """Prepend producer metadata while preserving every Marker body byte."""
    atomic_write(
        markdown_path,
        render_frontmatter(bibliography, stale=stale) + markdown_path.read_bytes(),
    )


def write_frontmatter(
    markdown_path: Path, bibliography: Bibliography, *, stale: bool
) -> None:
    """Replace existing producer frontmatter without changing the Marker body."""
    body = _marker_body(markdown_path.read_bytes())
    atomic_write(markdown_path, render_frontmatter(bibliography, stale=stale) + body)


def state_path(paper_dir: Path, slug: str) -> Path:
    return paper_dir / f"{slug}_paper.json"


def _fingerprint_dict(value: FileFingerprint) -> dict[str, object]:
    return {
        "device": value.device,
        "inode": value.inode,
        "md5": value.md5,
        "mtime_ns": value.mtime_ns,
        "sha256": value.sha256,
        "size": value.size,
    }


def _bibliography_dict(value: Bibliography) -> dict[str, object]:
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


def state_dict(state: PaperState) -> dict[str, object]:
    """Return the explicit on-disk representation of one paper state."""
    return {
        "artifacts": {
            "cards": list(state.artifacts.cards),
            "images": list(state.artifacts.images),
            "markdown": state.artifacts.markdown,
            "metadata": state.artifacts.metadata,
            "results": list(state.artifacts.results),
        },
        "attachments": {
            "items": [
                {
                    "availability": attachment.availability,
                    "content_type": attachment.content_type,
                    "diagnostics": list(attachment.diagnostics),
                    "enclosure_uri": attachment.enclosure_uri,
                    "filename": attachment.filename,
                    "fingerprint": (
                        _fingerprint_dict(attachment.fingerprint)
                        if attachment.fingerprint
                        else None
                    ),
                    "key": attachment.key,
                    "link_mode": attachment.link_mode,
                    "local_device": attachment.local_device,
                    "local_inode": attachment.local_inode,
                    "local_mtime_ns": attachment.local_mtime_ns,
                    "local_size": attachment.local_size,
                    "local_version": attachment.local_version,
                    "parent_key": attachment.parent_key,
                    "path": attachment.path,
                    "title": attachment.title,
                    "zotero_md5": attachment.zotero_md5,
                    "zotero_mtime": attachment.zotero_mtime,
                }
                for attachment in state.attachments
            ],
            "primary_key": state.primary_attachment_key,
            "unresolved_reason": state.attachment_resolution,
        },
        "bibliography": _bibliography_dict(state.bibliography),
        "fingerprints": {
            "converted": (
                _fingerprint_dict(state.converted_fingerprint)
                if state.converted_fingerprint
                else None
            ),
            "current": (
                _fingerprint_dict(state.current_fingerprint)
                if state.current_fingerprint
                else None
            ),
        },
        "provenance": {
            "conversion": dict(state.provenance.conversion),
            "marker_version": state.provenance.marker_version,
            "paper_extract_version": state.provenance.paper_extract_version,
        },
        "schema_version": state.schema_version,
        "slug": state.slug,
        "source": {
            "identity": state.source.identity,
            "item_key": state.source.item_key,
            "item_type": state.source.item_type,
            "item_version": state.source.item_version,
            "kind": state.source.kind,
            "library_id": state.source.library_id,
            "library_type": state.source.library_type,
            "path": state.source.path,
            "server_id": state.source.server_id,
        },
        "state": {
            "active": state.status.active,
            "converted": state.status.converted,
            "last_outcome": state.status.last_outcome,
            "selected": state.status.selected,
            "source_available": state.status.source_available,
            "stale": state.status.stale,
            "unresolved": state.status.unresolved,
        },
    }


def write_state(path: Path, state: PaperState) -> None:
    if (
        type(state.schema_version) is not int
        or state.schema_version != STATE_SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported paper state schema {state.schema_version}")
    _string(state.source.kind, "source.kind")
    _string(state.source.identity, "source.identity")
    _string(state.source.path, "source.path", optional=True)
    for name, value in (
        ("source.server_id", state.source.server_id),
        ("source.library_type", state.source.library_type),
        ("source.item_key", state.source.item_key),
        ("source.item_type", state.source.item_type),
    ):
        _string(value, name, optional=True)
    _optional_integer(state.source.library_id, "source.library_id")
    _optional_integer(state.source.item_version, "source.item_version")
    _string(state.slug, "slug")
    bibliography = state.bibliography
    for name, value in (
        ("bibliography.title", bibliography.title),
        ("bibliography.publication_date", bibliography.publication_date),
        ("bibliography.venue", bibliography.venue),
        ("bibliography.url", bibliography.url),
        ("bibliography.doi", bibliography.doi),
        ("bibliography.citation_key", bibliography.citation_key),
        ("bibliography.zotero_key", bibliography.zotero_key),
        ("bibliography.zotero_uri", bibliography.zotero_uri),
    ):
        _string(value, name, optional=True)
    _optional_integer(bibliography.year, "bibliography.year")
    for name, values in (
        ("bibliography.authors", bibliography.authors),
        ("bibliography.collection_keys", bibliography.collection_keys),
    ):
        for value in values:
            _string(value, name)
    for creator in bibliography.creators:
        _string(creator.creator_type, "bibliography.creators.creator_type")
        for value in (creator.first_name, creator.last_name, creator.name):
            if not isinstance(value, str):
                raise ValueError(
                    "paper state bibliography creator names must be strings"
                )
    for name, value in bibliography.venue_fields:
        _string(name, "bibliography.venue_fields.name")
        _string(value, "bibliography.venue_fields.value")
    for tag in bibliography.tags:
        _string(tag.name, "bibliography.tags.name")
        _required_integer(tag.type, "bibliography.tags.type")
    for identifier in bibliography.identifiers:
        _string(identifier.kind, "bibliography.identifiers.kind")
        _string(identifier.raw, "bibliography.identifiers.raw")
        _string(
            identifier.normalized,
            "bibliography.identifiers.normalized",
            optional=True,
        )
        _string(identifier.source, "bibliography.identifiers.source")
        for alias in identifier.aliases:
            _string(alias, "bibliography.identifiers.aliases")
    for attachment in state.attachments:
        for name, value in (
            ("attachments.key", attachment.key),
            ("attachments.filename", attachment.filename),
            ("attachments.content_type", attachment.content_type),
            ("attachments.link_mode", attachment.link_mode),
            ("attachments.path", attachment.path),
            ("attachments.parent_key", attachment.parent_key),
            ("attachments.title", attachment.title),
            ("attachments.enclosure_uri", attachment.enclosure_uri),
            ("attachments.zotero_md5", attachment.zotero_md5),
        ):
            _string(value, name, optional=True)
        _string(attachment.availability, "attachments.availability")
        _optional_integer(attachment.local_version, "attachments.local_version")
        _optional_integer(attachment.zotero_mtime, "attachments.zotero_mtime")
        _optional_integer(attachment.local_size, "attachments.local_size")
        _optional_integer(attachment.local_mtime_ns, "attachments.local_mtime_ns")
        _optional_integer(attachment.local_device, "attachments.local_device")
        _optional_integer(attachment.local_inode, "attachments.local_inode")
        for diagnostic in attachment.diagnostics:
            _string(diagnostic, "attachments.diagnostics")
        if attachment.fingerprint is not None:
            _fingerprint(_fingerprint_dict(attachment.fingerprint), "attachment")
    _string(
        state.primary_attachment_key,
        "attachments.primary_key",
        optional=True,
    )
    _string(
        state.attachment_resolution,
        "attachments.unresolved_reason",
        optional=True,
    )
    _artifact(state.artifacts.markdown, "artifacts.markdown", optional=True)
    _artifact(state.artifacts.metadata, "artifacts.metadata", optional=True)
    for name, values in (
        ("artifacts.images", state.artifacts.images),
        ("artifacts.cards", state.artifacts.cards),
        ("artifacts.results", state.artifacts.results),
    ):
        for value in values:
            _artifact(value, name)
    if state.converted_fingerprint is not None:
        _fingerprint(_fingerprint_dict(state.converted_fingerprint), "converted")
    if state.current_fingerprint is not None:
        _fingerprint(_fingerprint_dict(state.current_fingerprint), "current")
    if state.status.converted and (
        state.converted_fingerprint is None
        or state.artifacts.markdown is None
        or state.artifacts.metadata is None
    ):
        raise ValueError("paper state converted record is missing artifacts")
    if state.status.stale and not state.status.converted:
        raise ValueError("paper state unresolved record cannot be stale")
    for status_name, status_value in (
        ("state.selected", state.status.selected),
        ("state.source_available", state.status.source_available),
        ("state.converted", state.status.converted),
        ("state.stale", state.status.stale),
        ("state.unresolved", state.status.unresolved),
        ("state.active", state.status.active),
    ):
        _boolean(status_value, status_name)
    _string(state.status.last_outcome, "state.last_outcome")
    _conversion_values(dict(state.provenance.conversion))
    _string(
        state.provenance.marker_version,
        "provenance.marker_version",
        optional=True,
    )
    _string(
        state.provenance.paper_extract_version,
        "provenance.paper_extract_version",
        optional=True,
    )
    payload = (
        json.dumps(
            state_dict(state), ensure_ascii=False, indent=2, sort_keys=True
        ).encode()
        + b"\n"
    )
    atomic_write(path, payload)


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"paper state {name} must be an object")
    return value


def _strings(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError(f"paper state {name} must be a string list")
    return tuple(value)


def _string(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"paper state {name} must be a nonempty string")
    return value


def _required_string(value: object, name: str) -> str:
    result = _string(value, name)
    assert result is not None
    return result


def _text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"paper state {name} must be a string")
    return value


def _boolean(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"paper state {name} must be true or false")
    return value


def _optional_integer(value: object, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"paper state {name} must be an integer")
    return value


def _required_integer(value: object, name: str) -> int:
    result = _optional_integer(value, name)
    if result is None:
        raise ValueError(f"paper state {name} must be an integer")
    return result


def _artifact(value: object, name: str, *, optional: bool = False) -> str | None:
    path_value = _string(value, name, optional=optional)
    if path_value is None:
        return None
    path = PurePosixPath(path_value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"paper state {name} must be relative to its paper directory")
    return path.as_posix()


def _artifacts(value: object, name: str) -> tuple[str, ...]:
    paths = _strings(value, name)
    validated = tuple(_artifact(path, name) for path in paths)
    if any(path is None for path in validated):
        raise ValueError(f"paper state {name} contains an empty path")
    return validated  # type: ignore[return-value]


def _fingerprint(value: object, name: str) -> FileFingerprint:
    data = _mapping(value, name)
    try:
        sha256 = _required_string(data["sha256"], f"{name}.sha256")
        md5 = _string(data.get("md5"), f"{name}.md5", optional=True)
        integers = {
            field: _optional_integer(data[field], f"{name}.{field}")
            for field in ("size", "mtime_ns", "device", "inode")
        }
        if (
            len(sha256) != 64
            or any(character not in "0123456789abcdef" for character in sha256)
            or (
                md5 is not None
                and (
                    len(md5) != 32
                    or any(character not in "0123456789abcdef" for character in md5)
                )
            )
            or any(value is None or value < 0 for value in integers.values())
        ):
            raise ValueError
        return FileFingerprint(
            sha256=sha256,
            size=integers["size"],  # type: ignore[arg-type]
            mtime_ns=integers["mtime_ns"],  # type: ignore[arg-type]
            device=integers["device"],  # type: ignore[arg-type]
            inode=integers["inode"],  # type: ignore[arg-type]
            md5=md5,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"paper state {name} is invalid") from exc


def _optional_fingerprint(value: object, name: str) -> FileFingerprint | None:
    return None if value is None else _fingerprint(value, name)


def _conversion_values(
    value: dict[str, Any],
) -> tuple[tuple[str, str | int | bool | None], ...]:
    allowed = (str, int, bool)
    if any(
        not isinstance(key, str)
        or not key
        or (item is not None and not isinstance(item, allowed))
        for key, item in value.items()
    ):
        raise ValueError("paper state provenance.conversion is invalid")
    return tuple(sorted(value.items()))


def load_state(path: Path) -> PaperState:
    """Load one state file and reject incompatible or malformed records."""
    try:
        root = _mapping(json.loads(path.read_text(encoding="utf-8")), "root")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load paper state {path}: {exc}") from exc
    if (
        type(root.get("schema_version")) is not int
        or root.get("schema_version") != STATE_SCHEMA_VERSION
    ):
        raise ValueError(f"unsupported paper state schema {root.get('schema_version')}")

    try:
        source = _mapping(root["source"], "source")
        bibliography = _mapping(root["bibliography"], "bibliography")
        fingerprints = _mapping(root["fingerprints"], "fingerprints")
        artifacts = _mapping(root["artifacts"], "artifacts")
        status = _mapping(root["state"], "state")
        provenance = _mapping(root["provenance"], "provenance")
        conversion = _mapping(provenance["conversion"], "provenance.conversion")
        creators_value = bibliography.get("creators", [])
        if not isinstance(creators_value, list):
            raise ValueError("paper state bibliography.creators must be a list")
        creators = []
        for index, value in enumerate(creators_value):
            creator = _mapping(value, f"bibliography.creators[{index}]")
            creators.append(
                CreatorState(
                    creator_type=_required_string(
                        creator["creator_type"],
                        f"bibliography.creators[{index}].creator_type",
                    ),
                    first_name=_text(
                        creator["first_name"],
                        f"bibliography.creators[{index}].first_name",
                    ),
                    last_name=_text(
                        creator["last_name"],
                        f"bibliography.creators[{index}].last_name",
                    ),
                    name=_text(
                        creator["name"],
                        f"bibliography.creators[{index}].name",
                    ),
                )
            )

        tags_value = bibliography.get("tags", [])
        if not isinstance(tags_value, list):
            raise ValueError("paper state bibliography.tags must be a list")
        tags = []
        for index, value in enumerate(tags_value):
            tag = _mapping(value, f"bibliography.tags[{index}]")
            tag_type = _required_integer(
                tag["type"], f"bibliography.tags[{index}].type"
            )
            tags.append(
                TagState(
                    name=_required_string(
                        tag["name"], f"bibliography.tags[{index}].name"
                    ),
                    type=tag_type,
                )
            )

        identifiers_value = bibliography.get("identifiers", [])
        if not isinstance(identifiers_value, list):
            raise ValueError("paper state bibliography.identifiers must be a list")
        identifiers = []
        for index, value in enumerate(identifiers_value):
            identifier = _mapping(value, f"bibliography.identifiers[{index}]")
            identifiers.append(
                IdentifierState(
                    kind=_required_string(
                        identifier["kind"],
                        f"bibliography.identifiers[{index}].kind",
                    ),
                    raw=_required_string(
                        identifier["raw"],
                        f"bibliography.identifiers[{index}].raw",
                    ),
                    normalized=_string(
                        identifier.get("normalized"),
                        f"bibliography.identifiers[{index}].normalized",
                        optional=True,
                    ),
                    aliases=_strings(
                        identifier.get("aliases", []),
                        f"bibliography.identifiers[{index}].aliases",
                    ),
                    source=_required_string(
                        identifier["source"],
                        f"bibliography.identifiers[{index}].source",
                    ),
                )
            )

        venue_fields_value = bibliography.get("venue_fields", [])
        if not isinstance(venue_fields_value, list) or not all(
            isinstance(field, list)
            and len(field) == 2
            and all(isinstance(part, str) and part.strip() for part in field)
            for field in venue_fields_value
        ):
            raise ValueError("paper state bibliography.venue_fields is invalid")

        attachment_group = _mapping(root["attachments"], "attachments")
        attachment_records = attachment_group.get("items", [])
        if not isinstance(attachment_records, list):
            raise ValueError("paper state attachments must be a list")
        attachments = []
        for index, value in enumerate(attachment_records):
            attachment = _mapping(value, f"attachments[{index}]")
            attachments.append(
                AttachmentState(
                    key=_string(
                        attachment.get("key"),
                        f"attachments[{index}].key",
                        optional=True,
                    ),
                    filename=_string(
                        attachment.get("filename"),
                        f"attachments[{index}].filename",
                        optional=True,
                    ),
                    content_type=_string(
                        attachment.get("content_type"),
                        f"attachments[{index}].content_type",
                        optional=True,
                    ),
                    link_mode=_string(
                        attachment.get("link_mode"),
                        f"attachments[{index}].link_mode",
                        optional=True,
                    ),
                    availability=_required_string(
                        attachment["availability"],
                        f"attachments[{index}].availability",
                    ),
                    path=_string(
                        attachment.get("path"),
                        f"attachments[{index}].path",
                        optional=True,
                    ),
                    diagnostics=_strings(
                        attachment.get("diagnostics", []),
                        f"attachments[{index}].diagnostics",
                    ),
                    fingerprint=(
                        _fingerprint(
                            attachment["fingerprint"],
                            f"attachments[{index}].fingerprint",
                        )
                        if attachment.get("fingerprint") is not None
                        else None
                    ),
                    local_version=_optional_integer(
                        attachment.get("local_version"),
                        f"attachments[{index}].local_version",
                    ),
                    parent_key=_string(
                        attachment.get("parent_key"),
                        f"attachments[{index}].parent_key",
                        optional=True,
                    ),
                    title=_string(
                        attachment.get("title"),
                        f"attachments[{index}].title",
                        optional=True,
                    ),
                    enclosure_uri=_string(
                        attachment.get("enclosure_uri"),
                        f"attachments[{index}].enclosure_uri",
                        optional=True,
                    ),
                    zotero_md5=_string(
                        attachment.get("zotero_md5"),
                        f"attachments[{index}].zotero_md5",
                        optional=True,
                    ),
                    zotero_mtime=_optional_integer(
                        attachment.get("zotero_mtime"),
                        f"attachments[{index}].zotero_mtime",
                    ),
                    local_size=_optional_integer(
                        attachment.get("local_size"),
                        f"attachments[{index}].local_size",
                    ),
                    local_mtime_ns=_optional_integer(
                        attachment.get("local_mtime_ns"),
                        f"attachments[{index}].local_mtime_ns",
                    ),
                    local_device=_optional_integer(
                        attachment.get("local_device"),
                        f"attachments[{index}].local_device",
                    ),
                    local_inode=_optional_integer(
                        attachment.get("local_inode"),
                        f"attachments[{index}].local_inode",
                    ),
                )
            )

        loaded = PaperState(
            schema_version=STATE_SCHEMA_VERSION,
            source=SourceState(
                kind=_required_string(source["kind"], "source.kind"),
                identity=_required_string(source["identity"], "source.identity"),
                path=_string(source.get("path"), "source.path", optional=True),
                server_id=_string(
                    source.get("server_id"), "source.server_id", optional=True
                ),
                library_type=_string(
                    source.get("library_type"),
                    "source.library_type",
                    optional=True,
                ),
                library_id=_optional_integer(
                    source.get("library_id"), "source.library_id"
                ),
                item_key=_string(
                    source.get("item_key"), "source.item_key", optional=True
                ),
                item_version=_optional_integer(
                    source.get("item_version"), "source.item_version"
                ),
                item_type=_string(
                    source.get("item_type"), "source.item_type", optional=True
                ),
            ),
            slug=_required_string(root["slug"], "slug"),
            bibliography=Bibliography(
                title=_string(
                    bibliography.get("title"), "bibliography.title", optional=True
                ),
                authors=_strings(bibliography.get("authors", []), "authors"),
                creators=tuple(creators),
                publication_date=_string(
                    bibliography.get("publication_date"),
                    "bibliography.publication_date",
                    optional=True,
                ),
                year=_optional_integer(bibliography.get("year"), "bibliography.year"),
                venue_fields=tuple(tuple(field) for field in venue_fields_value),
                venue=_string(
                    bibliography.get("venue"), "bibliography.venue", optional=True
                ),
                url=_string(bibliography.get("url"), "bibliography.url", optional=True),
                doi=_string(bibliography.get("doi"), "bibliography.doi", optional=True),
                citation_key=_string(
                    bibliography.get("citation_key"),
                    "bibliography.citation_key",
                    optional=True,
                ),
                zotero_key=_string(
                    bibliography.get("zotero_key"),
                    "bibliography.zotero_key",
                    optional=True,
                ),
                zotero_uri=_string(
                    bibliography.get("zotero_uri"),
                    "bibliography.zotero_uri",
                    optional=True,
                ),
                tags=tuple(tags),
                collection_keys=_strings(
                    bibliography.get("collection_keys", []),
                    "bibliography.collection_keys",
                ),
                identifiers=tuple(identifiers),
            ),
            attachments=tuple(attachments),
            primary_attachment_key=_string(
                attachment_group.get("primary_key"),
                "attachments.primary_key",
                optional=True,
            ),
            attachment_resolution=_string(
                attachment_group.get("unresolved_reason"),
                "attachments.unresolved_reason",
                optional=True,
            ),
            converted_fingerprint=_optional_fingerprint(
                fingerprints["converted"], "fingerprints.converted"
            ),
            current_fingerprint=_optional_fingerprint(
                fingerprints["current"], "fingerprints.current"
            ),
            artifacts=ArtifactState(
                markdown=_artifact(
                    artifacts.get("markdown"),
                    "artifacts.markdown",
                    optional=True,
                ),
                metadata=_artifact(
                    artifacts.get("metadata"),
                    "artifacts.metadata",
                    optional=True,
                ),
                images=_artifacts(artifacts.get("images", []), "artifacts.images"),
                cards=_artifacts(artifacts.get("cards", []), "artifacts.cards"),
                results=_artifacts(artifacts.get("results", []), "artifacts.results"),
            ),
            status=PaperStatus(
                selected=_boolean(status["selected"], "state.selected"),
                source_available=_boolean(
                    status["source_available"], "state.source_available"
                ),
                converted=_boolean(status["converted"], "state.converted"),
                stale=_boolean(status["stale"], "state.stale"),
                unresolved=_boolean(status["unresolved"], "state.unresolved"),
                active=_boolean(status["active"], "state.active"),
                last_outcome=_required_string(
                    status["last_outcome"], "state.last_outcome"
                ),
            ),
            provenance=Provenance(
                conversion=_conversion_values(conversion),
                marker_version=_string(
                    provenance.get("marker_version"),
                    "provenance.marker_version",
                    optional=True,
                ),
                paper_extract_version=_string(
                    provenance.get("paper_extract_version"),
                    "provenance.paper_extract_version",
                    optional=True,
                ),
            ),
        )
        if loaded.status.converted and (
            loaded.converted_fingerprint is None
            or loaded.artifacts.markdown is None
            or loaded.artifacts.metadata is None
        ):
            raise ValueError("paper state converted record is missing artifacts")
        if loaded.status.stale and not loaded.status.converted:
            raise ValueError("paper state unresolved record cannot be stale")
        return loaded
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("paper state"):
            raise
        raise ValueError(f"paper state {path} is invalid") from exc


def mark_stale(
    paper_dir: Path, state: PaperState, current: FileFingerprint
) -> PaperState:
    """Record current source identity and update only owned Markdown metadata."""
    if state.converted_fingerprint is None or state.artifacts.markdown is None:
        raise ValueError("cannot mark an unconverted paper stale")
    stale = current.sha256 != state.converted_fingerprint.sha256
    updated = replace(
        state,
        current_fingerprint=current,
        status=replace(
            state.status,
            source_available=True,
            stale=stale,
            last_outcome="source changed" if stale else "source unchanged",
        ),
    )
    markdown_path = paper_dir / state.artifacts.markdown
    previous_markdown = markdown_path.read_bytes()
    write_frontmatter(markdown_path, state.bibliography, stale=stale)
    try:
        write_state(state_path(paper_dir, state.slug), updated)
    except BaseException:
        atomic_write(markdown_path, previous_markdown)
        raise
    return updated


def record_artifacts(paper_dir: Path, slug: str) -> PaperState | None:
    """Refresh card and result paths when a standalone command changes them."""
    path = state_path(paper_dir, slug)
    if not path.exists():
        return None
    state = load_state(path)
    cards = tuple(sorted(card.name for card in paper_dir.glob(f"{slug}-card-*.md")))
    results_dir = paper_dir / "results"
    results = (
        tuple(
            sorted(
                artifact.relative_to(paper_dir).as_posix()
                for artifact in results_dir.rglob("*")
                if artifact.is_file()
            )
        )
        if results_dir.is_dir()
        else ()
    )
    updated = replace(
        state,
        artifacts=replace(state.artifacts, cards=cards, results=results),
    )
    write_state(path, updated)
    return updated


def _relative(path: Path, workspace: Path) -> str:
    return Path(os.path.relpath(path.resolve(), workspace.resolve())).as_posix()


def catalog_record(
    state: PaperState, *, paper_dir: Path, workspace: Path
) -> CatalogRecord:
    """Build a privacy-safe record containing only workspace-relative artifact paths."""
    directory = _relative(paper_dir, workspace) if state.status.converted else None
    markdown = (
        _relative(paper_dir / state.artifacts.markdown, workspace)
        if state.artifacts.markdown
        else None
    )
    return CatalogRecord(
        schema_version=state.schema_version,
        canonical_id=state.source.identity,
        source_kind=state.source.kind,
        slug=state.slug,
        bibliography=state.bibliography,
        artifact_directory=directory,
        markdown=markdown,
        cards=tuple(
            _relative(paper_dir / card, workspace) for card in state.artifacts.cards
        ),
        results=tuple(
            _relative(paper_dir / result, workspace)
            for result in state.artifacts.results
        ),
        active=state.status.active,
        source_available=state.status.source_available,
        converted=state.status.converted,
        stale=state.status.stale,
        unresolved=state.status.unresolved,
    )
