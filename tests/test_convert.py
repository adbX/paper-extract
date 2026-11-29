import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from paper_extract import convert


@pytest.mark.parametrize("ocr_inline_math", [None, False, True])
def test_inline_math_setting_reaches_marker_only_when_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ocr_inline_math: bool | None
) -> None:
    pdfs = tmp_path / "pdfs"
    pdfs.mkdir()
    (pdfs / "paper.pdf").write_bytes(b"pdf")
    captured = {}

    class FakeConfigParser:
        def __init__(self, config: dict[str, object]) -> None:
            captured.update(config)

        def generate_config_dict(self) -> dict[str, object]:
            return captured

        def get_processors(self) -> list[object]:
            return []

        def get_renderer(self) -> None:
            return None

        def get_llm_service(self) -> None:
            return None

    marker = ModuleType("marker")
    marker_config = ModuleType("marker.config")
    marker_parser = ModuleType("marker.config.parser")
    marker_converters = ModuleType("marker.converters")
    marker_pdf = ModuleType("marker.converters.pdf")
    marker_models = ModuleType("marker.models")
    marker_output = ModuleType("marker.output")
    marker_parser.ConfigParser = FakeConfigParser
    marker_pdf.PdfConverter = lambda **kwargs: object()
    marker_models.create_model_dict = lambda: {}
    marker_output.output_exists = lambda *args: True
    marker_output.save_output = lambda *args: None
    for name, module in {
        "marker": marker,
        "marker.config": marker_config,
        "marker.config.parser": marker_parser,
        "marker.converters": marker_converters,
        "marker.converters.pdf": marker_pdf,
        "marker.models": marker_models,
        "marker.output": marker_output,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    convert.run(
        pdfs_dir=str(pdfs),
        out_dir=str(tmp_path / "out"),
        mode="balanced",
        force_ocr=False,
        ocr_inline_math=ocr_inline_math,
        highres_dpi=None,
        use_llm=True,
        redo_inline_math=False,
        model="provider/model",
        api_key="key",
    )

    if ocr_inline_math is None:
        assert "ocr_inline_math" not in captured
    else:
        assert captured["ocr_inline_math"] is ocr_inline_math
    assert captured["max_retries"] == 0
    assert captured["openrouter_model"] == "provider/model"


def test_all_skipped_batch_does_not_load_marker_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdfs = tmp_path / "pdfs"
    out = tmp_path / "out"
    pdfs.mkdir()
    (pdfs / "paper.pdf").write_bytes(b"pdf")
    (out / "paper").mkdir(parents=True)
    monkeypatch.setattr(
        convert,
        "create_converter",
        lambda *_args: pytest.fail("Marker models were loaded"),
    )
    monkeypatch.setattr(
        "paper_extract.sync.existing_output_complete",
        lambda *_args, **_kwargs: True,
    )

    convert.run(
        pdfs_dir=str(pdfs),
        out_dir=str(out),
        mode=None,
        force_ocr=False,
        ocr_inline_math=None,
        highres_dpi=None,
        use_llm=False,
        redo_inline_math=False,
        model="provider/model",
        api_key=None,
        workspace_dir=str(tmp_path),
    )


def test_partial_existing_output_is_not_mistaken_for_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdfs = tmp_path / "pdfs"
    out = tmp_path / "out"
    pdfs.mkdir()
    (pdfs / "paper.pdf").write_bytes(b"pdf")
    (out / "paper").mkdir(parents=True)
    monkeypatch.setattr(
        convert,
        "create_converter",
        lambda *_args: pytest.fail("Marker models were loaded"),
    )

    with pytest.raises(SystemExit, match="without complete matching paper state"):
        convert.run(
            pdfs_dir=str(pdfs),
            out_dir=str(out),
            mode=None,
            force_ocr=False,
            ocr_inline_math=None,
            highres_dpi=None,
            use_llm=False,
            redo_inline_math=False,
            model="provider/model",
            api_key=None,
            workspace_dir=str(tmp_path),
        )


def test_slug_collision_stops_before_model_loading_or_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdfs = tmp_path / "pdfs"
    pdfs.mkdir()
    (pdfs / "A Paper.pdf").write_bytes(b"one")
    (pdfs / "A--Paper.pdf").write_bytes(b"two")
    monkeypatch.setattr(
        convert,
        "create_converter",
        lambda *_args: pytest.fail("Marker models were loaded"),
    )
    monkeypatch.setattr(
        "paper_extract.sync.manual_source",
        lambda *_args, **_kwargs: pytest.fail("source was fingerprinted"),
    )

    with pytest.raises(SystemExit, match="filenames collide"):
        convert.run(
            pdfs_dir=str(pdfs),
            out_dir=str(tmp_path / "out"),
            mode=None,
            force_ocr=False,
            ocr_inline_math=None,
            highres_dpi=None,
            use_llm=False,
            redo_inline_math=False,
            model="provider/model",
            api_key=None,
            workspace_dir=str(tmp_path),
        )


def test_converter_is_reused_for_multiple_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdfs = tmp_path / "pdfs"
    pdfs.mkdir()
    (pdfs / "one.pdf").write_bytes(b"one")
    (pdfs / "two.pdf").write_bytes(b"two")
    converter = object()
    created = 0
    published = []

    def create(*_args: object) -> object:
        nonlocal created
        created += 1
        return converter

    def publish(planned: object, **kwargs: object) -> object:
        assert kwargs["converter"] is converter
        published.append(planned)
        return SimpleNamespace(conversion=SimpleNamespace(figures=0, pages=0))

    monkeypatch.setattr(convert, "create_converter", create)
    monkeypatch.setattr("paper_extract.sync.publish_new_paper", publish)

    convert.run(
        pdfs_dir=str(pdfs),
        out_dir=str(tmp_path / "out"),
        mode=None,
        force_ocr=False,
        ocr_inline_math=None,
        highres_dpi=None,
        use_llm=False,
        redo_inline_math=False,
        model="provider/model",
        api_key=None,
        workspace_dir=str(tmp_path),
    )

    assert created == 1
    assert len(published) == 2


def test_convert_one_requires_complete_marker_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "stage"
    destination.mkdir()
    rendered = SimpleNamespace(
        images={"figure.png": object()}, metadata={"page_stats": [{}, {}]}
    )

    def save_output(_rendered: object, out: str, slug: str) -> None:
        output = Path(out)
        (output / f"{slug}.md").write_text("markdown", encoding="utf-8")
        (output / f"{slug}_meta.json").write_text("{}", encoding="utf-8")
        (output / "figure.png").write_bytes(b"image")

    marker_output = ModuleType("marker.output")
    marker_output.save_output = save_output
    monkeypatch.setitem(sys.modules, "marker.output", marker_output)

    artifacts = convert.convert_one(
        lambda _path: rendered,
        tmp_path / "paper.pdf",
        destination,
        "paper",
    )

    assert artifacts.markdown == destination / "paper.md"
    assert artifacts.metadata == destination / "paper_meta.json"
    assert artifacts.images == (destination / "figure.png",)
    assert artifacts.pages == 2
    assert artifacts.figures == 1
