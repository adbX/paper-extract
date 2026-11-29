"""paper-extract: turn a folder of scientific-paper PDFs into a markdown+figures
library with per-paper idea digests ("cards").

Twelve subcommands:
  convert            PDFs -> markdown+figures via marker (LLM cleanup on by default)
  card               per-paper markdown -> a compressed structured digest via an LLM
  results            per-paper markdown -> a flat results/ folder of figures and tables
  sync               reconcile configured sources and run missing pipeline stages
  status             inspect one accepted remote batch without mutation
  worker             accept, inspect, acknowledge, and execute durable remote batches
  select-attachment  persist one validated primary Zotero PDF choice
  migration-check    verify legacy bundles for portable-manifest adoption
  migration-adopt    adopt one verified legacy bundle into a portable manifest
  index              rebuild the deterministic local paper catalog
  search             query catalog bibliographic metadata
  list               emit all catalog records
"""

import argparse
import json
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
        "--yes",
        action="store_true",
        help="Approve the exact processing batch without an interactive prompt.",
    )
    synchronization.add_argument(
        "--execution",
        choices=("local", "remote"),
        help="Override the configured execution mode for this invocation.",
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
    synchronization.add_argument(
        "--source-id",
        action="append",
        default=[],
        metavar="ID",
        help="Restrict this invocation to an exact canonical source identity; repeatable.",
    )
    synchronization.add_argument(
        "--fetch-only",
        action="store_true",
        help="Collect ready remote bundles without source discovery or paid work.",
    )
    synchronization.add_argument(
        "--wait",
        action="store_true",
        help="After remote acceptance, follow and collect this batch until terminal.",
    )
    synchronization.add_argument(
        "--batch",
        help="Restrict fetch-only collection to one accepted batch identifier.",
    )
    worker_command = sub.add_parser(
        "worker",
        help="Operate a durable remote-worker workspace without Zotero.",
    )
    worker_subcommands = worker_command.add_subparsers(
        dest="worker_command", required=True
    )
    accept = worker_subcommands.add_parser(
        "accept", help="Verify and durably accept one complete staged batch."
    )
    accept.add_argument("--workspace", required=True, help="Worker workspace.")
    accept.add_argument("--batch-dir", required=True, help="Complete staged batch.")
    run_worker = worker_subcommands.add_parser(
        "run", help="Process accepted jobs with one persistent worker."
    )
    run_worker.add_argument("--workspace", required=True, help="Worker workspace.")
    run_worker.add_argument(
        "--once",
        action="store_true",
        help="Drain currently queued jobs and exit instead of waiting for more.",
    )
    run_worker.add_argument(
        "--poll-seconds",
        type=_positive_float,
        default=2.0,
        help="Idle polling interval for persistent operation (default: 2).",
    )
    replay = worker_subcommands.add_parser(
        "revalidate-card", help="Validate a failed job's saved card without model calls."
    )
    replay.add_argument("--workspace", required=True, help="Worker workspace.")
    replay.add_argument("--job", required=True, help="Exact failed job identifier.")
    inspect = worker_subcommands.add_parser(
        "inspect", help="Read accepted batch and job state without mutation."
    )
    inspect.add_argument("--workspace", required=True, help="Worker workspace.")
    inspect.add_argument("--batch", help="Restrict output to one batch identifier.")
    inspect.add_argument(
        "--json", action="store_true", help="Emit compact machine-readable JSON."
    )
    acknowledge = worker_subcommands.add_parser(
        "acknowledge",
        help="Record a coordinator delivery receipt from standard input.",
    )
    acknowledge.add_argument("--workspace", required=True, help="Worker workspace.")
    status = sub.add_parser(
        "status", help="Read one accepted remote batch without source discovery."
    )
    status.add_argument("--batch", required=True, help="Accepted batch identifier.")
    status.add_argument(
        "--json", action="store_true", help="Emit compact machine-readable JSON."
    )
    selection = sub.add_parser(
        "select-attachment",
        help="Persist one validated primary PDF choice for a Zotero item.",
    )
    selection.add_argument("item_key", help="Parent Zotero item key.")
    selection.add_argument("attachment_key", help="Selected child PDF attachment key.")
    migration = sub.add_parser(
        "migration-check",
        help="Verify legacy bundles for portable-manifest adoption without writing.",
    )
    migration.add_argument(
        "--paper",
        metavar="SLUG",
        help="Check one legacy paper directory instead of every unmigrated bundle.",
    )
    adoption = sub.add_parser(
        "migration-adopt",
        help="Adopt one verified legacy bundle into a portable manifest.",
    )
    adoption.add_argument(
        "--paper",
        required=True,
        metavar="SLUG",
        help="Reassess and adopt this legacy paper directory.",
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


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def _config_argument(argv: list[str]) -> str | None:
    parser = argparse.ArgumentParser(prog="paper-extract", add_help=False)
    parser.add_argument("--config")
    return parser.parse_known_args(argv)[0].config


def _command_argument(argv: list[str]) -> str | None:
    parser = argparse.ArgumentParser(prog="paper-extract", add_help=False)
    parser.add_argument("--config")
    parser.add_argument("command", nargs="?")
    return parser.parse_known_args(argv)[0].command


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    cli_config = _config_argument(argv)
    command = _command_argument(argv)
    selected_config = (
        cli_config
        if cli_config is not None
        else None
        if command == "worker"
        else os.environ.get("PAPER_EXTRACT_CONFIG")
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
        from . import coordinator, sync

        execution = args.execution or config.execution.mode
        if execution == "remote":
            if config.execution.remote is None:
                raise SystemExit(
                    "error: remote execution requires an [execution.remote] configuration"
                )
            remote = coordinator.SSHRemote(
                config.execution.remote.ssh_host,
                config.execution.remote.workspace,
                config.execution.remote.executable,
                config.execution.remote.rsync_path,
            )
            sync.run_remote(
                config,
                remote=remote,
                dry_run=args.dry_run,
                fetch_only=args.fetch_only,
                batch_id=args.batch,
                wait=args.wait,
                refresh_changed=args.refresh_changed,
                generate_cards=not args.no_card,
                harvest_results=not args.no_results,
                yes=args.yes,
                source_ids=tuple(args.source_id),
            )
        else:
            if args.fetch_only or args.wait or args.batch is not None:
                raise SystemExit(
                    "error: --fetch-only, --wait, and --batch require remote execution"
                )
            sync.run(
                config,
                dry_run=args.dry_run,
                refresh_changed=args.refresh_changed,
                generate_cards=not args.no_card,
                harvest_results=not args.no_results,
                api_key=api_key,
                card_base_url=OPENROUTER_BASE_URL,
                yes=args.yes,
                source_ids=tuple(args.source_id),
            )
    elif args.command == "worker":
        from . import remote_worker

        workspace = Path(args.workspace).expanduser().absolute()
        try:
            if args.worker_command == "accept":
                acceptance_receipt = remote_worker.accept_batch(
                    workspace, Path(args.batch_dir).expanduser().absolute()
                )
                print(
                    json.dumps(
                        remote_worker.receipt_dict(acceptance_receipt),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
            elif args.worker_command == "revalidate-card":
                remote_worker.revalidate_card(workspace, args.job)
                print(f"Revalidated saved card for {args.job}.")
            elif args.worker_command == "acknowledge":
                from .delivery import delivery_bytes

                delivery_receipt = remote_worker.acknowledge_delivery(
                    workspace, sys.stdin.buffer.read()
                )
                sys.stdout.buffer.write(delivery_bytes(delivery_receipt))
            elif args.worker_command == "inspect":
                status = remote_worker.inspect_workspace(workspace, args.batch)
                if args.json:
                    print(
                        json.dumps(
                            status,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
                else:
                    batches = status["batches"]
                    if not isinstance(batches, list):
                        raise ValueError("worker status batches are invalid")
                    for batch in batches:
                        if not isinstance(batch, dict) or not isinstance(
                            batch.get("counts"), dict
                        ):
                            raise ValueError("worker batch status is invalid")
                        counts = " ".join(
                            f"{state}={count}"
                            for state, count in batch["counts"].items()
                            if count
                        )
                        print(f"{batch.get('batch_id')} {counts or 'empty'}")
            elif args.worker_command == "run":
                summary = remote_worker.run_worker(
                    workspace,
                    api_key=api_key,
                    card_base_url=OPENROUTER_BASE_URL,
                    stop_when_idle=args.once,
                    poll_seconds=args.poll_seconds,
                )
                if args.once:
                    print(
                        json.dumps(
                            {
                                "failed": summary.failed,
                                "incomplete": summary.incomplete,
                                "processed": summary.processed,
                                "ready": summary.ready,
                                "uncertain": summary.uncertain,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise SystemExit(f"error: {exc}") from exc
    elif args.command == "status":
        from . import coordinator

        if config.execution.remote is None:
            raise SystemExit(
                "error: status requires an [execution.remote] configuration"
            )
        remote = coordinator.SSHRemote(
            config.execution.remote.ssh_host,
            config.execution.remote.workspace,
            config.execution.remote.executable,
            config.execution.remote.rsync_path,
        )
        try:
            batch = coordinator.inspect_batch(remote, args.batch)
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            raise SystemExit(f"error: {exc}") from exc
        if args.json:
            print(
                json.dumps(
                    batch,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        else:
            status_counts = batch.get("counts")
            if not isinstance(status_counts, dict):
                raise SystemExit("error: worker batch status is invalid")
            summary = " ".join(
                f"{state}={count}" for state, count in status_counts.items() if count
            )
            delivered = batch.get("delivered_count", 0)
            print(f"{batch.get('batch_id')} {summary or 'empty'} delivered={delivered}")
    elif args.command == "select-attachment":
        from . import sync

        sync.select_attachment(config, args.item_key, args.attachment_key)
    elif args.command == "migration-check":
        from . import migration

        migration.run(config, slug=args.paper)
    elif args.command == "migration-adopt":
        from . import migration

        migration.adopt(config, slug=args.paper)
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
