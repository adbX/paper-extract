"""paper-extract: turn a folder of scientific-paper PDFs into a markdown+figures
library with per-paper idea digests ("cards").

Seven subcommands:
  convert  PDFs -> markdown+figures via marker (LLM cleanup on by default)
  card     per-paper markdown -> a compressed structured digest via an LLM
  results  per-paper markdown -> a flat results/ folder of figures and tables to curate
  sync     reconcile configured sources and run missing pipeline stages
  index    rebuild the deterministic local paper catalog
  search   query catalog bibliographic metadata
  list     emit all catalog records
"""

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from .config import Config, ConfigError, load_config

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def _build_parser(config: Config) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="paper-extract",
        description="Convert scientific-paper PDFs to a markdown library with idea digests.",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="TOML configuration file (or set PAPER_EXTRACT_CONFIG).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    conv = sub.add_parser(
        "convert", help="Convert PDFs to markdown+figures via marker."
    )
    conv.add_argument("--pdfs", default=config.paths.pdfs, help="Input PDF folder.")
    conv.add_argument("--out", default=config.paths.out, help="Output markdown folder.")
    conv.add_argument(
        "--mode",
        choices=("balanced", "fast"),
        default=config.convert.mode,
        help="Conversion mode (default: marker's own, by device — balanced on "
        "CUDA, fast on CPU/MPS). balanced uses the VLM for layout and OCRs "
        "inline math; fast uses the lightweight CPU detectors.",
    )
    conv.add_argument(
        "--force-ocr",
        action=argparse.BooleanOptionalAction,
        default=config.convert.force_ocr,
        help="Re-OCR every page instead of trusting the embedded text layer. "
        "Off by default: born-digital PDFs carry exact text, and marker "
        "re-OCRs any page whose embedded text is bad.",
    )
    conv.add_argument(
        "--ocr-inline-math",
        action=argparse.BooleanOptionalAction,
        default=config.convert.ocr_inline_math,
        help="OCR text blocks that look like inline math, which the PDF text "
        "layer returns as garbled glyphs. Marker does this on its own in "
        "balanced mode only, so fast mode needs the flag to get LaTeX.",
    )
    conv.add_argument(
        "--highres-dpi",
        type=_positive_int,
        default=config.convert.highres_dpi,
        help="DPI of the high-res page crops saved as figures and shown to the "
        "LLM (default: marker's own, 192).",
    )
    conv.add_argument(
        "--use-llm",
        action=argparse.BooleanOptionalAction,
        default=config.convert.use_llm,
        help="Enable or disable the LLM cleanup pass (on by default when an API key is present).",
    )
    conv.add_argument(
        "--redo-inline-math",
        action=argparse.BooleanOptionalAction,
        default=config.convert.redo_inline_math,
        help="Highest-quality inline-math pass (only meaningful with the LLM pass).",
    )
    conv.add_argument(
        "--model",
        default=config.convert.model,
        help="OpenRouter model for the cleanup pass.",
    )

    card = sub.add_parser(
        "card", help="Generate a structured digest per converted paper."
    )
    card.add_argument(
        "--out", default=config.paths.out, help="Markdown folder to read/write."
    )
    card.add_argument("--model", default=config.card.model, help="OpenRouter model.")
    prompt = card.add_mutually_exclusive_group()
    prompt.add_argument(
        "--prompt",
        default=argparse.SUPPRESS,
        help="UTF-8 file that replaces the complete packaged card prompt.",
    )
    prompt.add_argument(
        "--context",
        default=argparse.SUPPRESS,
        help="UTF-8 research context inserted into the packaged card prompt.",
    )
    card.add_argument(
        "--force",
        action="store_true",
        help="Regenerate cards even if they already exist.",
    )

    results = sub.add_parser(
        "results", help="Harvest each paper's figures and tables into results/."
    )
    results.add_argument(
        "--out", default=config.paths.out, help="Markdown folder to read/write."
    )
    results.add_argument(
        "--force",
        action="store_true",
        help="Rebuild results/ folders that already exist (discards curation).",
    )

    synchronization = sub.add_parser(
        "sync",
        help="Reconcile configured sources and run every missing pipeline stage.",
    )
    synchronization.add_argument(
        "--dry-run",
        action="store_true",
        help="Report work and paid card calls without writing.",
    )
    synchronization.add_argument(
        "--refresh-changed",
        action="store_true",
        help="Transactionally rebuild stale papers and requested artifacts.",
    )
    synchronization.add_argument(
        "--no-card",
        action="store_true",
        help="Skip card generation and paid card calls.",
    )
    synchronization.add_argument(
        "--no-results",
        action="store_true",
        help="Skip result harvesting.",
    )

    sub.add_parser(
        "index",
        help="Reconcile local artifacts and rebuild the deterministic catalog.",
    )

    search = sub.add_parser("search", help="Search catalog bibliographic metadata.")
    search.add_argument(
        "query", help="DOI, arXiv ID, key, title, author, venue, or tag."
    )
    search.add_argument(
        "--field",
        metavar="FIELD",
        help="Restrict matching to one bibliographic field.",
    )
    search.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON with resolved artifact paths.",
    )

    listing = sub.add_parser("list", help="List every local catalog record.")
    listing.add_argument(
        "--format",
        choices=("human", "jsonl", "tsv"),
        default="human",
        help="Output format (default: human).",
    )

    return parser


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _config_argument(argv: list[str]) -> str | None:
    parser = argparse.ArgumentParser(prog="paper-extract", add_help=False)
    parser.add_argument("--config")
    return parser.parse_known_args(argv)[0].config


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    cli_config = _config_argument(argv)
    selected_config = (
        cli_config if cli_config is not None else os.environ.get("PAPER_EXTRACT_CONFIG")
    )
    try:
        config = load_config(selected_config)
    except ConfigError as exc:
        raise SystemExit(f"error: {exc}") from exc

    dotenv_dir = config.source.parent if config.source else Path.cwd()
    load_dotenv(dotenv_path=dotenv_dir / ".env", override=False)
    api_key = os.environ.get("OPENROUTER_API_KEY")

    args = _build_parser(config).parse_args(argv)

    if args.command == "convert":
        from . import convert

        use_llm = args.use_llm
        if use_llm and not api_key:
            print(
                "warning: OPENROUTER_API_KEY not set; running convert without the LLM pass "
                "(--use_llm disabled). Set it in .env to enable.",
                file=sys.stderr,
            )
            use_llm = False
        convert.run(
            pdfs_dir=args.pdfs,
            out_dir=args.out,
            mode=args.mode,
            force_ocr=args.force_ocr,
            ocr_inline_math=args.ocr_inline_math,
            highres_dpi=args.highres_dpi,
            use_llm=use_llm,
            redo_inline_math=args.redo_inline_math,
            model=args.model,
            api_key=api_key,
            workspace_dir=str(config.source.parent if config.source else Path.cwd()),
        )
    elif args.command == "card":
        from . import card

        if not api_key:
            sys.exit(
                "error: OPENROUTER_API_KEY not set (required for `card`). Add it to .env."
            )
        card.run(
            out_dir=args.out,
            model=args.model,
            base_url=OPENROUTER_BASE_URL,
            api_key=api_key,
            force=args.force,
            prompt_path=(
                args.prompt
                if hasattr(args, "prompt")
                else None
                if hasattr(args, "context")
                else config.card.prompt
            ),
            context_path=(
                args.context
                if hasattr(args, "context")
                else None
                if hasattr(args, "prompt")
                else config.card.context
            ),
        )
    elif args.command == "results":
        from . import results

        results.run(out_dir=args.out, force=args.force)
    elif args.command == "sync":
        from . import sync

        sync.run(
            config,
            dry_run=args.dry_run,
            refresh_changed=args.refresh_changed,
            generate_cards=not args.no_card,
            harvest_results=not args.no_results,
            api_key=api_key,
            card_base_url=OPENROUTER_BASE_URL,
        )
    elif args.command in {"index", "search", "list"}:
        from . import library

        workspace = config.source.parent if config.source else Path.cwd()
        catalog_path = Path(config.paths.catalog)
        if args.command == "index":
            entries = library.rebuild(
                workspace,
                Path(config.paths.out),
                catalog_path,
                preferred_model=config.card.model,
            )
            print(f"Indexed {len(entries)} papers -> {catalog_path.resolve()}")
            return
        try:
            entries = library.load(catalog_path)
        except ValueError as exc:
            raise SystemExit(
                f"error: {exc}; run 'paper-extract index' or "
                "'paper-extract sync' on the catalog writer"
            ) from exc
        if args.command == "search":
            try:
                matches = library.search(entries, args.query, field=args.field)
            except ValueError as exc:
                raise SystemExit(f"error: {exc}") from exc
            output = (
                library.render_json(matches, workspace)
                if args.json
                else library.render_human(matches, workspace)
            )
            print(output, end="")
        else:
            output = (
                library.render_jsonl(entries, workspace)
                if args.format == "jsonl"
                else library.render_tsv(entries, workspace)
                if args.format == "tsv"
                else library.render_list_human(entries, workspace)
            )
            print(output, end="")
