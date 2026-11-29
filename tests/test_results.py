from pathlib import Path
from types import SimpleNamespace

import pytest

from paper_extract import results
from paper_extract.results import collect_items, harvest, harvest_one


def test_results_preserves_existing_curation_without_force(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    results_dir = paper_dir / "results"
    results_dir.mkdir(parents=True)
    curated = results_dir / "curated.md"
    curated.write_text("keep", encoding="utf-8")
    (paper_dir / "paper.md").write_text(
        "Table 1: Values\n\n| Name | Value |\n|---|---|\n| A | 1 |\n",
        encoding="utf-8",
    )

    skipped = harvest(paper_dir, force=False)

    assert skipped.status == "skipped"
    assert curated.read_text(encoding="utf-8") == "keep"

    rebuilt = harvest(paper_dir, force=True)

    assert rebuilt.status == "harvested"
    assert not curated.exists()
    assert (results_dir / "table-01.md").is_file()


def test_harvest_one_uses_explicit_slug_in_staging_directory(tmp_path: Path) -> None:
    paper_dir = tmp_path / ".paper-extract-paper-random"
    paper_dir.mkdir()
    (paper_dir / "paper.md").write_text(
        "Table 1: Values\n\n| Name | Value |\n|---|---|\n| A | 1 |\n",
        encoding="utf-8",
    )
    (paper_dir / "paper_meta.json").write_text(
        '{"page_stats": [{"block_metadata": {"llm_request_count": 1, '
        '"llm_error_count": 0}}]}',
        encoding="utf-8",
    )

    harvested = harvest_one(paper_dir, "paper", force=True)

    assert harvested.status == "harvested"
    index = (paper_dir / "results" / "INDEX.md").read_text(encoding="utf-8")
    assert "# Results index — paper" in index
    assert "LLM cleanup: 1 requests" in index


def test_failed_results_rebuild_preserves_existing_curation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_dir = tmp_path / "paper"
    results_dir = paper_dir / "results"
    results_dir.mkdir(parents=True)
    curated = results_dir / "curated.md"
    curated.write_text("keep", encoding="utf-8")
    (paper_dir / "paper.md").write_text(
        "Table 1: Values\n\n| Name | Value |\n|---|---|\n| A | 1 |\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        results,
        "_write_index",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("write failed")),
    )

    with pytest.raises(RuntimeError, match="write failed"):
        harvest_one(paper_dir, "paper", force=True)

    assert curated.read_text(encoding="utf-8") == "keep"
    assert not list(paper_dir.glob(".paper-extract-results-*"))


def test_harvest_ignores_images_outside_the_paper_directory(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (tmp_path / "outside.png").write_bytes(b"private")
    (paper_dir / "paper.md").write_text(
        "Figure 1: Outside\n\n![](../outside.png)\n",
        encoding="utf-8",
    )

    harvested = harvest_one(paper_dir, "paper", force=True)

    assert harvested.status == "no items"
    results_dir = paper_dir / "results"
    assert sorted(path.name for path in results_dir.iterdir()) == ["INDEX.md"]
    assert "0 items harvested" in (results_dir / "INDEX.md").read_text(encoding="utf-8")


def test_harvest_does_not_copy_state_referenced_as_an_image(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "private_state.json").write_text(
        '{"source": {"path": "/private/source.pdf"}}', encoding="utf-8"
    )
    (paper_dir / "paper.md").write_text(
        "Figure 1: State\n\n![](private_state.json)\n",
        encoding="utf-8",
    )

    harvested = harvest_one(paper_dir, "paper", force=True)

    assert harvested.status == "no items"
    results_dir = paper_dir / "results"
    assert sorted(path.name for path in results_dir.iterdir()) == ["INDEX.md"]
    assert "0 items harvested" in (results_dir / "INDEX.md").read_text(encoding="utf-8")


def test_harvest_copies_a_verified_conversion_image(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "figure.jpeg").write_bytes(b"\xff\xd8\xffimage")
    (paper_dir / "paper.md").write_text(
        "Figure 1: Result\n\n![](figure.jpeg)\n",
        encoding="utf-8",
    )

    harvested = harvest_one(paper_dir, "paper", force=True)

    assert harvested.status == "harvested"
    assert (paper_dir / "results" / "figure-01.jpeg").read_bytes() == (
        b"\xff\xd8\xffimage"
    )


def test_collect_items_rejects_valid_image_outside_conversion_artifacts(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed.jpeg"
    unlisted = tmp_path / "unlisted.jpeg"
    allowed.write_bytes(b"\xff\xd8\xffallowed")
    unlisted.write_bytes(b"\xff\xd8\xffunlisted")

    items, _orphans = collect_items(
        "Figure 1: Result\n\n![](unlisted.jpeg)\n",
        tmp_path,
        allowed_images=(allowed,),
    )

    assert items == []


def test_results_restores_interrupted_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_dir = tmp_path / "paper"
    results_dir = paper_dir / "results"
    results_dir.mkdir(parents=True)
    (results_dir / "curated.md").write_text("keep", encoding="utf-8")
    (paper_dir / "paper.md").write_text("body", encoding="utf-8")
    (paper_dir / "paper_manifest.json").write_text("{}", encoding="utf-8")
    backup = paper_dir / ".paper-extract-results-backup"
    results_dir.replace(backup)
    monkeypatch.setattr(
        results,
        "load_manifest",
        lambda _path: SimpleNamespace(
            artifacts=SimpleNamespace(results=("results/curated.md",))
        ),
    )

    with pytest.raises(RuntimeError, match="restored interrupted results rebuild"):
        harvest_one(paper_dir, "paper", force=False)

    assert (results_dir / "curated.md").read_text(encoding="utf-8") == "keep"
    assert not backup.exists()


def test_batch_ignores_transaction_staging_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visible = tmp_path / "paper"
    visible.mkdir()
    hidden = tmp_path / ".paper-extract-paper-random"
    hidden.mkdir()
    called = []
    monkeypatch.setattr(
        results,
        "harvest",
        lambda paper, force: called.append((paper, force))
        or results.Harvest(0, "no items"),
    )

    results.run(str(tmp_path), force=False)

    assert called == [(visible, False)]
