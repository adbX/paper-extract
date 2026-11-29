import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from paper_extract import main, sync
from paper_extract.catalog import (
    ArtifactState,
    Bibliography,
    PaperState,
    PaperStatus,
    Provenance,
    SourceState,
    STATE_SCHEMA_VERSION,
    write_state,
)
from paper_extract.config import load_config
from paper_extract.jobs import (
    JOB_SCHEMA_VERSION,
    ApprovedJob,
    CardRecipe,
    ConversionRecipe,
    finalize_job,
    load_job,
    write_job,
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
    load_manifest,
    manifest_path,
    sha256_text,
    verify_artifacts,
    write_manifest,
)
from paper_extract.migration import adopt, assess_paper
from paper_extract.selections import load_selections, write_selections


def complete_manifest(paper_dir: Path) -> PaperManifest:
    results = paper_dir / "results"
    results.mkdir(parents=True)
    (paper_dir / "paper.md").write_text("paper\n", encoding="utf-8")
    (paper_dir / "paper_meta.json").write_text("{}\n", encoding="utf-8")
    (paper_dir / "paper-card-model.md").write_text("card\n", encoding="utf-8")
    (results / "INDEX.md").write_text("index\n", encoding="utf-8")
    return PaperManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        source=SourceIdentity(
            kind="zotero",
            canonical_id="zotero:user:0:ITEM1234",
            library_type="user",
            library_id=0,
            item_key="ITEM1234",
            item_type="journalArticle",
        ),
        discovery=DiscoveryProvenance(
            server_id="local-server", item_version=8, attachment_version=7
        ),
        slug="paper",
        bibliography=Bibliography(
            title="Paper", citation_key="paper2026", zotero_key="ITEM1234"
        ),
        document=SelectedDocument(
            "PDF12345", ContentFingerprint("a" * 64, 3, "b" * 32)
        ),
        artifacts=ArtifactInventory(
            markdown=artifact_file(paper_dir / "paper.md", root=paper_dir),
            metadata=artifact_file(paper_dir / "paper_meta.json", root=paper_dir),
            cards=(
                CardArtifact(
                    artifact=artifact_file(
                        paper_dir / "paper-card-model.md", root=paper_dir
                    ),
                    model="provider/model",
                    prompt_sha256=sha256_text("prompt"),
                    input_sha256=sha256_text("paper\n"),
                    request_settings=(("max_tokens", 8192),),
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
            last_outcome="complete",
        ),
        conversion=ConversionProvenance(
            settings=(("mode", "fast"), ("use_llm", False)),
            marker_version="2.0.0",
            paper_extract_version="0.1.0",
        ),
    )


def test_manifest_round_trip_is_portable_and_verifies_every_artifact(
    tmp_path: Path,
) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    manifest = complete_manifest(paper_dir)
    path = manifest_path(paper_dir, "paper")

    write_manifest(path, manifest)
    loaded = load_manifest(path)

    assert loaded == manifest
    assert verify_artifacts(paper_dir, loaded) == ()
    payload = path.read_text(encoding="utf-8")
    assert str(tmp_path) not in payload
    assert '"device"' not in payload
    assert '"inode"' not in payload
    assert '"path": "paper.md"' in payload


def test_approved_job_identifier_covers_every_approved_input(tmp_path: Path) -> None:
    manifest = complete_manifest(tmp_path)
    source = manifest.source
    job = finalize_job(
        ApprovedJob(
            schema_version=JOB_SCHEMA_VERSION,
            job_id="",
            source=source,
            slug="paper",
            bibliography=manifest.bibliography,
            attachment_key="PDF12345",
            document=manifest.document.fingerprint,  # type: ignore[union-attr]
            requested_stages=("conversion", "card", "results"),
            conversion=ConversionRecipe(
                settings=(("mode", "fast"),),
                marker_version="2.0.0",
                paper_extract_version="0.1.0",
            ),
            card=CardRecipe(
                model="provider/model",
                prompt_sha256=sha256_text("prompt"),
                request_settings=(("max_tokens", 8192),),
                max_retries=0,
            ),
        )
    )
    path = tmp_path / "job.json"

    write_job(path, job)
    assert load_job(path) == job

    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["card"]["model"] = "provider/other"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="identifier does not match"):
        load_job(path)


def pdf_attachment(tmp_path: Path, key: str, content: bytes) -> SimpleNamespace:
    path = tmp_path / f"{key}.pdf"
    path.write_bytes(content)
    return SimpleNamespace(
        key=key,
        version=2,
        parent_key="ITEM1234",
        title="PDF",
        filename=path.name,
        content_type="application/pdf",
        link_mode="imported_file",
        enclosure_uri=f"file://{path}",
        zotero_md5=None,
        zotero_mtime=None,
        path=path,
        local_size=len(content),
        local_mtime_ns=path.stat().st_mtime_ns,
        local_device=path.stat().st_dev,
        local_inode=path.stat().st_ino,
        availability="available",
        diagnostics=(),
        conversion_eligible=True,
        fingerprint=lambda: sync.fingerprint_file(path),
    )


def zotero_paper(tmp_path: Path) -> SimpleNamespace:
    attachments = (
        pdf_attachment(tmp_path, "PDFONE1", b"one"),
        pdf_attachment(tmp_path, "PDFTWO2", b"two"),
    )
    return SimpleNamespace(
        server_id="server",
        library_type="user",
        library_id=0,
        key="ITEM1234",
        version=3,
        item_type="journalArticle",
        citation_key="paper2026",
        title="Paper",
        creators=(),
        publication_date="2026",
        venues=(),
        venue=None,
        url=None,
        tags=(),
        collection_keys=(),
        identifiers=(),
        zotero_uri="zotero://select/library/items/ITEM1234",
        pdf_attachments=attachments,
        diagnostics=(SimpleNamespace(code="multiple-pdf-candidates", blocking=True),),
        primary_pdf=None,
    )


def test_multiple_pdf_requires_and_reuses_explicit_selection(tmp_path: Path) -> None:
    paper = zotero_paper(tmp_path)

    unresolved = sync.zotero_source(paper)
    selected = sync.zotero_source(paper, {"zotero:user:0:ITEM1234": "PDFTWO2"})

    assert unresolved.path is None
    assert unresolved.attachment_resolution == "multiple-pdf-candidates"
    assert selected.path == paper.pdf_attachments[1].path
    assert selected.primary_attachment_key == "PDFTWO2"
    assert selected.identity == "zotero:user:0:ITEM1234"


def test_select_attachment_validates_and_atomically_persists_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text("[zotero]\n", encoding="utf-8")
    config = load_config(str(config_path))
    paper = zotero_paper(tmp_path)
    monkeypatch.setattr(sync, "_zotero_papers", lambda: (paper,))

    sync.select_attachment(config, "ITEM1234", "PDFTWO2")

    assert config.zotero is not None
    selections = load_selections(Path(config.zotero.attachment_selections))
    assert selections == {"zotero:user:0:ITEM1234": "PDFTWO2"}


@pytest.mark.parametrize("mode", ["local", "remote"])
def test_scoped_zotero_dry_run_discloses_paid_work_without_executing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    profile = tmp_path / "coordinator.toml"
    profile.write_text(
        f"[execution]\nmode = '{mode}'\n"
        "[execution.remote]\nssh_host = 'paper-worker'\nworkspace = '/srv/worker'\n"
        "[zotero]\nattachment_selections = 'choices.toml'\n"
        "[convert]\nuse_llm = true\nmodel = 'provider/cleanup'\n"
        "[card]\nmodel = 'provider/card'\nprompt = 'prompt.md'\n",
        encoding="utf-8",
    )
    (tmp_path / "prompt.md").write_text("Summarize the paper.", encoding="utf-8")
    source_id = "zotero:user:0:ITEM1234"
    write_selections(tmp_path / "choices.toml", {source_id: "PDFTWO2"})
    paper = zotero_paper(tmp_path)
    monkeypatch.setattr(sync, "_zotero_papers", lambda: (paper,))
    monkeypatch.setenv("OPENROUTER_API_KEY", "example-test-key")

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("dry run attempted processing or transfer")

    monkeypatch.setattr("paper_extract.convert.create_converter", forbidden)
    monkeypatch.setattr("paper_extract.card.create_client", forbidden)
    monkeypatch.setattr("paper_extract.coordinator.SSHRemote.submit", forbidden)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}

    main(["--config", str(profile), "sync", "--dry-run", "--source-id", source_id])

    output = capsys.readouterr().out
    assert "paid-cards=1" in output
    assert "card=provider/card" in output
    assert "cleanup=provider/cleanup" in output
    assert set(tmp_path.iterdir()) == set(before)
    assert all(p.read_bytes() == content for p, content in before.items())


def test_migration_check_preserves_unavailable_request_provenance(
    tmp_path: Path,
) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    complete_manifest(paper_dir)
    source_pdf = tmp_path / "paper.pdf"
    source_pdf.write_bytes(b"pdf")
    fingerprint = sync.fingerprint_file(source_pdf)
    legacy = PaperState(
        schema_version=STATE_SCHEMA_VERSION,
        source=SourceState(
            kind="manual",
            identity="manual:paper.pdf",
            path=str(source_pdf),
        ),
        slug="paper",
        bibliography=Bibliography(title="Paper"),
        attachments=(),
        primary_attachment_key=None,
        attachment_resolution=None,
        converted_fingerprint=fingerprint,
        current_fingerprint=fingerprint,
        artifacts=ArtifactState(
            markdown="paper.md",
            metadata="paper_meta.json",
            cards=("paper-card-model.md",),
            results=("results/INDEX.md",),
        ),
        status=PaperStatus(True, True, True, False, False, True, "converted"),
        provenance=Provenance(conversion=(("mode", "fast"),), marker_version="2.0.0"),
    )
    write_state(paper_dir / "paper_paper.json", legacy)
    source = SimpleNamespace(
        kind="manual",
        identity="manual:paper.pdf",
        path=source_pdf,
        bibliography=legacy.bibliography,
        current_fingerprint=fingerprint,
        attachments=(),
        primary_attachment_key=None,
        attachment_resolution=None,
        server_id=None,
        library_type=None,
        library_id=None,
        item_key=None,
        item_version=None,
        item_type=None,
    )

    assessment = assess_paper(paper_dir, (source,))

    assert assessment.ready is True
    assert assessment.manifest is not None
    assert assessment.manifest.conversion.provenance == "legacy-observed"
    assert assessment.manifest.artifacts.cards[0].provenance == "legacy-observed"
    assert assessment.manifest.artifacts.cards[0].model is None


def test_migration_adopt_reassesses_and_writes_only_manifest(tmp_path: Path) -> None:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text(
        "[paths]\npdfs = 'papers/pdfs'\nout = 'papers/md'\n",
        encoding="utf-8",
    )
    config = load_config(str(config_path))
    source_pdf = tmp_path / "papers" / "pdfs" / "paper.pdf"
    source_pdf.parent.mkdir(parents=True)
    source_pdf.write_bytes(b"pdf")
    source = sync.manual_source(source_pdf, workspace=tmp_path)
    assert source.current_fingerprint is not None

    paper_dir = tmp_path / "papers" / "md" / "paper"
    paper_dir.mkdir(parents=True)
    complete_manifest(paper_dir)
    legacy = PaperState(
        schema_version=STATE_SCHEMA_VERSION,
        source=SourceState(
            kind="manual",
            identity=source.identity,
            path=str(source_pdf),
        ),
        slug="paper",
        bibliography=source.bibliography,
        attachments=(),
        primary_attachment_key=None,
        attachment_resolution=None,
        converted_fingerprint=source.current_fingerprint,
        current_fingerprint=source.current_fingerprint,
        artifacts=ArtifactState(
            markdown="paper.md",
            metadata="paper_meta.json",
            cards=("paper-card-model.md",),
            results=("results/INDEX.md",),
        ),
        status=PaperStatus(True, True, True, False, False, True, "converted"),
        provenance=Provenance(conversion=(("mode", "fast"),), marker_version="2.0.0"),
    )
    legacy_path = paper_dir / "paper_paper.json"
    write_state(legacy_path, legacy)
    legacy_bytes = legacy_path.read_bytes()

    destination = adopt(config, slug="paper")

    assert destination == manifest_path(paper_dir, "paper")
    adopted = load_manifest(destination)
    assert adopted.source.canonical_id == "manual:papers/pdfs/paper.pdf"
    assert adopted.document is not None
    assert adopted.document.fingerprint.sha256 == source.current_fingerprint.sha256
    assert adopted.status.complete is True
    assert adopted.conversion.provenance == "legacy-observed"
    assert legacy_path.read_bytes() == legacy_bytes
