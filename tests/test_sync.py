import io
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from paper_extract import card, sync
from paper_extract.catalog import AttachmentState, Bibliography
from paper_extract.manifest import load_manifest, manifest_path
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
    state = load_manifest(manifest_path(destination, "example-paper"))
    assert state == published.state
    assert tuple(item.path for item in state.artifacts.images) == ("figure.png",)
    assert str(planned.source.path) not in manifest_path(
        destination, "example-paper"
    ).read_text(encoding="utf-8")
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
        identity="zotero:user:0:ABCD1234",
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
        server_id="server",
        library_type="user",
        library_id=0,
        item_key="ABCD1234",
        item_version=7,
        item_type="journalArticle",
    )
    planned = sync.PlannedPaper(
        source=source,
        slug="paper2026",
        destination=tmp_path / "out" / "paper2026",
        existing=None,
    )

    pending = sync.publish_pending_paper(planned, reason="local file unavailable")

    loaded = load_manifest(manifest_path(planned.destination, planned.slug))
    assert loaded == pending
    assert loaded.document is None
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

    state = load_manifest(manifest_path(planned.destination, planned.slug))
    assert tuple(card.artifact.path for card in state.artifacts.cards) == (
        "example-paper-card-model.md",
    )
    assert "results/INDEX.md" in tuple(item.path for item in state.artifacts.results)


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
    assert tuple(card.artifact.path for card in refreshed.state.artifacts.cards) == (
        "example-paper-card-model.md",
    )
    assert "results/INDEX.md" in tuple(
        item.path for item in refreshed.state.artifacts.results
    )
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


def test_skipped_unrecorded_card_does_not_change_manifest_authority(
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

    state = load_manifest(manifest_path(planned.destination, planned.slug))
    assert state.artifacts.cards == ()


def configured_workspace(tmp_path: Path, *, zotero: bool = False):
    pdfs = tmp_path / "papers" / "pdfs"
    pdfs.mkdir(parents=True)
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text(
        "[convert]\nuse_llm = false\n" + ("\n[zotero]\n" if zotero else ""),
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
    assert "Loading Marker" not in output and "[1/1]" not in output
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
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    monkeypatch.setattr("paper_extract.worker.convert_one", fake_conversion)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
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
    monkeypatch.setattr("paper_extract.card.create_client", lambda *_args: client)

    sync.run(
        config,
        dry_run=False,
        refresh_changed=False,
        generate_cards=True,
        harvest_results=True,
        api_key="key",
        card_base_url="https://example.invalid",
        yes=True,
    )

    paper_dir = tmp_path / "papers" / "md" / "paper"
    assert (paper_dir / "paper.md").is_file()
    assert (paper_dir / "results" / "INDEX.md").is_file()
    assert (tmp_path / "paper-library.jsonl").is_file()
    output = capsys.readouterr().out
    assert output.count("Loading Marker…") == 1
    assert output.index("Loading Marker…") < output.index("[1/1] paper")
    stages = [line for line in output.splitlines() if line.startswith("[1/1]")]
    assert stages[:-1] == [
        "[1/1] paper  Converting PDF…",
        "[1/1] paper  Generating card…",
        "[1/1] paper  Extracting tables and figures…",
    ]
    assert stages[-1].startswith("[1/1] paper  Published in ")

    monkeypatch.setattr(
        "paper_extract.convert.create_converter",
        lambda *_args: pytest.fail("complete output loaded Marker again"),
    )
    sync.run(
        config,
        dry_run=False,
        refresh_changed=False,
        generate_cards=True,
        harvest_results=True,
        api_key="key",
        card_base_url="https://example.invalid",
        yes=True,
    )
    output = capsys.readouterr().out
    assert "Loading Marker" not in output and "[1/" not in output
    assert config.source is not None
    config.source.write_text(
        '[convert]\nuse_llm = false\n\n[card]\nmodel = "provider/new"\n',
        encoding="utf-8",
    )
    sync.run(
        load_config(str(config.source)),
        dry_run=True,
        refresh_changed=False,
        generate_cards=True,
        harvest_results=True,
        api_key=None,
        card_base_url="https://example.invalid",
    )
    assert "paid-cards=0" in capsys.readouterr().out


def test_source_id_scope_preserves_unselected_complete_paper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    first = pdfs / "First.pdf"
    second = pdfs / "Second.pdf"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    monkeypatch.setattr("paper_extract.worker.convert_one", fake_conversion)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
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
    monkeypatch.setattr("paper_extract.card.create_client", lambda *_args: client)
    options = {
        "dry_run": False,
        "refresh_changed": False,
        "generate_cards": True,
        "harvest_results": True,
        "api_key": "key",
        "card_base_url": "https://example.invalid",
        "yes": True,
    }
    sync.run(config, **options)
    capsys.readouterr()

    source_id = sync.manual_identity(first, workspace=tmp_path)
    sync.run(config, source_ids=(source_id,), **options)

    output = capsys.readouterr().out
    unselected = load_manifest(
        manifest_path(tmp_path / "papers" / "md" / "second", "second")
    )
    assert f"Scope: source-id={source_id}" in output
    assert unselected.status.active is True
    assert unselected.status.source_available is True


def test_source_id_scope_rejects_an_unknown_identity_before_writing(
    tmp_path: Path,
) -> None:
    config, _pdfs = configured_workspace(tmp_path)

    with pytest.raises(
        SystemExit, match="requested source identity was not discovered"
    ):
        sync.run(
            config,
            dry_run=True,
            refresh_changed=False,
            generate_cards=False,
            harvest_results=False,
            api_key=None,
            card_base_url="https://example.invalid",
            source_ids=("manual:papers/pdfs/missing.pdf",),
        )

    assert not (tmp_path / "papers" / "md").exists()


@pytest.mark.parametrize(
    ("interactive", "message"), [(False, "requires approval"), (True, "not approved")]
)
def test_sync_requires_explicit_batch_approval_before_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    interactive: bool,
    message: str,
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(sync.sys, "stdin", SimpleNamespace(isatty=lambda: interactive))
    monkeypatch.setattr("builtins.input", lambda _: "n")
    monkeypatch.setattr(
        "paper_extract.convert.create_converter",
        lambda *_args: pytest.fail("Marker loaded before approval"),
    )

    with pytest.raises(SystemExit, match=message):
        sync.run(
            config,
            dry_run=False,
            refresh_changed=False,
            generate_cards=False,
            harvest_results=False,
            api_key=None,
            card_base_url="https://example.invalid",
        )

    output = capsys.readouterr().out
    assert "Loading Marker" not in output and "[1/1]" not in output
    assert not (tmp_path / "papers" / "md").exists()


def test_skipped_card_retains_hidden_conversion_then_resumes_without_reconversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    conversions = 0

    def convert_once(
        converter: object, source: Path, destination: Path, slug: str
    ) -> ConversionArtifacts:
        nonlocal conversions
        conversions += 1
        return fake_conversion(converter, source, destination, slug)

    monkeypatch.setattr("paper_extract.worker.convert_one", convert_once)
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
        yes=True,
    )

    out_dir = tmp_path / "papers" / "md"
    checkpoint_root = out_dir / ".paper-extract-work"
    assert not (out_dir / "paper").exists()
    assert (next(checkpoint_root.iterdir()) / "bundle" / "paper.md").is_file()
    output = capsys.readouterr().out
    assert "[1/1] paper  Extracting tables and figures…" in output
    assert "[1/1] paper  CHECKPOINTED in " in output
    assert "Generating card" not in output and "Published in" not in output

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
    monkeypatch.setattr("paper_extract.card.create_client", lambda *_args: client)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter",
        lambda *_args: pytest.fail("saved conversion was not reused"),
    )
    sync.run(
        config,
        dry_run=False,
        refresh_changed=False,
        generate_cards=True,
        harvest_results=True,
        api_key="key",
        card_base_url="https://example.invalid",
        yes=True,
    )

    assert conversions == 1
    assert (out_dir / "paper" / "paper.md").is_file()
    assert not tuple(checkpoint_root.iterdir())
    output = capsys.readouterr().out
    assert "[1/1] paper  Generating card…" in output
    assert "[1/1] paper  Published in " in output
    assert "Loading Marker" not in output and "Converting PDF" not in output
    assert "Extracting tables" not in output


def test_failed_publication_recovers_outside_the_next_job_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    source = pdfs / "First.pdf"
    source.write_bytes(b"first")
    now = 100.0
    monkeypatch.setattr(sync, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr("paper_extract.convert.create_converter", lambda *_: object())
    monkeypatch.setattr(sync.worker, "convert_one", fake_conversion)
    monkeypatch.setattr(card, "create_client", lambda *_: object())
    monkeypatch.setattr(
        card,
        "request_completion",
        lambda *args, **kwargs: {"choices": [{"message": {"content": VALID_CARD}}]},
    )
    options = {
        "dry_run": False,
        "yes": True,
        "refresh_changed": False,
        "card_base_url": "https://example.invalid",
    }

    def fail_publish(*_args: object) -> None:
        nonlocal now
        now += 102
        raise OSError(f"cannot publish {source}")

    with monkeypatch.context() as patch:
        patch.setattr(sync.worker, "publish_local", fail_publish)
        sync.run(
            config, generate_cards=True, harvest_results=True, api_key="key", **options
        )
    output = capsys.readouterr().out
    assert "[1/1] first  FAILED after 1m 42s: cannot publish <source>" in output
    assert "Published" not in output
    assert "failed=1" in output

    (pdfs / "Next.pdf").write_bytes(b"next")
    publish = sync.worker.publish_local

    def publish_with_warning(result: sync.worker.WorkerResult, destination: Path) -> str:
        nonlocal now
        publish(result, destination)
        now += 2
        return "cleanup [error]"

    monkeypatch.setattr(sync.worker, "publish_local", publish_with_warning)
    sync.run(
        config, generate_cards=False, harvest_results=False, api_key=None, **options
    )
    output = capsys.readouterr().out
    assert "Recovery: first  Published in 2s." in output
    assert "Recovery: first  Could not remove the checkpoint: cleanup [error]" in output
    assert "[1/1] next  Converting PDF…" in output
    assert "[1/1] next  CHECKPOINTED in <1s." in output
    assert "Generating card" not in output and "Extracting tables" not in output
    assert "failed=0" in output
    assert (Path(config.paths.out) / "first" / "first.md").is_file()


@pytest.mark.parametrize("same_model", [True, False])
def test_unavailable_card_model_skips_only_jobs_needing_new_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    same_model: bool,
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    assert config.source is not None
    config.source.write_text('[card]\nmodel = "provider/retired"\n')
    retired = load_config(str(config.source))
    original = retired if same_model else config
    out = Path(config.paths.out)
    conversions = []
    requests = []

    def convert(
        converter: object, source: Path, destination: Path, slug: str
    ) -> ConversionArtifacts:
        conversions.append(slug)
        return fake_conversion(converter, source, destination, slug)

    def request(_client: object, *, model: str, **_kwargs: object) -> object:
        requests.append(model)
        if len(requests) > 1 and model == retired.card.model:
            raise card.CardModelUnavailable("Set [card].model to an available model.")
        return {"choices": [{"message": {"content": VALID_CARD}}]}

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("paper_extract.worker.convert_one", convert)
    monkeypatch.setattr("paper_extract.convert.create_converter", lambda *_: object())
    monkeypatch.setattr(card, "create_client", lambda *_: object())
    monkeypatch.setattr(card, "request_completion", request)
    options = {
        "refresh_changed": False,
        "generate_cards": True,
        "harvest_results": True,
        "api_key": "key",
        "card_base_url": "https://example.invalid",
    }
    # Interrupt between saving the response and validating it.
    (pdfs / "Saved.pdf").write_bytes(b"saved")
    with monkeypatch.context() as patch:
        patch.setattr(card, "publish_completion", interrupt)
        with pytest.raises(KeyboardInterrupt):
            sync.run(original, dry_run=False, yes=True, **options)
    (pdfs / "First.pdf").write_bytes(b"first")
    (pdfs / "Next.pdf").write_bytes(b"next")
    capsys.readouterr()
    with pytest.raises(SystemExit) as error:
        sync.run(retired, dry_run=False, yes=True, **options)
    assert error.value.code == 1
    output = " ".join(capsys.readouterr().out.split())
    assert "[1/3] first FAILED after" in output and "[card].model" in output
    assert "[2/3] next SKIPPED: card model unavailable." in output
    assert "[2/3] next Converting" not in output
    if same_model:
        assert "[3/3] saved Using saved card response…" in output
        assert "[3/3] saved Generating card" not in output
        assert "[3/3] saved Published in " in output
    else:
        assert "[3/3] saved SKIPPED: card model unavailable." in output
    assert "card --model" not in output
    assert f"failed=1 model-skipped={1 if same_model else 2}" in output
    assert conversions == ["saved", "first"]
    assert requests == [original.card.model, retired.card.model]
    assert not (out / "next").exists()
    assert (out / "saved" / "results" / "INDEX.md").is_file() is same_model
    assert ("saved.md" in Path(config.paths.catalog).read_text()) is same_model

    # Resuming needs a new card for First but only Next needs conversion.
    sync.run(config, dry_run=True, **options)
    preview = capsys.readouterr().out
    assert "paid-cards=2" in preview and "convert=1" in preview
    sync.run(config, dry_run=False, yes=True, **options)
    assert conversions == ["saved", "first", "next"]
    assert requests == [
        original.card.model,
        retired.card.model,
        config.card.model,
        config.card.model,
    ]
    assert (out / "saved" / "results" / "INDEX.md").is_file()
    assert (out / "first" / "first.md").is_file()
    assert not tuple((out / ".paper-extract-work").iterdir())


def test_invalid_card_response_is_retained_and_retry_is_reapproved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, pdfs = configured_workspace(tmp_path)
    (pdfs / "Paper.pdf").write_bytes(b"pdf")
    conversions = requests = 0

    def convert_once(
        converter: object, source: Path, destination: Path, slug: str
    ) -> ConversionArtifacts:
        nonlocal conversions
        conversions += 1
        return fake_conversion(converter, source, destination, slug)

    class Completions:
        def create(self, **_kwargs: object) -> object:
            nonlocal requests
            requests += 1
            content = "invalid" if requests == 1 else VALID_CARD
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    monkeypatch.setattr("paper_extract.worker.convert_one", convert_once)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
    monkeypatch.setattr("paper_extract.card.create_client", lambda *_args: client)
    options = {
        "refresh_changed": False,
        "generate_cards": True,
        "harvest_results": True,
        "api_key": "key",
        "card_base_url": "https://example.invalid",
    }

    sync.run(config, dry_run=False, yes=True, **options)
    capsys.readouterr()

    out_dir = tmp_path / "papers" / "md"
    checkpoint_root = out_dir / ".paper-extract-work"
    checkpoint = next(checkpoint_root.iterdir())
    responses = checkpoint / "responses"
    assert not (out_dir / "paper").exists()
    assert len(tuple(responses.glob("card-response-*.json"))) == 1
    assert len(tuple(responses.glob("card-response-*.error.txt"))) == 1

    sync.run(config, dry_run=True, **options)
    assert "card=retry" in capsys.readouterr().out
    assert requests == 1

    sync.run(config, dry_run=False, yes=True, **options)

    assert conversions == 1
    assert requests == 2
    assert card.card_path(out_dir / "paper", "paper", config.card.model).is_file()
    assert not tuple(checkpoint_root.iterdir())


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

    monkeypatch.setattr("paper_extract.worker.convert_one", convert_without_results)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
    options = {
        "refresh_changed": False,
        "generate_cards": False,
        "harvest_results": True,
        "api_key": None,
        "card_base_url": "https://example.invalid",
        "yes": True,
    }

    sync.run(config, dry_run=False, **options)
    capsys.readouterr()
    checkpoint = next((tmp_path / "papers" / "md" / ".paper-extract-work").iterdir())
    index = checkpoint / "bundle" / "results" / "INDEX.md"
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
    monkeypatch.setattr("paper_extract.worker.convert_one", fake_conversion)
    monkeypatch.setattr(
        "paper_extract.convert.create_converter", lambda *_args: object()
    )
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
    monkeypatch.setattr("paper_extract.card.create_client", lambda *_args: client)
    options = {
        "dry_run": False,
        "refresh_changed": False,
        "generate_cards": True,
        "harvest_results": True,
        "api_key": "key",
        "card_base_url": "https://example.invalid",
        "yes": True,
    }
    sync.run(config, **options)
    capsys.readouterr()
    paper_dir = tmp_path / "papers" / "md" / "paper"

    pdf.write_bytes(b"revised")
    sync.run(config, **options)
    changed_output = capsys.readouterr().out
    changed = load_manifest(manifest_path(paper_dir, "paper"))
    assert "stale=1" in changed_output
    assert changed.status.stale is True
    assert paper_dir.is_dir()

    pdf.unlink()
    sync.run(config, **options)
    removed_output = capsys.readouterr().out
    removed = load_manifest(manifest_path(paper_dir, "paper"))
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
        identity="zotero:user:0:ABCD1234",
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
        server_id="server",
        library_type="user",
        library_id=0,
        item_key="ABCD1234",
        item_version=7,
        item_type="journalArticle",
    )
    monkeypatch.setattr(sync, "scan_zotero_sources", lambda _path: (zotero,))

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
