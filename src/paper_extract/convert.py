"""convert: PDFs -> per-paper markdown+figures via marker.

Papers are processed sequentially (no parallelization). Already-converted papers are
skipped so the batch is safe to interrupt and resume.

Marker 2.0 runs its models in shared surya inference servers rather than in this
process. On Apple Silicon that server is llama.cpp, so `llama-server` has to be on
PATH (`brew install llama.cpp`) for any mode that reaches the VLM. Marker picks its
own mode by device — `balanced` on CUDA, `fast` on CPU and MPS — so an MPS machine
that wants VLM layout and inline-math OCR has to ask for `--mode balanced` outright.
"""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn


def sanitize_stem(stem: str) -> str:
    """Slugify a PDF/paper stem into a machine-readable name.

    Lowercase, ASCII-only, with every run of non-alphanumeric characters collapsed
    to a single hyphen and leading/trailing hyphens stripped. Idempotent, so
    re-running over an already-sanitized name (and thus resume/skip) is a no-op::

        'Alizadeh et al. - 2026 - AI Coding Agents' -> 'alizadeh-et-al-2026-ai-coding-agents'
    """
    ascii_stem = (
        unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_stem.lower()).strip("-")
    return slug or "paper"


@dataclass(frozen=True, slots=True)
class ConversionOptions:
    mode: str | None
    force_ocr: bool
    ocr_inline_math: bool | None
    highres_dpi: int | None
    use_llm: bool
    redo_inline_math: bool
    model: str
    cleanup_max_retries: int = 0

    def state_values(self) -> tuple[tuple[str, str | int | bool | None], ...]:
        return (
            ("cleanup_max_retries", self.cleanup_max_retries),
            ("force_ocr", self.force_ocr),
            ("highres_dpi", self.highres_dpi),
            ("mode", self.mode),
            ("model", self.model if self.use_llm else None),
            ("ocr_inline_math", self.ocr_inline_math),
            ("redo_inline_math", self.redo_inline_math),
            ("use_llm", self.use_llm),
        )


@dataclass(frozen=True, slots=True)
class ConversionArtifacts:
    markdown: Path
    metadata: Path
    images: tuple[Path, ...]
    pages: int
    figures: int


def create_converter(options: ConversionOptions, api_key: str | None) -> object:
    """Construct Marker's expensive reusable converter once per batch."""
    from marker.config.parser import ConfigParser
    from marker.converters.pdf import PdfConverter
    from marker.models import create_model_dict

    config: dict[str, object] = {
        "output_format": "markdown",
        "force_ocr": options.force_ocr,
        "paginate_output": True,
    }
    if options.mode:
        config["mode"] = options.mode
    if options.ocr_inline_math is not None:
        config["ocr_inline_math"] = options.ocr_inline_math
    if options.highres_dpi:
        config["highres_image_dpi"] = options.highres_dpi
    if options.use_llm:
        config.update(
            {
                "use_llm": True,
                "redo_inline_math": options.redo_inline_math,
                "llm_service": "marker.services.openrouter.OpenRouterService",
                "openrouter_model": options.model,
                "openrouter_api_key": api_key,
                "max_retries": options.cleanup_max_retries,
            }
        )

    config_parser = ConfigParser(config)
    return PdfConverter(
        config=config_parser.generate_config_dict(),
        artifact_dict=create_model_dict(),
        processor_list=config_parser.get_processors(),
        renderer=config_parser.get_renderer(),
        llm_service=config_parser.get_llm_service(),
    )


def convert_one(
    converter: object, pdf_path: Path, destination: Path, slug: str
) -> ConversionArtifacts:
    """Convert one PDF into an empty caller-owned staging directory."""
    from marker.output import save_output

    if not destination.is_dir() or any(destination.iterdir()):
        raise ValueError(
            f"conversion destination must be an empty directory: {destination}"
        )

    rendered = converter(str(pdf_path))  # type: ignore[operator]
    save_output(rendered, str(destination), slug)

    markdown = destination / f"{slug}.md"
    metadata = destination / f"{slug}_meta.json"
    if not markdown.is_file() or markdown.stat().st_size == 0:
        raise ValueError("Marker did not produce nonempty Markdown")
    if not metadata.is_file() or metadata.stat().st_size == 0:
        raise ValueError("Marker did not produce conversion metadata")
    try:
        metadata_value = json.loads(metadata.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Marker produced invalid conversion metadata") from exc
    if not isinstance(metadata_value, dict):
        raise ValueError("Marker conversion metadata must be an object")

    image_names = tuple(sorted((getattr(rendered, "images", {}) or {}).keys()))
    images = tuple(destination / name for name in image_names)
    if any(
        image.parent != destination or not image.is_file() or image.stat().st_size == 0
        for image in images
    ):
        raise ValueError("Marker did not produce every rendered image")

    rendered_metadata = getattr(rendered, "metadata", None) or {}
    page_stats = (
        rendered_metadata.get("page_stats", [])
        if isinstance(rendered_metadata, dict)
        else []
    )
    return ConversionArtifacts(
        markdown=markdown,
        metadata=metadata,
        images=images,
        pages=len(page_stats),
        figures=len(images),
    )


def run(
    pdfs_dir: str,
    out_dir: str,
    mode: str | None,
    force_ocr: bool,
    ocr_inline_math: bool | None,
    highres_dpi: int | None,
    use_llm: bool,
    redo_inline_math: bool,
    model: str,
    api_key: str | None,
    workspace_dir: str | None = None,
) -> None:
    from .sync import (
        PlannedPaper,
        existing_output_complete,
        manual_identity,
        manual_source,
        publish_new_paper,
        safe_error,
    )

    console = Console()
    pdfs_path = Path(pdfs_dir)
    out_path = Path(out_dir)

    pdfs = sorted(pdfs_path.glob("*.pdf"))
    if not pdfs:
        console.print(f"[yellow]No PDFs found in[/] {pdfs_path.resolve()}")
        return

    by_slug: dict[str, Path] = {}
    for pdf in pdfs:
        slug = sanitize_stem(pdf.stem)
        if previous := by_slug.get(slug):
            raise SystemExit(
                f"error: PDF filenames collide at output slug {slug!r}: "
                f"{previous.name}, {pdf.name}"
            )
        by_slug[slug] = pdf

    workspace = Path(workspace_dir).absolute() if workspace_dir else Path.cwd()
    pending = []
    for slug, pdf in by_slug.items():
        destination = out_path / slug
        if not destination.exists():
            pending.append((slug, pdf))
            continue
        identity = manual_identity(pdf, workspace=workspace)
        if not existing_output_complete(
            destination, slug=slug, source_identity=identity
        ):
            raise SystemExit(
                f"error: output for {slug!r} exists without complete matching paper state"
            )
    skipped = len(pdfs) - len(pending)
    if not pending:
        console.print(
            f"\n[bold]Done.[/] converted=0 skipped={skipped} failed=0 "
            f"| pages=0 figures=0 -> {out_path.resolve()}"
        )
        return

    options = ConversionOptions(
        mode=mode,
        force_ocr=force_ocr,
        ocr_inline_math=ocr_inline_math,
        highres_dpi=highres_dpi,
        use_llm=use_llm,
        redo_inline_math=redo_inline_math,
        model=model,
    )

    prepared = []
    failed = 0
    for slug, pdf in pending:
        try:
            prepared.append((slug, manual_source(pdf, workspace=workspace)))
        except Exception as exc:  # noqa: BLE001 - one paper must not abort the batch
            failed += 1
            console.print(f"[red]FAILED[/] {slug}: {safe_error(exc, pdf)}")
    if not prepared:
        console.print(
            f"\n[bold]Done.[/] converted=0 skipped={skipped} failed={failed} "
            f"| pages=0 figures=0 -> {out_path.resolve()}"
        )
        return

    settings = [f"mode={mode or 'marker default'}", f"force_ocr={force_ocr}"]
    if ocr_inline_math is not None:
        settings.append(f"ocr_inline_math={ocr_inline_math}")
    if highres_dpi:
        settings.append(f"highres_dpi={highres_dpi}")
    settings.append(f"use_llm={use_llm}" + (f", model={model}" if use_llm else ""))
    console.print(f"Loading marker models [dim]({', '.join(settings)})[/dim] …")

    converter = create_converter(options, api_key)

    converted = 0
    total_pages = total_figures = 0

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Converting", total=len(prepared))
        for slug, source in prepared:
            progress.update(task, description=f"[cyan]{slug[:48]}[/]")
            try:
                published = publish_new_paper(
                    PlannedPaper(
                        source=source,
                        slug=slug,
                        destination=out_path / slug,
                        existing=None,
                    ),
                    converter=converter,
                    options=options,
                )
                total_figures += published.conversion.figures
                total_pages += published.conversion.pages
                converted += 1
            except Exception as exc:  # noqa: BLE001 - one paper must not abort the batch
                failed += 1
                console.print(f"[red]FAILED[/] {slug}: {safe_error(exc, source.path)}")
            progress.advance(task)

    console.print(
        f"\n[bold]Done.[/] converted={converted} skipped={skipped} failed={failed} "
        f"| pages={total_pages} figures={total_figures} -> {out_path.resolve()}"
    )
