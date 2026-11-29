"""Deterministic local paper catalog generation and metadata queries."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Sequence, cast
from urllib.parse import unquote

from .catalog import (
    STATE_SCHEMA_VERSION,
    Bibliography,
    CatalogRecord,
    CreatorState,
    IdentifierState,
    TagState,
    atomic_write,
)
from .manifest import PaperManifest, load_manifest, verify_artifacts

FIELDS = (
    "doi",
    "arxiv",
    "citation-key",
    "zotero-key",
    "title",
    "author",
    "venue",
    "tag",
    "year",
)
WHITESPACE_RE = re.compile(r"\s+")
DOI_PREFIX_RE = re.compile(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", re.I)
ARXIV_PREFIX_RE = re.compile(
    r"^(?:arxiv:\s*|https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/)", re.I
)
ARXIV_VERSION_RE = re.compile(r"v\d+$", re.I)


@dataclass(frozen=True, slots=True)
class LibraryRecord:
    record: CatalogRecord
    normalized_identifiers: tuple[tuple[str, tuple[str, ...]], ...]
    preferred_card: str | None


@dataclass(frozen=True, slots=True)
class SearchResult:
    entry: LibraryRecord
    score: int
    matched_fields: tuple[str, ...]


def normalize_text(value: str) -> str:
    return WHITESPACE_RE.sub(
        " ", unicodedata.normalize("NFKC", value).casefold()
    ).strip()


def normalize_doi(value: str) -> str:
    value = DOI_PREFIX_RE.sub("", unquote(value).strip())
    return "".join(value.split()).casefold().rstrip(".,;")


def normalize_arxiv(value: str) -> str:
    value = ARXIV_PREFIX_RE.sub("", unquote(value).strip())
    value = value.split("?", 1)[0].split("#", 1)[0]
    if value.casefold().endswith(".pdf"):
        value = value[:-4]
    return "".join(value.split()).casefold().rstrip(".,;")


def _identifier_index(
    bibliography: Bibliography,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    indexed: dict[str, set[str]] = {}

    def add(kind: str, value: str) -> None:
        kind = normalize_text(kind).replace(" ", "")
        normalized = (
            normalize_doi(value)
            if kind == "doi"
            else normalize_arxiv(value)
            if kind == "arxiv"
            else normalize_text(value)
        )
        if not normalized:
            return
        indexed.setdefault(kind, set()).add(normalized)
        if kind == "arxiv":
            indexed[kind].add(ARXIV_VERSION_RE.sub("", normalized))

    if bibliography.doi:
        add("doi", bibliography.doi)
    for identifier in bibliography.identifiers:
        for value in (identifier.raw, identifier.normalized, *identifier.aliases):
            if value:
                add(identifier.kind, value)
    return tuple(
        (kind, tuple(sorted(values))) for kind, values in sorted(indexed.items())
    )


def _preferred(cards: tuple[str, ...], slug: str, model: str | None) -> str | None:
    if not cards:
        return None
    if model:
        name = f"{slug}-card-{model.rsplit('/', 1)[-1].replace(':', '-')}.md"
        for card in cards:
            if PurePosixPath(card).name == name:
                return card
    return cards[0]


def _entry(record: CatalogRecord, preferred_model: str | None) -> LibraryRecord:
    return LibraryRecord(
        record,
        _identifier_index(record.bibliography),
        _preferred(record.cards, record.slug, preferred_model),
    )


def _relative(path: Path, workspace: Path) -> str:
    return Path(os.path.relpath(path.resolve(), workspace.resolve())).as_posix()


def _legacy(
    paper_dir: Path, workspace: Path, preferred_model: str | None
) -> LibraryRecord:
    relative = _relative(paper_dir, workspace)
    slug = paper_dir.name
    cards = tuple(
        _relative(path, workspace)
        for path in sorted(paper_dir.glob(f"{slug}-card-*.md"))
        if path.is_file()
    )
    results_dir = paper_dir / "results"
    results = (
        tuple(
            _relative(path, workspace)
            for path in sorted(results_dir.rglob("*"))
            if path.is_file()
        )
        if results_dir.is_dir()
        else ()
    )
    return _entry(
        CatalogRecord(
            schema_version=STATE_SCHEMA_VERSION,
            canonical_id=f"legacy:{relative}",
            source_kind="manual",
            slug=slug,
            bibliography=Bibliography(),
            artifact_directory=relative,
            markdown=_relative(paper_dir / f"{slug}.md", workspace),
            cards=cards,
            results=results,
            active=True,
            source_available=False,
            converted=True,
            stale=False,
            unresolved=False,
        ),
        preferred_model,
    )


def _manifest_entry(
    manifest: PaperManifest,
    paper_dir: Path,
    workspace: Path,
    preferred_model: str | None,
) -> LibraryRecord:
    valid = not verify_artifacts(paper_dir, manifest)
    publishable = manifest.status.converted and (
        manifest.source.kind == "manual" or manifest.status.complete
    )
    expose = valid and publishable
    relative = _relative(paper_dir, workspace)
    markdown = manifest.artifacts.markdown
    cards = tuple(
        _relative(paper_dir / card.artifact.path, workspace)
        for card in manifest.artifacts.cards
    )
    results = tuple(
        _relative(paper_dir / artifact.path, workspace)
        for artifact in manifest.artifacts.results
    )
    return _entry(
        CatalogRecord(
            schema_version=STATE_SCHEMA_VERSION,
            canonical_id=manifest.source.canonical_id,
            source_kind=manifest.source.kind,
            slug=manifest.slug,
            bibliography=manifest.bibliography,
            artifact_directory=relative if expose else None,
            markdown=(
                _relative(paper_dir / markdown.path, workspace)
                if expose and markdown
                else None
            ),
            cards=cards if expose else (),
            results=results if expose else (),
            active=manifest.status.active,
            source_available=manifest.status.source_available,
            converted=manifest.status.converted and valid,
            stale=manifest.status.stale,
            unresolved=manifest.status.unresolved or not valid or not publishable,
        ),
        preferred_model,
    )


def discover(
    workspace: Path, out_dir: Path, *, preferred_model: str | None = None
) -> tuple[LibraryRecord, ...]:
    """Reconcile portable manifests and recognizable legacy output."""
    if not out_dir.is_dir():
        return ()
    entries: list[LibraryRecord] = []
    identities: set[str] = set()
    slugs: set[str] = set()
    for paper_dir in sorted(
        path
        for path in out_dir.iterdir()
        if path.is_dir() and not path.name.startswith(".paper-extract-")
    ):
        manifests = tuple(sorted(paper_dir.glob("*_manifest.json")))
        if len(manifests) > 1:
            raise ValueError(f"multiple manifests in {paper_dir.name!r}")
        if manifests:
            manifest = load_manifest(manifests[0])
            if (
                manifest.slug != paper_dir.name
                or manifests[0].name != f"{manifest.slug}_manifest.json"
            ):
                raise ValueError(f"manifest slug does not match {paper_dir.name!r}")
            entry = _manifest_entry(manifest, paper_dir, workspace, preferred_model)
        elif (paper_dir / f"{paper_dir.name}.md").is_file():
            entry = _legacy(paper_dir, workspace, preferred_model)
        else:
            continue
        record = entry.record
        if record.canonical_id in identities:
            raise ValueError(f"duplicate catalog identity {record.canonical_id!r}")
        if record.slug in slugs:
            raise ValueError(f"duplicate catalog slug {record.slug!r}")
        identities.add(record.canonical_id)
        slugs.add(record.slug)
        entries.append(entry)
    return tuple(sorted(entries, key=lambda item: item.record.canonical_id))


def _payload(entry: LibraryRecord) -> dict[str, object]:
    record = entry.record
    return {
        "artifacts": {
            "cards": list(record.cards),
            "directory": record.artifact_directory,
            "markdown": record.markdown,
            "preferred_card": entry.preferred_card,
            "results": list(record.results),
        },
        "bibliography": asdict(record.bibliography),
        "canonical_id": record.canonical_id,
        "normalized_identifiers": dict(entry.normalized_identifiers),
        "schema_version": record.schema_version,
        "slug": record.slug,
        "source_kind": record.source_kind,
        "state": {
            "active": record.active,
            "converted": record.converted,
            "source_available": record.source_available,
            "stale": record.stale,
            "unresolved": record.unresolved,
        },
    }


def _validate_payload(payload: dict[str, object]) -> None:
    expected = {
        "artifacts",
        "bibliography",
        "canonical_id",
        "normalized_identifiers",
        "schema_version",
        "slug",
        "source_kind",
        "state",
    }
    if set(payload) != expected or payload["schema_version"] != STATE_SCHEMA_VERSION:
        raise ValueError("invalid catalog record schema")
    if not all(
        isinstance(payload[key], str) and payload[key]
        for key in ("canonical_id", "slug", "source_kind")
    ):
        raise ValueError("invalid catalog record identity")
    artifacts = payload["artifacts"]
    state = payload["state"]
    if not isinstance(artifacts, dict) or set(artifacts) != {
        "cards",
        "directory",
        "markdown",
        "preferred_card",
        "results",
    }:
        raise ValueError("invalid catalog artifacts")
    if (
        not isinstance(state, dict)
        or set(state)
        != {"active", "converted", "source_available", "stale", "unresolved"}
        or any(type(value) is not bool for value in state.values())
    ):
        raise ValueError("invalid catalog state")
    paths = [
        artifacts["directory"],
        artifacts["markdown"],
        artifacts["preferred_card"],
        *artifacts["cards"],
        *artifacts["results"],
    ]
    if any(
        value is not None
        and (
            not isinstance(value, str)
            or not value
            or PurePosixPath(value).is_absolute()
            or ".." in PurePosixPath(value).parts
        )
        for value in paths
    ):
        raise ValueError("catalog artifacts must be workspace-relative")
    if (
        artifacts["preferred_card"] is not None
        and artifacts["preferred_card"] not in artifacts["cards"]
    ):
        raise ValueError("preferred card is absent from catalog cards")


def catalog_bytes(entries: Sequence[LibraryRecord]) -> bytes:
    ordered = tuple(sorted(entries, key=lambda item: item.record.canonical_id))
    if len({item.record.canonical_id for item in ordered}) != len(ordered):
        raise ValueError("duplicate catalog identities")
    lines = []
    for entry in ordered:
        payload = _payload(entry)
        if _from_payload(payload) != entry:
            raise ValueError(f"invalid catalog record {entry.record.canonical_id!r}")
        lines.append(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        )
    return (("\n".join(lines) + "\n") if lines else "").encode()


def _from_payload(payload: dict[str, object]) -> LibraryRecord:
    _validate_payload(payload)
    bibliography = cast(dict[str, Any], payload["bibliography"])
    artifacts = cast(dict[str, Any], payload["artifacts"])
    state = cast(dict[str, Any], payload["state"])
    normalized = cast(dict[str, list[str]], payload["normalized_identifiers"])
    if not all(
        isinstance(value, dict)
        for value in (bibliography, artifacts, state, normalized)
    ):
        raise ValueError("invalid catalog object")
    creators = tuple(CreatorState(**creator) for creator in bibliography["creators"])
    tags = tuple(TagState(**tag) for tag in bibliography["tags"])
    identifiers = tuple(
        IdentifierState(
            kind=identifier["kind"],
            raw=identifier["raw"],
            normalized=identifier["normalized"],
            aliases=tuple(identifier["aliases"]),
            source=identifier["source"],
        )
        for identifier in bibliography["identifiers"]
    )
    parsed_bibliography = Bibliography(
        title=bibliography["title"],
        authors=tuple(bibliography["authors"]),
        creators=creators,
        publication_date=bibliography["publication_date"],
        year=bibliography["year"],
        venue_fields=tuple(tuple(field) for field in bibliography["venue_fields"]),
        venue=bibliography["venue"],
        url=bibliography["url"],
        doi=bibliography["doi"],
        citation_key=bibliography["citation_key"],
        zotero_key=bibliography["zotero_key"],
        zotero_uri=bibliography["zotero_uri"],
        tags=tags,
        collection_keys=tuple(bibliography["collection_keys"]),
        identifiers=identifiers,
    )
    record = CatalogRecord(
        schema_version=cast(int, payload["schema_version"]),
        canonical_id=cast(str, payload["canonical_id"]),
        source_kind=cast(str, payload["source_kind"]),
        slug=cast(str, payload["slug"]),
        bibliography=parsed_bibliography,
        artifact_directory=artifacts["directory"],
        markdown=artifacts["markdown"],
        cards=tuple(artifacts["cards"]),
        results=tuple(artifacts["results"]),
        active=state["active"],
        source_available=state["source_available"],
        converted=state["converted"],
        stale=state["stale"],
        unresolved=state["unresolved"],
    )
    entry = LibraryRecord(
        record,
        tuple(sorted((kind, tuple(values)) for kind, values in normalized.items())),
        cast(str | None, artifacts["preferred_card"]),
    )
    if entry.normalized_identifiers != _identifier_index(parsed_bibliography):
        raise ValueError("catalog normalized identifiers do not match bibliography")
    return entry


def load(path: Path) -> tuple[LibraryRecord, ...]:
    """Load a strict, sorted JSONL catalog."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot load catalog {path}: {exc}") from exc
    entries = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line:
            raise ValueError(f"catalog line {number} is empty")
        try:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("record is not an object")
            entries.append(_from_payload(value))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError(f"catalog line {number} is invalid: {exc}") from exc
    ordered = tuple(sorted(entries, key=lambda item: item.record.canonical_id))
    if tuple(entries) != ordered:
        raise ValueError("catalog records are not sorted")
    if len({item.record.canonical_id for item in entries}) != len(entries):
        raise ValueError("duplicate catalog identities")
    return tuple(entries)


def rebuild(
    workspace: Path,
    out_dir: Path,
    catalog_path: Path,
    *,
    preferred_model: str | None = None,
) -> tuple[LibraryRecord, ...]:
    entries = discover(workspace, out_dir, preferred_model=preferred_model)
    data = catalog_bytes(entries)
    if not catalog_path.is_file() or catalog_path.read_bytes() != data:
        atomic_write(catalog_path, data)
    return entries


def _values(entry: LibraryRecord, field: str) -> tuple[str, ...]:
    bibliography = entry.record.bibliography
    identifiers = dict(entry.normalized_identifiers)
    if field in {"doi", "arxiv"}:
        return identifiers.get(field, ())
    if field == "citation-key":
        return (
            (normalize_text(bibliography.citation_key),)
            if bibliography.citation_key
            else ()
        )
    if field == "zotero-key":
        return (
            (normalize_text(bibliography.zotero_key),)
            if bibliography.zotero_key
            else ()
        )
    if field == "title":
        return (normalize_text(bibliography.title or entry.record.slug),)
    if field == "author":
        authors = list(bibliography.authors)
        authors.extend(
            creator.name or f"{creator.first_name} {creator.last_name}"
            for creator in bibliography.creators
        )
        return tuple(
            dict.fromkeys(
                normalize_text(author) for author in authors if author.strip()
            )
        )
    if field == "venue":
        values = [bibliography.venue] if bibliography.venue else []
        values.extend(value for _, value in bibliography.venue_fields)
        return tuple(normalize_text(value) for value in values)
    if field == "tag":
        return tuple(normalize_text(tag.name) for tag in bibliography.tags)
    if field == "year":
        return (str(bibliography.year),) if bibliography.year is not None else ()
    raise ValueError(f"unsupported search field {field!r}")


def search(
    entries: Sequence[LibraryRecord], query: str, *, field: str | None = None
) -> tuple[SearchResult, ...]:
    if not query.strip():
        raise ValueError("search query must not be empty")
    if field is not None and field not in FIELDS:
        raise ValueError(f"unsupported search field {field!r}")
    fields = (field,) if field else FIELDS
    found = []
    for entry in entries:
        scores = []
        matched = []
        for candidate in fields:
            needle = (
                normalize_doi(query)
                if candidate == "doi"
                else ARXIV_VERSION_RE.sub("", normalize_arxiv(query))
                if candidate == "arxiv"
                else normalize_text(query)
            )
            values = _values(entry, candidate)
            rank = FIELDS.index(candidate)
            if needle in values:
                scores.append(rank)
            elif any(value.startswith(needle) for value in values):
                scores.append(100 + rank)
            elif any(needle in value for value in values):
                scores.append(200 + rank)
            else:
                continue
            matched.append(candidate)
        if scores:
            found.append(SearchResult(entry, min(scores), tuple(matched)))
    return tuple(
        sorted(
            found,
            key=lambda result: (
                result.score,
                normalize_text(
                    result.entry.record.bibliography.title or result.entry.record.slug
                ),
                result.entry.record.canonical_id,
            ),
        )
    )


def _resolved(entry: LibraryRecord, workspace: Path) -> dict[str, object]:
    payload = _payload(entry)
    artifacts = payload["artifacts"]
    assert isinstance(artifacts, dict)

    def resolve(value: str | None) -> str | None:
        return str((workspace / value).resolve()) if value else None

    for key in ("directory", "markdown", "preferred_card"):
        artifacts[key] = resolve(artifacts[key])
    for key in ("cards", "results"):
        artifacts[key] = [resolve(value) for value in artifacts[key]]
    return payload


def render_json(results: Sequence[SearchResult], workspace: Path) -> str:
    return (
        json.dumps(
            [
                {
                    "matched_fields": list(result.matched_fields),
                    "record": _resolved(result.entry, workspace),
                    "score": result.score,
                }
                for result in results
            ],
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def render_jsonl(entries: Sequence[LibraryRecord], workspace: Path) -> str:
    lines = [
        json.dumps(
            _resolved(entry, workspace),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        for entry in entries
    ]
    return ("\n".join(lines) + "\n") if lines else ""


def _escape(value: object) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _state(record: CatalogRecord) -> str:
    values = []
    if not record.active:
        values.append("inactive")
    if not record.source_available:
        values.append("source-unavailable")
    if record.stale:
        values.append("stale")
    if record.unresolved:
        values.append("unresolved")
    return ",".join(values) if values else "ready"


def render_tsv(entries: Sequence[LibraryRecord], workspace: Path) -> str:
    rows = []
    for entry in entries:
        record = entry.record
        artifacts = _resolved(entry, workspace)["artifacts"]
        assert isinstance(artifacts, dict)
        arxiv = dict(entry.normalized_identifiers).get("arxiv", ())
        rows.append(
            "\t".join(
                _escape(value)
                for value in (
                    artifacts["directory"] or "",
                    artifacts["preferred_card"] or artifacts["markdown"] or "",
                    record.bibliography.title or record.slug,
                    ", ".join(record.bibliography.authors),
                    record.bibliography.year or "",
                    record.bibliography.venue or "",
                    ", ".join(filter(None, (record.bibliography.doi, *arxiv))),
                    record.bibliography.citation_key or "",
                    _state(record),
                )
            )
        )
    return ("\n".join(rows) + "\n") if rows else ""


def render_human(results: Sequence[SearchResult], workspace: Path) -> str:
    lines = []
    for result in results:
        record = result.entry.record
        title = record.bibliography.title or record.slug
        year = f" ({record.bibliography.year})" if record.bibliography.year else ""
        lines.append(f"{title}{year} [{_state(record)}]")
        if record.bibliography.authors:
            lines.append(f"  {', '.join(record.bibliography.authors)}")
        preview = result.entry.preferred_card or record.markdown
        if preview:
            lines.append(f"  {(workspace / preview).resolve()}")
    return ("\n".join(lines) + "\n") if lines else ""


def render_list_human(entries: Sequence[LibraryRecord], workspace: Path) -> str:
    return render_human(
        tuple(
            SearchResult(entry=entry, score=0, matched_fields=()) for entry in entries
        ),
        workspace,
    )
