"""results: converted paper markdown -> a flat curation folder of figures and tables.

Harvests every figure image and table block out of `<out>/<stem>/<stem>.md` into
`<out>/<stem>/results/`, pairing each item with its nearest caption line. The folder
is meant to be pruned by hand: delete whatever is not a counted result (schematics,
architecture diagrams, appendix-only material), and what remains is the paper's
result set.

Marker's paginated markdown is the only input, so parsing is `re` over lines:

  page delimiters   `{13}------------------------------------------------`
  figures           `![](_page_13_Figure_0.jpeg)`
  tables            runs of `|`-delimited rows, or an HTML `<table>` block

Captions are matched by kind within a 20-line window. Papers disagree on whether a
caption sits above or below its item, so the direction is not assumed: each kind is
matched both ways and the pass that explains more of the paper wins. Figures may share
one caption, since a multi-panel figure is emitted as several images; those files carry
the number with a `-1`/`-2` suffix. An item whose caption cannot be found falls back to
a positional name (`figure-p07-1.jpeg`), which is also what publisher logos and OCR
debris end up with — all of it noise to delete when pruning the folder.

The reverse case — a caption with no item — is the one failure the conversion cannot
report on itself: when marker's layout pass misses a table, its caption survives in the
markdown but the table does not, and the harvest silently comes up one result short.
Every such orphan caption is listed in `INDEX.md` and warned about on the console, as is
any LLM cleanup call marker discarded.
"""

import json
import re
import shutil
import tempfile
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

from .catalog import load_state, record_artifacts, state_path

PAGE_RE = re.compile(r"^\{(\d+)\}-{4,}\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
# Marker 2.0 prefixes a block with the empty anchor spans of the PDF link targets that
# land on it — `<span id="page-8-1"></span>*Table 1: …*`, sometimes several in a row.
# They carry no content, so both patterns step over them; 1.10 emitted none and is
# unaffected.
ANCHOR_RE = re.compile(r"<span[^>]*></span>")
ANCHOR = rf"(?:{ANCHOR_RE.pattern})*"
IMAGE_RE = re.compile(rf"^\s*{ANCHOR}\s*!\[[^\]]*\]\(([^)]+)\)\s*$")
# Anchored at the line start and requiring punctuation right after the number, so
# "Figure 2 summarizes …" in prose is not mistaken for a caption. The emphasis classes
# absorb marker's bold, which wraps captions inconsistently: `**Table 1**: …`,
# `**Table 1: …**`, `**Table A3.** …`, `**Table** A1: …`.
CAPTION_RE = re.compile(
    rf"^[\s*_#>]*{ANCHOR}[\s*_]*(fig(?:ure)?\.?|table)[\s*_]*([A-Za-z]?\d+[a-z]?)[\s*_]*[.:]",
    re.IGNORECASE,
)
CAPTION_WINDOW = 20  # lines either side of an item to look for its caption
MERGE_GAP_LINES = 3  # non-blank lines a table may be split across and still rejoin
INDEX_CAPTION_CHARS = 140
IMAGE_SUFFIXES = {".gif", ".jpeg", ".jpg", ".png", ".webp"}


@dataclass
class Caption:
    line: int
    kind: str  # "figure" | "table"
    label: str  # normalized paper numbering, e.g. "03", "A01", "02a"
    text: str


@dataclass
class Item:
    kind: str  # "figure" | "table"
    line: int  # first line: the image ref, or the table's first row
    end: int  # last line (== line for figures)
    page: int
    caption: Caption | None = None
    image: Path | None = None  # figures: the source image file
    body: str = ""  # tables: the block verbatim
    name: str = ""  # assigned filename stem, e.g. "figure-03"


@dataclass
class LlmUsage:
    requests: int
    errors: int


@dataclass
class Harvest:
    """One paper's outcome: the files written, plus what the conversion may have lost."""

    count: int
    status: str
    orphans: list[Caption] = field(default_factory=list)
    llm: LlmUsage | None = None  # None when marker recorded no LLM metadata


def _normalize_label(label: str) -> str:
    """`3` -> `03`, `A1` -> `A01`, `2a` -> `02a` — so filenames sort in paper order."""
    match = re.fullmatch(r"([A-Za-z]*)(\d+)([a-z]?)", label)
    if not match:
        return label
    prefix, digits, suffix = match.groups()
    return f"{prefix.upper()}{int(digits):02d}{suffix}"


def _is_pipe_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.count("|") >= 2


def _page_of(lines: list[str]) -> list[int]:
    """Marker page id in effect at each line (matches the `_page_N_` image names)."""
    pages, current = [], 0
    for line in lines:
        match = PAGE_RE.match(line)
        if match:
            current = int(match.group(1))
        pages.append(current)
    return pages


def _fenced(lines: list[str]) -> set[int]:
    """Line indices inside fenced code blocks — papers quote prompts and logs that hold
    pipe rows and caption-shaped lines, and none of it is a result."""
    inside, fenced = False, set()
    for i, line in enumerate(lines):
        if FENCE_RE.match(line):
            inside = not inside
            fenced.add(i)
        elif inside:
            fenced.add(i)
    return fenced


def _find_captions(lines: list[str], fenced: set[int]) -> list[Caption]:
    captions = []
    for i, line in enumerate(lines):
        match = CAPTION_RE.match(line)
        if not match or i in fenced:
            continue
        kind = "figure" if match.group(1).lower().startswith("fig") else "table"
        # The anchors are dropped rather than stepped over here: this text is written
        # into the caption files and INDEX rows that a reader actually reads.
        text = ANCHOR_RE.sub("", line).strip()
        captions.append(Caption(i, kind, _normalize_label(match.group(2)), text))
    return captions


def _table_blocks(lines: list[str], fenced: set[int]) -> list[tuple[int, int]]:
    """(start, end) inclusive line ranges of every table block, page-splits merged."""
    blocks: list[tuple[int, int]] = []

    i = 0
    while i < len(lines):
        if i in fenced:
            i += 1
            continue
        if _is_pipe_row(lines[i]):
            start = i
            while i < len(lines) and _is_pipe_row(lines[i]):
                i += 1
            if i - start >= 2:  # a lone pipe row is not a table
                blocks.append((start, i - 1))
            continue
        if "<table" in lines[i]:
            start = i
            while i < len(lines) and "</table>" not in lines[i]:
                i += 1
            blocks.append((start, min(i, len(lines) - 1)))
        i += 1

    # Marker splits one table into several blocks wherever a page delimiter or a panel
    # heading interrupts the rows. Rejoin the pieces, but only those that are pieces:
    # two unrelated tables are often separated by nothing but a blank line, so the gap
    # alone cannot decide it — the header row has to agree as well.
    merged: list[tuple[int, int]] = []
    for start, end in blocks:
        if merged and _is_continuation(lines, merged[-1], (start, end)):
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _is_separator_row(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and "-" in stripped and set(stripped) <= set("|-: ")


def _header_row(lines: list[str], block: tuple[int, int]) -> tuple[str, ...] | None:
    """A block's header cells, or None when it carries no header of its own.

    Marker repeats the header when a table continues onto the next page, so a repeated
    header marks a continuation just as reliably as a missing one. Cells are compared
    stripped, because column padding is recomputed per block and so never matches.
    """
    start, end = block
    if start + 1 <= end and _is_separator_row(lines[start + 1]):
        return tuple(
            cell.strip() for cell in lines[start].strip().strip("|").split("|")
        )
    return None


def _is_continuation(
    lines: list[str], previous: tuple[int, int], block: tuple[int, int]
) -> bool:
    """Whether `block` continues `previous` rather than starting a new table."""
    if any("<table" in lines[start] for start in (previous[0], block[0])):
        return False  # an HTML table is self-delimiting and never a split piece
    text = 0
    for line in lines[previous[1] + 1 : block[0]]:
        if not line.strip() or PAGE_RE.match(line):
            continue
        if CAPTION_RE.match(line) or IMAGE_RE.match(line):
            return False
        text += 1
    if text > MERGE_GAP_LINES:
        return False
    header = _header_row(lines, block)
    return header is None or header == _header_row(lines, previous)


def _nearest_caption(
    by_line: dict[int, Caption], item: Item, first: str, bounds: tuple[int, int]
) -> Caption | None:
    """Nearest same-kind caption to `item`, trying direction `first` ("up"/"down").

    A caption below a multi-row table sits below its *last* row, so each direction
    searches out from the corresponding end of the item. `bounds` are exclusive line
    limits (the neighbouring items of the same kind) so an uncaptioned item cannot
    reach past a sibling and steal its caption.
    """
    low, high = bounds
    for direction in (first, "up" if first == "down" else "down"):
        window = (
            range(item.line - 1, max(item.line - CAPTION_WINDOW, low), -1)
            if direction == "up"
            else range(item.end + 1, min(item.end + CAPTION_WINDOW, high) + 1)
        )
        for line in window:
            if line in by_line:
                return by_line[line]
    return None


def _caption_items(
    items: list[Item], captions: list[Caption], bounds: list[tuple[int, int]]
) -> None:
    """Caption every item of one kind, using whichever placement the paper actually uses.

    Journals disagree on whether a caption sits above or below its item, and marker
    preserves whatever the paper does. Rather than assume, run the match both ways and
    keep the pass that explains more of the paper: the one leaving the fewest captions
    claimed by nobody and the fewest items with no caption.
    """
    if not items:
        return
    by_line = {caption.line: caption for caption in captions}

    best: list[Caption | None] = []
    best_cost = None
    for first in ("down", "up"):
        matched = [
            _nearest_caption(by_line, item, first, bound)
            for item, bound in zip(items, bounds)
        ]
        claimed = {caption.line for caption in matched if caption}
        cost = (len(by_line) - len(claimed)) + sum(
            1 for caption in matched if caption is None
        )
        if best_cost is None or cost < best_cost:
            best, best_cost = matched, cost

    for item, caption in zip(items, best):
        item.caption = caption


def _is_image_file(path: Path) -> bool:
    if path.suffix.casefold() not in IMAGE_SUFFIXES:
        return False
    try:
        with path.open("rb") as image:
            signature = image.read(12)
    except OSError:
        return False
    return (
        signature.startswith(b"\x89PNG\r\n\x1a\n")
        or signature.startswith(b"\xff\xd8\xff")
        or signature.startswith((b"GIF87a", b"GIF89a"))
        or (signature.startswith(b"RIFF") and signature[8:12] == b"WEBP")
    )


def collect_items(
    markdown: str,
    paper_dir: Path,
    *,
    allowed_images: Collection[Path] | None = None,
) -> tuple[list[Item], list[Caption]]:
    """Every figure and table in a converted paper, in document order, with captions.

    Returns the items and the orphan captions — those left claimed by no item, each one
    a result the markdown announces but does not contain.
    """
    lines = markdown.splitlines()
    pages = _page_of(lines)
    fenced = _fenced(lines)
    captions = _find_captions(lines, fenced)
    allowed = (
        {path.resolve() for path in allowed_images}
        if allowed_images is not None
        else None
    )

    figures = []
    paper_root = paper_dir.resolve()
    for line_number, line in enumerate(lines):
        match = IMAGE_RE.match(line)
        if match is None or line_number in fenced:
            continue
        try:
            image = (paper_dir / match.group(1)).resolve(strict=True)
        except OSError:
            continue
        if (
            not image.is_relative_to(paper_root)
            or not _is_image_file(image)
            or (allowed is not None and image not in allowed)
        ):
            continue
        figures.append(
            Item(
                kind="figure",
                line=line_number,
                end=line_number,
                page=pages[line_number],
                image=image,
            )
        )
    # Bounded by the previous image but open below: a multi-panel figure is emitted as
    # several images that share one caption underneath, so the search must cross siblings.
    figure_bounds = [
        (figures[n - 1].end if n else -1, len(lines)) for n in range(len(figures))
    ]

    tables = [
        Item(
            kind="table",
            line=start,
            end=end,
            page=pages[start],
            body="\n".join(lines[start : end + 1]).strip(),
        )
        for start, end in _table_blocks(lines, fenced)
    ]
    table_bounds = [
        (
            tables[n - 1].end if n else -1,
            (tables[n + 1].line if n + 1 < len(tables) else len(lines)) - 1,
        )
        for n in range(len(tables))
    ]

    for kind, of_kind, bounds in (
        ("figure", figures, figure_bounds),
        ("table", tables, table_bounds),
    ):
        _caption_items(of_kind, [c for c in captions if c.kind == kind], bounds)

    items = sorted(figures + tables, key=lambda item: item.line)
    _assign_names(items)
    claimed = {item.caption.line for item in items if item.caption}
    return items, [caption for caption in captions if caption.line not in claimed]


def _assign_names(items: list[Item]) -> None:
    """Name by the paper's own numbering, falling back to position on the page."""
    shared: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        if item.caption:
            shared.setdefault((item.kind, item.caption.label), []).append(item)

    for (kind, label), group in shared.items():
        for n, item in enumerate(group, start=1):
            # Multi-panel figures share one caption; keep both, distinguished by order.
            suffix = f"-{n}" if len(group) > 1 else ""
            item.name = f"{kind}-{label}{suffix}"

    on_page: dict[tuple[str, int], int] = {}
    for item in items:
        if item.name:
            continue
        key = (item.kind, item.page)
        on_page[key] = on_page.get(key, 0) + 1
        item.name = f"{item.kind}-p{item.page:02d}-{on_page[key]}"


def _index_cell(text: str) -> str:
    cell = " ".join(text.split()).replace("|", r"\|")
    return (
        cell[: INDEX_CAPTION_CHARS - 1] + "…"
        if len(cell) > INDEX_CAPTION_CHARS
        else cell
    )


def _orphan_note(caption: Caption) -> str:
    """The one-line explanation of a caption that matched no harvested item."""
    return (
        f"{caption.kind} {caption.label} (line {caption.line + 1}): no {caption.kind} "
        f"block was harvested near this caption — the conversion likely missed it"
    )


def _coverage_lines(orphans: list[Caption], llm: LlmUsage | None) -> list[str]:
    lines = ["## Coverage", ""]
    if orphans:
        lines.append(
            "These captions matched no harvested item. Check each against the PDF: a "
            "real result missing here shrinks the paper's counted result set, so the "
            "paper needs reconverting rather than curating."
        )
        lines.append("")
        lines += [f"- {_orphan_note(caption)}" for caption in orphans]
    else:
        lines.append(
            "Every figure/table caption in the markdown matched a harvested item."
        )
    if llm:
        lines.append("")
        lines.append(
            f"LLM cleanup: {llm.requests} requests, {llm.errors} failed — failed calls "
            "keep marker's uncorrected block."
        )
    return lines


def _write_index(
    results_dir: Path,
    stem: str,
    items: list[Item],
    orphans: list[Caption],
    llm: LlmUsage | None,
) -> None:
    figures = sum(1 for item in items if item.kind == "figure")
    lines = [
        f"# Results index — {stem}",
        "",
        f"{len(items)} items harvested from `{stem}.md` "
        f"({figures} figures, {len(items) - figures} tables).",
        "",
        "Curate by deletion: remove every item that is not a counted result — "
        "schematics, architecture diagrams, teaser figures, appendix-only material. "
        "What remains is the set of results a reproduction is judged against, so the "
        "item count after curation is the paper's total result count.",
        "",
        "The Source column is the item's origin in marker's output. Images marked "
        "`_Picture_` rather than `_Figure_` are usually publisher logos or badges "
        "rather than results.",
        "",
        "Rerunning `paper-extract results` skips a paper that already has this folder; "
        "`--force` rebuilds it and discards the curation.",
        "",
        "| Item | Page | Source | Caption |",
        "|---|---|---|---|",
    ]
    for item in items:
        if item.kind == "figure":
            assert item.image is not None
            suffix = item.image.suffix
            source = item.image.name
        else:
            suffix = ".md"
            source = f"line {item.line + 1}"
        caption = (
            _index_cell(item.caption.text) if item.caption else "_(no caption found)_"
        )
        lines.append(
            f"| `{item.name}{suffix}` | {item.page} | `{source}` | {caption} |"
        )
    lines.append("")
    lines += _coverage_lines(orphans, llm)
    lines.append("")
    (results_dir / "INDEX.md").write_text("\n".join(lines), encoding="utf-8")


def _llm_usage(paper_dir: Path, slug: str) -> LlmUsage | None:
    """marker's own tally of LLM cleanup calls, or None when it recorded none.

    A discarded response is not an error marker raises: it keeps the uncorrected block
    and notes the failure in the metadata sidecar. Which fields that sidecar carries is
    marker's business and has changed across versions, so anything unexpected here means
    the check simply has nothing to report.
    """
    meta_path = paper_dir / f"{slug}_meta.json"
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pages = meta.get("page_stats") if isinstance(meta, dict) else None
    stats = [
        page.get("block_metadata") or {}
        for page in pages or []
        if isinstance(page, dict)
    ]
    if not any("llm_request_count" in stat for stat in stats):
        return None
    return LlmUsage(
        requests=sum(stat.get("llm_request_count", 0) for stat in stats),
        errors=sum(stat.get("llm_error_count", 0) for stat in stats),
    )


def harvest_one(
    paper_dir: Path,
    slug: str,
    force: bool,
    *,
    allowed_images: Collection[Path] | None = None,
) -> Harvest:
    """Write one results directory using an explicit paper identity."""
    markdown_path = paper_dir / f"{slug}.md"
    if not markdown_path.exists():
        return Harvest(0, "no markdown")

    results_dir = paper_dir / "results"
    backup = paper_dir / ".paper-extract-results-backup"
    paper_state = state_path(paper_dir, slug)
    if backup.exists():
        if results_dir.exists():
            record_artifacts(paper_dir, slug)
            shutil.rmtree(backup)
        else:
            committed_empty = (
                paper_state.is_file() and not load_state(paper_state).artifacts.results
            )
            if committed_empty:
                shutil.rmtree(backup)
            else:
                backup.replace(results_dir)
                raise RuntimeError(
                    "restored interrupted results rebuild; rerun the operation"
                )
    if results_dir.exists() and not force:
        record_artifacts(paper_dir, slug)
        return Harvest(0, "skipped")

    if allowed_images is None and paper_state.is_file():
        state = load_state(paper_state)
        allowed_images = tuple(paper_dir / image for image in state.artifacts.images)
    items, orphans = collect_items(
        markdown_path.read_text(encoding="utf-8"),
        paper_dir,
        allowed_images=allowed_images,
    )
    llm = _llm_usage(paper_dir, slug)
    if not items:
        if results_dir.exists() and force:
            results_dir.replace(backup)
            try:
                record_artifacts(paper_dir, slug)
            except BaseException:
                backup.replace(results_dir)
                raise
            try:
                shutil.rmtree(backup)
            except OSError:
                pass
        else:
            record_artifacts(paper_dir, slug)
        return Harvest(0, "no items", orphans, llm)

    staging = Path(tempfile.mkdtemp(dir=paper_dir, prefix=".paper-extract-results-"))
    try:
        for item in items:
            if item.kind == "figure":
                assert item.image is not None
                shutil.copy2(item.image, staging / f"{item.name}{item.image.suffix}")
                if item.caption:
                    (staging / f"{item.name}.caption.md").write_text(
                        item.caption.text + "\n", encoding="utf-8"
                    )
            else:
                caption = f"{item.caption.text}\n\n" if item.caption else ""
                (staging / f"{item.name}.md").write_text(
                    f"{caption}{item.body}\n", encoding="utf-8"
                )
        _write_index(staging, slug, items, orphans, llm)

        if results_dir.exists():
            if backup.exists():
                raise OSError("results backup already exists")
            results_dir.replace(backup)
        try:
            staging.replace(results_dir)
        except OSError:
            if backup.exists():
                backup.replace(results_dir)
            raise
        try:
            record_artifacts(paper_dir, slug)
        except BaseException:
            shutil.rmtree(results_dir)
            if backup.exists():
                backup.replace(results_dir)
            raise
        if backup.exists():
            try:
                shutil.rmtree(backup)
            except OSError:
                pass
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return Harvest(len(items), "harvested", orphans, llm)


def harvest(paper_dir: Path, force: bool) -> Harvest:
    """Write `<paper_dir>/results/`, and report what the conversion may have lost."""
    return harvest_one(paper_dir, paper_dir.name, force)


def run(out_dir: str, force: bool) -> None:
    console = Console()
    out_path = Path(out_dir)

    if not out_path.is_dir():
        console.print(f"[yellow]No converted papers found in[/] {out_path.resolve()}")
        return

    papers = sorted(
        path
        for path in out_path.iterdir()
        if path.is_dir() and not path.name.startswith(".paper-extract-")
    )
    if not papers:
        console.print(f"[yellow]No converted papers found in[/] {out_path.resolve()}")
        return

    harvested = skipped = empty = 0
    total_items = coverage_warnings = 0

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Harvesting", total=len(papers))
        for paper in papers:
            progress.update(task, description=f"[cyan]{paper.name[:48]}[/]")
            try:
                result = harvest(paper, force)
            except Exception as exc:  # noqa: BLE001 - one paper must not abort the batch
                console.print(f"[red]FAILED[/] {paper.name}: {exc}")
                progress.advance(task)
                continue
            if result.status == "harvested":
                harvested += 1
                total_items += result.count
            elif result.status == "skipped":
                skipped += 1
            else:
                empty += 1
                console.print(f"[yellow]{result.status}[/] {paper.name}")
            coverage_warnings += len(result.orphans)
            for caption in result.orphans:
                console.print(f"[yellow]{paper.name}: {_orphan_note(caption)}[/]")
            if result.llm and result.llm.errors:
                console.print(
                    f"[red]{paper.name}: {result.llm.errors} of {result.llm.requests} LLM "
                    "cleanup calls failed — those blocks keep marker's uncorrected text[/]"
                )
            progress.advance(task)

    console.print(
        f"\n[bold]Done.[/] harvested={harvested} skipped={skipped} empty={empty} "
        f"| items={total_items} coverage warnings={coverage_warnings} -> {out_path.resolve()}"
    )
    if harvested:
        console.print(
            "[dim]Next: open each results/ folder and delete the items that are not "
            "counted results.[/dim]"
        )
