import io
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from paper_extract import sync
from paper_extract.catalog import AttachmentState, Bibliography, load_state, state_path
from paper_extract.config import load_config
from paper_extract.convert import ConversionArtifacts, ConversionOptions

VALID_CARD = """---
title: "Example Paper"
authors:
  - "Example Author"
year: 2026
venue: "Example Venue"
paper: "./example-paper.md"
code: "none"
tags:
  - "agents"
  - "evaluation"
  - "reproducibility"
---

# Example Paper

## TL;DR
Summary.

## Key Ideas
Idea.
Source: "Introduction" (p. 1)

## Method
Method.
Source: "Method" (p. 2)

## Prompting Methods
Not applicable.
Source: "Method" (p. 2)

## Agentic Architecture
Not applicable.
Source: "Method" (p. 2)

## Experiment Design
Design.
Source: "Experiments" (p. 3)

## Key Numbers
One result.
Source: "Results" (p. 4)

## Limitations & Failure Modes
One limitation.
Source: "Limitations" (p. 5)

## Reusable for My Research
Reusable.

## Terminology
Term.
"""


OPTIONS = ConversionOptions(
    mode="fast",
    force_ocr=False,
    ocr_inline_math=None,
    highres_dpi=None,
    use_llm=False,
    redo_inline_math=False,
    model="unused/model",
)


def fake_conversion(
    _converter: object, _source: Path, destination: Path, slug: str
) -> ConversionArtifacts:
    markdown = destination / f"{slug}.md"
    metadata = destination / f"{slug}_meta.json"
    image = destination / "figure.png"
    markdown.write_text(
        "Table 1: Values\n\n| Name | Value |\n|---|---|\n| A | 1 |\n",
        encoding="utf-8",
    )
    metadata.write_text('{"page_stats": []}\n', encoding="utf-8")
    image.write_bytes(b"image")
    return ConversionArtifacts(markdown, metadata, (image,), 1, 1)


def planned_manual(tmp_path: Path) -> sync.PlannedPaper:
    pdfs = tmp_path / "papers" / "pdfs"
    pdfs.mkdir(parents=True)
    source_path = pdfs / "Example Paper.pdf"
    source_path.write_bytes(b"pdf")
    source = sync.manual_source(source_path, workspace=tmp_path)
    return sync.PlannedPaper(
        source=source,
        slug="example-paper",
        destination=tmp_path / "papers" / "md" / "example-paper",
        existing=None,
    )


def snapshot(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def test_new_paper_is_published_with_frontmatter_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)

    published = sync.publish_new_paper(planned, converter=object(), options=OPTIONS)

    destination = planned.destination
    markdown = destination / "example-paper.md"
    assert destination.is_dir()
    assert markdown.read_bytes().startswith(
        b'---\ntitle: "Example Paper"\npaper-extract-stale: false\n---\n\n'
    )
    state = load_state(state_path(destination, "example-paper"))
    assert state == published.state
    assert state.artifacts.images == ("figure.png",)
    assert state.source.path == str(planned.source.path)
    assert published.conversion.markdown.is_file()
    assert published.conversion.metadata.is_file()
    assert all(image.is_file() for image in published.conversion.images)
    assert not list(destination.parent.glob(".paper-extract-*"))


def test_failed_initial_conversion_leaves_no_visible_or_staged_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = planned_manual(tmp_path)

    def fail(
        _converter: object, _source: Path, destination: Path, _slug: str
    ) -> ConversionArtifacts:
        (destination / "partial.md").write_text("partial", encoding="utf-8")
        raise RuntimeError("conversion failed")

    monkeypatch.setattr(sync, "convert_one", fail)

    with pytest.raises(RuntimeError, match="conversion failed"):
        sync.publish_new_paper(planned, converter=object(), options=OPTIONS)

    assert not planned.destination.exists()
    assert not list(planned.destination.parent.glob(".paper-extract-*"))


def test_manual_slug_collision_is_rejected(tmp_path: Path) -> None:
    first = tmp_path / "A Paper.pdf"
    second = tmp_path / "A--Paper.pdf"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    sources = (
        sync.manual_source(first, workspace=tmp_path),
        sync.manual_source(second, workspace=tmp_path),
    )

    with pytest.raises(ValueError, match="source slug 'a-paper' collides"):
        sync.plan_sources(sources, tmp_path / "out")


def test_pending_zotero_source_needs_no_dummy_path_or_fingerprint(
    tmp_path: Path,
) -> None:
    source = sync.PaperSource(
        kind="zotero",
        identity="zotero:server:user:0:ABCD1234",
        path=None,
        slug_hint="paper2026",
        bibliography=Bibliography(
            title="Paper",
            citation_key="paper2026",
            zotero_key="ABCD1234",
        ),
        current_fingerprint=None,
        attachments=(
            AttachmentState(
                key="WXYZ5678",
                filename="paper.pdf",
                content_type="application/pdf",
                link_mode="imported_file",
                availability="unavailable",
                path=None,
                diagnostics=("local-file-unavailable",),
            ),
        ),
        primary_attachment_key=None,
        attachment_resolution="local-file-unavailable",
    )
    planned = sync.PlannedPaper(
        source=source,
        slug="paper2026",
        destination=tmp_path / "out" / "paper2026",
        existing=None,
    )

    pending = sync.publish_pending_paper(planned, reason="local file unavailable")

    loaded = load_state(state_path(planned.destination, planned.slug))
    assert loaded == pending
    assert loaded.converted_fingerprint is None
    assert loaded.current_fingerprint is None
    assert loaded.artifacts.markdown is None
    assert loaded.status.unresolved is True


def test_conversion_error_redacts_source_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = planned_manual(tmp_path)

    def fail(*_args: object) -> ConversionArtifacts:
        raise RuntimeError(f"Marker failed on {planned.source.path}")

    monkeypatch.setattr(sync, "convert_one", fail)

    with pytest.raises(RuntimeError) as error:
        sync.publish_new_paper(planned, converter=object(), options=OPTIONS)

    assert str(planned.source.path) not in str(error.value)
    assert "<source>" in str(error.value)
    rendered = "".join(
        traceback.format_exception(
            type(error.value), error.value, error.value.__traceback__
        )
    )
    assert str(planned.source.path) not in rendered


def test_standalone_card_and_results_refresh_artifact_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from paper_extract import card, results

    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    sync.publish_new_paper(planned, converter=object(), options=OPTIONS)
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kwargs: SimpleNamespace(
                    choices=[
                        SimpleNamespace(message=SimpleNamespace(content=VALID_CARD))
                    ]
                )
            )
        )
    )

    card.generate_one(
        client,
        paper_dir=planned.destination,
        slug=planned.slug,
        model="provider/model",
        prompt="prompt",
    )
    results.harvest_one(planned.destination, planned.slug, force=True)

    state = load_state(state_path(planned.destination, planned.slug))
    assert state.artifacts.cards == ("example-paper-card-model.md",)
    assert "results/INDEX.md" in state.artifacts.results


@pytest.mark.parametrize("failure", ["conversion", "card", "results"])
def test_failed_refresh_preserves_old_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    published = sync.publish_new_paper(planned, converter=object(), options=OPTIONS)
    curated = planned.destination / "results" / "curated.md"
    curated.parent.mkdir()
    curated.write_text("keep", encoding="utf-8")
    before = snapshot(planned.destination)
    refresh = sync.PlannedPaper(
        source=planned.source,
        slug=planned.slug,
        destination=planned.destination,
        existing=published.state,
    )

    if failure == "conversion":
        monkeypatch.setattr(
            sync,
            "convert_one",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("failed")),
        )
        card_operation = None
    elif failure == "card":

        def fail_card(*_args: object) -> Path:
            raise RuntimeError("failed")

        card_operation = fail_card
    else:
        from paper_extract import results

        monkeypatch.setattr(
            results,
            "harvest_one",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("failed")),
        )
        card_operation = None

    with pytest.raises(RuntimeError, match="failed"):
        sync.refresh_paper(
            refresh,
            converter=object(),
            options=OPTIONS,
            card_operation=card_operation,
            harvest_results=failure != "card",
            console=Console(file=io.StringIO()),
        )

    assert snapshot(planned.destination) == before
    assert not list(planned.destination.parent.glob(".paper-extract-*"))


def test_successful_refresh_builds_every_requested_phase_before_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    published = sync.publish_new_paper(planned, converter=object(), options=OPTIONS)
    old = planned.destination / "old-curation.txt"
    old.write_text("old", encoding="utf-8")
    refresh = sync.PlannedPaper(
        source=planned.source,
        slug=planned.slug,
        destination=planned.destination,
        existing=published.state,
    )
    output = io.StringIO()

    def card_operation(stage: Path, slug: str) -> Path:
        assert stage.name.startswith(".paper-extract-example-paper-")
        card = stage / f"{slug}-card-model.md"
        card.write_text("card", encoding="utf-8")
        return card

    refreshed = sync.refresh_paper(
        refresh,
        converter=object(),
        options=OPTIONS,
        card_operation=card_operation,
        harvest_results=True,
        console=Console(file=output),
    )

    assert not old.exists()
    assert (planned.destination / "example-paper-card-model.md").is_file()
    assert (planned.destination / "results" / "table-01.md").is_file()
    assert refreshed.state.artifacts.cards == ("example-paper-card-model.md",)
    assert "results/INDEX.md" in refreshed.state.artifacts.results
    assert refreshed.state.status.stale is False
    assert "rebuilds conversion, card, curated results" in output.getvalue()


def test_refresh_omits_skipped_artifact_phases_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    published = sync.publish_new_paper(planned, converter=object(), options=OPTIONS)
    (planned.destination / "example-paper-card-old.md").write_text(
        "old card", encoding="utf-8"
    )
    old_results = planned.destination / "results"
    old_results.mkdir()
    (old_results / "curated.md").write_text("old results", encoding="utf-8")
    refresh = sync.PlannedPaper(
        source=planned.source,
        slug=planned.slug,
        destination=planned.destination,
        existing=published.state,
    )
    output = io.StringIO()

    sync.refresh_paper(
        refresh,
        converter=object(),
        options=OPTIONS,
        card_operation=None,
        harvest_results=False,
        console=Console(file=output),
    )

    assert not list(planned.destination.glob("*-card-*.md"))
    assert not (planned.destination / "results").exists()
    assert "Existing cards and results are not retained" in " ".join(
        output.getvalue().split()
    )


def test_refresh_restores_an_interrupted_backup_before_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    published = sync.publish_new_paper(planned, converter=object(), options=OPTIONS)
    before = snapshot(planned.destination)
    backup = planned.destination.parent / ".paper-extract-example-paper-backup"
    planned.destination.replace(backup)
    refresh = sync.PlannedPaper(
        source=planned.source,
        slug=planned.slug,
        destination=planned.destination,
        existing=published.state,
    )

    with pytest.raises(RuntimeError, match="restored an interrupted refresh"):
        sync.refresh_paper(
            refresh,
            converter=object(),
            options=OPTIONS,
            console=Console(file=io.StringIO()),
        )

    assert snapshot(planned.destination) == before
    assert not backup.exists()


def test_skipped_batch_card_reconciles_persisted_artifact_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from paper_extract import card

    planned = planned_manual(tmp_path)
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    sync.publish_new_paper(planned, converter=object(), options=OPTIONS)
    card_path = planned.destination / "example-paper-card-model.md"
    card_path.write_text("completed before interruption", encoding="utf-8")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("prompt", encoding="utf-8")
    monkeypatch.setattr(
        card,
        "create_client",
        lambda *_args: pytest.fail("client should not be created"),
    )

    card.run(
        out_dir=str(planned.destination.parent),
        model="provider/model",
        base_url="https://example.invalid",
        api_key="test-key",
        force=False,
        prompt_path=prompt,
    )

    state = load_state(state_path(planned.destination, planned.slug))
    assert state.artifacts.cards == ("example-paper-card-model.md",)


def configured_workspace(tmp_path: Path, *, zotero: bool = False):
    pdfs = tmp_path / "papers" / "pdfs"
    pdfs.mkdir(parents=True)
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text(
        "[convert]\nuse_llm = false\n"
        + ('\n[zotero]\ntag = "paper-extract"\n' if zotero else ""),
        encoding="utf-8",
    )
    return load_config(str(config_path)), pdfs


def test_sync_dry_run_reports_paid_work_without_writing_or_loading_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(
        "paper_extract.convert.create_converter",
        lambda *_args: pytest.fail("dry run loaded Marker"),
    )
    monkeypatch.setattr(
        "paper_extract.card.create_client",
        lambda *_args: pytest.fail("dry run created a paid client"),
    )

    sync.run(
        config,
        dry_run=True,
        refresh_changed=False,
        generate_cards=True,
        harvest_results=True,
        api_key=None,
        card_base_url="https://example.invalid",
    )

    output = capsys.readouterr().out
    assert "convert=1" in output
    assert "paid-cards=1" in output
    assert "results=1" in output
    assert not (tmp_path / "papers" / "md").exists()
    assert not (tmp_path / "paper-library.jsonl").exists()


def test_sync_missing_card_credentials_fail_before_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(
        "paper_extract.convert.create_converter",
        lambda *_args: pytest.fail("conversion started before credential validation"),
    )

    with pytest.raises(SystemExit, match="use --no-card"):
        sync.run(
            config,
            dry_run=False,
            refresh_changed=False,
            generate_cards=True,
            harvest_results=False,
            api_key=None,
            card_base_url="https://example.invalid",
        )

    assert not (tmp_path / "papers" / "md").exists()


def test_sync_runs_local_pipeline_and_reuses_complete_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )

    sync.run(
        config,
        dry_run=False,
        refresh_changed=False,
        generate_cards=False,
        harvest_results=True,
        api_key=None,
        card_base_url="https://example.invalid",
    )

    paper_dir = tmp_path / "papers" / "md" / "paper"
    assert (paper_dir / "paper.md").is_file()
    assert (paper_dir / "results" / "INDEX.md").is_file()
    assert (tmp_path / "paper-library.jsonl").is_file()

    monkeypatch.setattr(
        "paper_extract.convert.create_converter",
        lambda *_args: pytest.fail("complete output loaded Marker again"),
    )
    sync.run(
        config,
        dry_run=False,
        refresh_changed=False,
        generate_cards=False,
        harvest_results=True,
        api_key=None,
        card_base_url="https://example.invalid",
    )


def test_sync_converges_when_paper_has_no_harvestable_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")

    def convert_without_results(
        _converter: object, _source: Path, destination: Path, slug: str
    ) -> ConversionArtifacts:
        markdown = destination / f"{slug}.md"
        metadata = destination / f"{slug}_meta.json"
        markdown.write_text("No figures or tables.\n", encoding="utf-8")
        metadata.write_text('{"page_stats": []}\n', encoding="utf-8")
        return ConversionArtifacts(markdown, metadata, (), 1, 0)

    monkeypatch.setattr(sync, "convert_one", convert_without_results)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
    options = {
        "refresh_changed": False,
        "generate_cards": False,
        "harvest_results": True,
        "api_key": None,
        "card_base_url": "https://example.invalid",
    }

    sync.run(config, dry_run=False, **options)
    capsys.readouterr()
    index = tmp_path / "papers" / "md" / "paper" / "results" / "INDEX.md"
    assert "0 items harvested" in index.read_text(encoding="utf-8")

    sync.run(config, dry_run=True, **options)

    assert "results=0" in capsys.readouterr().out


def test_sync_marks_changed_and_removed_sources_without_deleting_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    pdf = pdfs / "Paper.pdf"
    pdf.write_bytes(b"first")
    monkeypatch.setattr(sync, "convert_one", fake_conversion)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
    options = {
        "dry_run": False,
        "refresh_changed": False,
        "generate_cards": False,
        "harvest_results": False,
        "api_key": None,
        "card_base_url": "https://example.invalid",
    }
    sync.run(config, **options)
    capsys.readouterr()
    paper_dir = tmp_path / "papers" / "md" / "paper"

    pdf.write_bytes(b"revised")
    sync.run(config, **options)
    changed_output = capsys.readouterr().out
    changed = load_state(state_path(paper_dir, "paper"))
    assert "stale=1" in changed_output
    assert changed.status.stale is True
    assert paper_dir.is_dir()

    pdf.unlink()
    sync.run(config, **options)
    removed_output = capsys.readouterr().out
    removed = load_state(state_path(paper_dir, "paper"))
    assert "inactive=1" in removed_output
    assert removed.status.active is False
    assert paper_dir.is_dir()


def test_sync_prefers_zotero_identity_for_duplicate_manual_pdf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path, zotero=True)
    pdf = pdfs / "Paper.pdf"
    pdf.write_bytes(b"same")
    manual = sync.manual_source(pdf, workspace=tmp_path)
    zotero = sync.PaperSource(
        kind="zotero",
        identity="zotero:server:user:0:ABCD1234",
        path=manual.path,
        slug_hint="paper2026",
        bibliography=Bibliography(
            title="Paper",
            citation_key="paper2026",
            zotero_key="ABCD1234",
        ),
        current_fingerprint=manual.current_fingerprint,
        attachments=manual.attachments,
        primary_attachment_key="WXYZ5678",
        attachment_resolution=None,
    )
    monkeypatch.setattr(sync, "scan_zotero_sources", lambda _tag: (zotero,))

    sync.run(
        config,
        dry_run=True,
        refresh_changed=False,
        generate_cards=False,
        harvest_results=False,
        api_key=None,
        card_base_url="https://example.invalid",
    )

    output = capsys.readouterr().out
    assert "convert=1" in output
    assert "duplicates=1" in output


def test_sync_reports_slug_collisions_without_writing(
    tmp_path: Path,
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "A Paper.pdf").write_bytes(b"one")
    (pdfs / "A--Paper.pdf").write_bytes(b"two")

    with pytest.raises(SystemExit, match="source slug 'a-paper' collides"):
        sync.run(
            config,
            dry_run=True,
            refresh_changed=False,
            generate_cards=False,
            harvest_results=False,
            api_key=None,
            card_base_url="https://example.invalid",
        )

    assert not (tmp_path / "papers" / "md").exists()
