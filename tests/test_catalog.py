import json
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from paper_extract import library

from paper_extract.catalog import (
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
    catalog_record,
    load_state,
    mark_stale,
    prepend_frontmatter,
    render_frontmatter,
    state_path,
    write_frontmatter,
    write_state,
)
from paper_extract.manifest import (
    MANIFEST_SCHEMA_VERSION,
    ArtifactInventory,
    CardArtifact,
    ContentFingerprint,
    ConversionProvenance,
    DiscoveryProvenance,
    ManifestStatus,
    PaperManifest,
    SelectedDocument,
    SourceIdentity,
    artifact_file,
    manifest_path,
    write_manifest,
)


def make_state(tmp_path: Path) -> PaperState:
    fingerprint = FileFingerprint(
        sha256="a" * 64,
        size=3,
        mtime_ns=4,
        device=5,
        inode=6,
    )
    return PaperState(
        schema_version=STATE_SCHEMA_VERSION,
        source=SourceState(
            kind="zotero",
            identity="zotero:server:user:0:ABCD1234",
            path=str(tmp_path / "paper.pdf"),
            server_id="server",
            library_type="user",
            library_id=0,
            item_key="ABCD1234",
            item_version=42,
            item_type="journalArticle",
        ),
        slug="paper",
        bibliography=Bibliography(
            title="A: Paper",
            authors=("Ada Lovelace", "René Descartes"),
            creators=(CreatorState("author", "Ada", "Lovelace", ""),),
            publication_date="2026-04-03",
            year=2026,
            venue_fields=(("publicationTitle", "Example Conf"),),
            venue="Example Conf",
            url="https://example.invalid/paper",
            doi="10.1000/example",
            citation_key="lovelace2026paper",
            zotero_key="ABCD1234",
            zotero_uri="zotero://select/library/items/ABCD1234",
            tags=(TagState("paper-extract", 0),),
            collection_keys=("COLLECTION1",),
            identifiers=(
                IdentifierState("doi", "10.1000/example", "10.1000/example", (), "DOI"),
            ),
        ),
        attachments=(
            AttachmentState(
                key="WXYZ5678",
                filename="paper.pdf",
                content_type="application/pdf",
                link_mode="imported_file",
                availability="available",
                path=str(tmp_path / "paper.pdf"),
                diagnostics=(),
                fingerprint=fingerprint,
                local_version=41,
                parent_key="ABCD1234",
                title="PDF",
                enclosure_uri="file:///private/paper.pdf",
                zotero_md5="b" * 32,
                zotero_mtime=1234,
                local_size=3,
                local_mtime_ns=4,
                local_device=5,
                local_inode=6,
            ),
        ),
        primary_attachment_key="WXYZ5678",
        attachment_resolution=None,
        converted_fingerprint=fingerprint,
        current_fingerprint=fingerprint,
        artifacts=ArtifactState(
            markdown="paper.md",
            metadata="paper_meta.json",
            images=("image.png",),
            cards=("paper-card-model.md",),
            results=("results/INDEX.md",),
        ),
        status=PaperStatus(True, True, True, False, False, True, "converted"),
        provenance=Provenance(
            conversion=(("mode", "fast"), ("use_llm", False)),
            marker_version="2.0.0",
            paper_extract_version="0.1.0",
        ),
    )


def test_zotero_frontmatter_has_exact_bytes() -> None:
    bibliography = Bibliography(
        title="A: Paper",
        authors=("Ada Lovelace", "René Descartes"),
        year=2026,
        venue="Example Conf",
        doi="10.1000/example",
        citation_key="lovelace2026paper",
        zotero_key="ABCD1234",
        zotero_uri="zotero://select/library/items/ABCD1234",
    )

    assert render_frontmatter(bibliography, stale=False) == (
        b'---\ntitle: "A: Paper"\nauthors:\n'
        b'  - "Ada Lovelace"\n  - "Ren\xc3\xa9 Descartes"\n'
        b'year: 2026\nvenue: "Example Conf"\ndoi: "10.1000/example"\n'
        b'citation-key: "lovelace2026paper"\nzotero-key: "ABCD1234"\n'
        b'zotero-uri: "zotero://select/library/items/ABCD1234"\n'
        b"paper-extract-stale: false\n---\n\n"
    )


def test_frontmatter_omits_unknown_values_and_preserves_body(tmp_path: Path) -> None:
    markdown = tmp_path / "paper.md"
    body = b"# Body\n\nExact bytes: \xff\n"
    markdown.write_bytes(body)

    prepend_frontmatter(markdown, Bibliography(title="Paper"), stale=False)
    first = markdown.read_bytes()
    assert first == (b'---\ntitle: "Paper"\npaper-extract-stale: false\n---\n\n' + body)

    write_frontmatter(markdown, Bibliography(title="Paper"), stale=True)
    second = markdown.read_bytes()
    assert second.endswith(body)
    assert b"paper-extract-stale: true" in second
    assert second.count(b"---\n") == 2


def test_initial_frontmatter_preserves_marker_body_starting_with_rule(
    tmp_path: Path,
) -> None:
    markdown = tmp_path / "paper.md"
    body = b"---\n\n# Marker body\n"
    markdown.write_bytes(body)

    prepend_frontmatter(markdown, Bibliography(title="Paper"), stale=False)

    assert markdown.read_bytes().endswith(body)


def test_state_round_trip_is_deterministic(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    path = tmp_path / "paper_paper.json"

    write_state(path, state)
    first = path.read_bytes()
    loaded = load_state(path)
    write_state(path, loaded)

    assert loaded == state
    assert path.read_bytes() == first
    assert first.endswith(b"\n")


def test_state_rejects_unknown_schema(tmp_path: Path) -> None:
    path = tmp_path / "paper_paper.json"
    path.write_text('{"schema_version": 2}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported paper state schema 2"):
        load_state(path)


def test_state_rejects_boolean_schema_and_invalid_in_memory_values(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path)
    path = tmp_path / "paper_paper.json"

    with pytest.raises(ValueError, match="unsupported paper state schema"):
        write_state(path, replace(state, schema_version=True))
    with pytest.raises(ValueError, match="bibliography.title"):
        write_state(
            path,
            replace(state, bibliography=replace(state.bibliography, title="  ")),
        )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value["state"].update(stale="false"), "state.stale"),
        (
            lambda value: value["artifacts"].update(markdown="../private.md"),
            "artifacts.markdown",
        ),
    ],
)
def test_state_rejects_malformed_types_and_artifact_paths(
    tmp_path: Path, mutation: Callable[[dict], None], message: str
) -> None:
    path = tmp_path / "paper_paper.json"
    write_state(path, make_state(tmp_path))
    value = json.loads(path.read_text(encoding="utf-8"))
    mutation(value)
    path.write_text(json.dumps(value), encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_state(path)


def test_mark_stale_changes_only_frontmatter_and_state(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    markdown = paper_dir / "paper.md"
    body = b"# Marker body\n\nKeep this byte-for-byte.\n"
    markdown.write_bytes(body)
    prepend_frontmatter(markdown, state.bibliography, stale=False)
    write_state(state_path(paper_dir, state.slug), state)
    current = replace(state.current_fingerprint, sha256="b" * 64)

    updated = mark_stale(paper_dir, state, current)

    assert updated.status.stale is True
    assert markdown.read_bytes().endswith(body)
    assert b"paper-extract-stale: true" in markdown.read_bytes()
    assert load_state(state_path(paper_dir, state.slug)) == updated


def test_failed_stale_state_write_restores_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path)
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    markdown = paper_dir / "paper.md"
    markdown.write_text("body\n", encoding="utf-8")
    prepend_frontmatter(markdown, state.bibliography, stale=False)
    before = markdown.read_bytes()
    current = replace(state.current_fingerprint, sha256="b" * 64)
    monkeypatch.setattr(
        "paper_extract.catalog.write_state",
        lambda *_args: (_ for _ in ()).throw(OSError("write failed")),
    )

    with pytest.raises(OSError, match="write failed"):
        mark_stale(paper_dir, state, current)

    assert markdown.read_bytes() == before


def test_catalog_record_excludes_absolute_source_paths(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    paper_dir = tmp_path / "papers" / "md" / "paper"
    record = catalog_record(state, paper_dir=paper_dir, workspace=tmp_path)

    payload = json.dumps(asdict(record), ensure_ascii=False, sort_keys=True)

    assert str(tmp_path) not in payload
    assert record.artifact_directory == "papers/md/paper"
    assert record.markdown == "papers/md/paper/paper.md"


def _write_catalog_fixture(tmp_path: Path) -> tuple[Path, Path]:
    out_dir = tmp_path / "papers" / "md"
    paper_dir = out_dir / "paper"
    results = paper_dir / "results"
    results.mkdir(parents=True)
    (paper_dir / "paper.md").write_text("paper", encoding="utf-8")
    (paper_dir / "paper_meta.json").write_text("{}\n", encoding="utf-8")
    (paper_dir / "paper-card-model.md").write_text("card", encoding="utf-8")
    (paper_dir / "image.png").write_bytes(b"image")
    (paper_dir / "paper-card-other.md").write_text("card", encoding="utf-8")
    (results / "INDEX.md").write_text("index", encoding="utf-8")
    state = make_state(tmp_path)
    bibliography = replace(
        state.bibliography,
        identifiers=(
            *state.bibliography.identifiers,
            IdentifierState(
                "arxiv",
                "arXiv:2401.01234v2",
                "2401.01234v2",
                ("2401.01234",),
                "extra",
            ),
        ),
    )
    manifest = PaperManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        source=SourceIdentity(
            kind="zotero",
            canonical_id="zotero:user:0:ABCD1234",
            library_type="user",
            library_id=0,
            item_key="ABCD1234",
            item_type="journalArticle",
        ),
        discovery=DiscoveryProvenance(
            server_id="server", item_version=42, attachment_version=41
        ),
        slug="paper",
        bibliography=bibliography,
        document=SelectedDocument("WXYZ5678", ContentFingerprint("a" * 64, 3)),
        artifacts=ArtifactInventory(
            markdown=artifact_file(paper_dir / "paper.md", root=paper_dir),
            metadata=artifact_file(paper_dir / "paper_meta.json", root=paper_dir),
            images=(artifact_file(paper_dir / "image.png", root=paper_dir),),
            cards=(
                CardArtifact(
                    artifact_file(paper_dir / "paper-card-model.md", root=paper_dir),
                    model=None,
                    prompt_sha256=None,
                    input_sha256=None,
                    provenance="legacy-observed",
                ),
                CardArtifact(
                    artifact_file(paper_dir / "paper-card-other.md", root=paper_dir),
                    model=None,
                    prompt_sha256=None,
                    input_sha256=None,
                    provenance="legacy-observed",
                ),
            ),
            results=(artifact_file(results / "INDEX.md", root=paper_dir),),
        ),
        status=ManifestStatus(
            source_available=True,
            converted=True,
            complete=True,
            stale=False,
            unresolved=False,
            active=True,
            last_outcome="migrated",
        ),
        conversion=ConversionProvenance(
            settings=state.provenance.conversion,
            marker_version=state.provenance.marker_version,
            paper_extract_version=state.provenance.paper_extract_version,
            provenance="legacy-observed",
        ),
    )
    write_manifest(manifest_path(paper_dir, "paper"), manifest)
    return out_dir, paper_dir


def test_catalog_rebuild_is_deterministic_private_and_reconciles_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir, paper_dir = _write_catalog_fixture(tmp_path)
    catalog = tmp_path / "paper-library.jsonl"

    entries = library.rebuild(
        tmp_path, out_dir, catalog, preferred_model="provider/model"
    )
    first = catalog.read_bytes()

    assert library.load(catalog) == entries
    assert str(tmp_path).encode() not in first
    assert entries[0].preferred_card == "papers/md/paper/paper-card-model.md"
    monkeypatch.setattr(
        library,
        "atomic_write",
        lambda *_args: pytest.fail("unchanged catalog was replaced"),
    )
    library.rebuild(tmp_path, out_dir, catalog, preferred_model="provider/model")

    monkeypatch.undo()
    (paper_dir / "paper-card-model.md").unlink()
    (paper_dir / "paper-card-new.md").write_text("new", encoding="utf-8")
    (paper_dir / "results" / "INDEX.md").unlink()
    updated = library.rebuild(
        tmp_path, out_dir, catalog, preferred_model="provider/model"
    )

    assert updated[0].preferred_card is None
    assert updated[0].record.artifact_directory is None
    assert updated[0].record.unresolved is True
    assert updated[0].record.results == ()
    assert library.render_tsv(updated, tmp_path).split("\t")[:2] == ["", ""]
    assert catalog.read_bytes() != first


def test_catalog_search_normalizes_identifiers_and_resolves_output_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir, _ = _write_catalog_fixture(tmp_path)
    entries = library.rebuild(
        tmp_path,
        out_dir,
        tmp_path / "paper-library.jsonl",
        preferred_model="provider/model",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    doi = library.search(entries, "HTTPS://DOI.ORG/10.1000/EXAMPLE")
    base_arxiv = library.search(entries, "2401.01234", field="arxiv")
    versioned_arxiv = library.search(entries, "arXiv:2401.01234v2")
    other_version_arxiv = library.search(entries, "arXiv:2401.01234v9")

    assert doi[0].matched_fields == ("doi",)
    assert base_arxiv[0].entry.record.slug == "paper"
    assert versioned_arxiv[0].matched_fields == ("arxiv",)
    assert other_version_arxiv[0].matched_fields == ("arxiv",)
    output = json.loads(library.render_json(doi, tmp_path))
    assert output[0]["record"]["artifacts"]["directory"] == str(
        tmp_path / "papers" / "md" / "paper"
    )
    assert str(tmp_path / "papers" / "md" / "paper") in library.render_tsv(
        entries, tmp_path
    )


def test_catalog_keeps_legacy_and_marks_missing_managed_markdown_unresolved(
    tmp_path: Path,
) -> None:
    out_dir, paper_dir = _write_catalog_fixture(tmp_path)
    legacy = out_dir / "legacy"
    legacy.mkdir()
    (legacy / "legacy.md").write_text("legacy", encoding="utf-8")
    (paper_dir / "paper.md").unlink()

    entries = library.discover(tmp_path, out_dir)
    records = {entry.record.slug: entry.record for entry in entries}

    assert records["legacy"].canonical_id == "legacy:papers/md/legacy"
    assert records["paper"].converted is False
    assert records["paper"].unresolved is True
    assert records["paper"].markdown is None


def test_legacy_discovery_accepts_symlinked_workspace_spelling(
    tmp_path: Path,
) -> None:
    actual = tmp_path / "actual"
    workspace = tmp_path / "workspace"
    paper_dir = actual / "papers" / "md" / "legacy"
    paper_dir.mkdir(parents=True)
    workspace.symlink_to(actual, target_is_directory=True)
    (paper_dir / "legacy.md").write_text("legacy", encoding="utf-8")

    entries = library.discover(workspace, paper_dir.parent)

    assert entries[0].record.artifact_directory == "papers/md/legacy"
