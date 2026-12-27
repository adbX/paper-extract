"""Generate one structured digest for each converted paper."""

from __future__ import annotations
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse
import yaml
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

from .catalog import Bibliography, atomic_write
from .manifest import (
    PaperManifest,
    load_manifest,
    manifest_path,
    record_card_artifact,
)

PROMPT_PATH = Path(__file__).with_name("prompts") / "card.md"
CARD_MAX_TOKENS = 8192
CARD_MAX_RETRIES = 0
CONTEXT_SENTINEL = "<!-- PAPER_EXTRACT_RESEARCH_CONTEXT -->"
NO_CONTEXT = 'No research context was provided. In "Reusable for My Research", write `Not applicable`.'

CARD_FIELDS = frozenset(
    {
        "title",
        "authors",
        "year",
        "venue",
        "doi",
        "citation-key",
        "zotero-key",
        "zotero-uri",
        "paper",
        "code",
        "tags",
    }
)
ANALYSIS_TAGS = frozenset(
    {
        "agents",
        "benchmark",
        "code-generation",
        "dataset",
        "evaluation",
        "fine-tuning",
        "prompting",
        "rag",
        "reasoning",
        "reproducibility",
        "survey",
        "theory",
        "tools",
    }
)
BODY_SECTIONS = (
    "TL;DR",
    "Key Ideas",
    "Method",
    "Prompting Methods",
    "Agentic Architecture",
    "Experiment Design",
    "Key Numbers",
    "Limitations & Failure Modes",
    "Reusable for My Research",
    "Terminology",
)
ANCHORED_SECTIONS = frozenset(BODY_SECTIONS[1:8])
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
SOURCE_PAGE = r"p\. [1-9]\d*(?:[–-][1-9]\d*)?"
SOURCE_CITATION = (
    rf'"[^"\n]+" \({SOURCE_PAGE}(?:, {SOURCE_PAGE})*(?:, footnote [1-9]\d*)?\)'
)
SOURCE_RE = re.compile(rf"Source: {SOURCE_CITATION}(?:; {SOURCE_CITATION})*")
PLACEHOLDER_RE = re.compile(
    r"<(?:paper title|first author|author|four-digit integer|venue|doi|citation"
    r"|zotero|paper-stem|https|3[–-]6|title|3[–-]5|1[–-]3|exhaustively"
    r"|header|pipeline|techniques|tools|headline|stated|2[–-]5|term|one line)"
    r"[^>\n]*>",
    re.IGNORECASE,
)
TEMPLATE_ELLIPSIS_RE = re.compile(
    r"(?m)^(?:-\s+\*\*KI-\d+\*\*:\s*…|\|[^|\n]*…[^|\n]*\|)\s*$"
)
TAG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True, slots=True)
class CardCompletion:
    title: str
    authors: tuple[str, ...]
    year: int
    venue: str
    doi: str | None
    citation_key: str | None
    zotero_key: str | None
    zotero_uri: str | None
    paper: str
    code: str
    tags: tuple[str, ...]
    sections: tuple[tuple[str, str], ...]


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found an unhashable key",
                key_node.start_mark,
            ) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _text_field(
    metadata: dict[str, object], key: str, *, optional: bool = False
) -> str | None:
    value = metadata.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"card frontmatter {key!r} must be a nonempty string")
    return value.strip()


def _parse_sections(body: str) -> tuple[tuple[str, str], ...]:
    headings = list(HEADING_RE.finditer(body))
    if not headings or headings[0].start() != 0:
        raise ValueError("card body must start with one H1 title")
    expected = ((1, None), *((2, section) for section in BODY_SECTIONS))
    actual = tuple((len(match.group(1)), match.group(2).strip()) for match in headings)
    if len(actual) != len(expected) or any(
        level != expected_level
        or (expected_title is not None and title != expected_title)
        for (level, title), (expected_level, expected_title) in zip(actual, expected)
    ):
        raise ValueError("card body headings are missing, duplicated, or out of order")

    sections = []
    for index, section in enumerate(BODY_SECTIONS, start=1):
        start = headings[index].end()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
        content = "\n".join(
            line.rstrip() for line in body[start:end].strip().splitlines()
        ).strip()
        if not content:
            raise ValueError(f"card body section {section!r} must not be empty")
        if section in ANCHORED_SECTIONS:
            source = content.splitlines()[-1]
            if SOURCE_RE.fullmatch(source) is None:
                raise ValueError(
                    f"card body section {section!r} needs a nonempty final source anchor"
                )
        sections.append((section, content))
    return tuple(sections)


def parse_completion(content: str) -> CardCompletion:
    """Parse and validate one complete model response without trusting its metadata."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        raise ValueError("card completion must start with an exact frontmatter fence")
    closing = normalized.find("\n---\n", 4)
    if closing < 0:
        raise ValueError("card completion is missing its closing frontmatter fence")
    frontmatter = normalized[4:closing]
    body = normalized[closing + len("\n---\n") :]
    if not body.startswith("\n"):
        raise ValueError("card completion needs one blank line after frontmatter")
    body = body[1:]
    if PLACEHOLDER_RE.search(normalized) or TEMPLATE_ELLIPSIS_RE.search(normalized):
        raise ValueError("card completion contains prompt placeholder text")

    try:
        document = yaml.compose(frontmatter, Loader=_UniqueKeyLoader)
        loaded = yaml.load(frontmatter, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"card frontmatter is invalid YAML: {exc}") from exc
    if not isinstance(document, yaml.MappingNode):
        raise ValueError("card frontmatter must be a mapping")
    nodes = {
        key.value: value
        for key, value in document.value
        if isinstance(key, yaml.ScalarNode)
    }
    for key in ("authors", "tags"):
        node = nodes.get(key)
        if not isinstance(node, yaml.SequenceNode) or node.flow_style:
            raise ValueError(f"card frontmatter {key!r} must be a block list")
    if not isinstance(loaded, dict) or any(not isinstance(key, str) for key in loaded):
        raise ValueError("card frontmatter must be a string-keyed mapping")
    metadata: dict[str, object] = loaded
    unexpected = sorted(set(metadata) - CARD_FIELDS)
    if unexpected:
        raise ValueError(f"card frontmatter has unexpected field {unexpected[0]!r}")

    title = _text_field(metadata, "title")
    venue = _text_field(metadata, "venue")
    paper = _text_field(metadata, "paper")
    code = _text_field(metadata, "code")
    assert (
        title is not None
        and venue is not None
        and paper is not None
        and code is not None
    )

    authors_value = metadata.get("authors")
    if (
        not isinstance(authors_value, list)
        or not authors_value
        or not all(
            isinstance(author, str) and author.strip() for author in authors_value
        )
    ):
        raise ValueError("card frontmatter 'authors' must be a nonempty block list")
    authors = tuple(author.strip() for author in authors_value)

    year = metadata.get("year")
    if type(year) is not int or not 1000 <= year <= 9999:
        raise ValueError("card frontmatter 'year' must be a four-digit integer")

    paper_path = PurePosixPath(paper)
    if (
        paper_path.is_absolute()
        or ".." in paper_path.parts
        or paper_path.suffix.lower() != ".md"
    ):
        raise ValueError("card frontmatter 'paper' must be a relative Markdown path")

    if code.casefold() != "none":
        parsed_code = urlparse(code)
        if parsed_code.scheme not in {"http", "https"} or not parsed_code.netloc:
            raise ValueError("card frontmatter 'code' must be an HTTP URL or 'none'")

    tags_value = metadata.get("tags")
    if not isinstance(tags_value, list) or not 1 <= len(tags_value) <= 6:
        raise ValueError("card frontmatter 'tags' must contain 1 to 6 values")
    if not all(
        isinstance(tag, str)
        and TAG_RE.fullmatch(tag) is not None
        and tag in ANALYSIS_TAGS
        for tag in tags_value
    ):
        raise ValueError("card frontmatter 'tags' contains an unsupported value")
    tags = tuple(tags_value)
    if len(set(tags)) != len(tags):
        raise ValueError("card frontmatter 'tags' must not contain duplicates")

    doi = _text_field(metadata, "doi", optional=True)
    if doi is not None and re.fullmatch(r"10\.\d{4,9}/\S+", doi) is None:
        raise ValueError("card frontmatter 'doi' is invalid")
    zotero_uri = _text_field(metadata, "zotero-uri", optional=True)
    if zotero_uri is not None and not zotero_uri.startswith("zotero://"):
        raise ValueError("card frontmatter 'zotero-uri' is invalid")

    return CardCompletion(
        title=title,
        authors=authors,
        year=year,
        venue=venue,
        doi=doi,
        citation_key=_text_field(metadata, "citation-key", optional=True),
        zotero_key=_text_field(metadata, "zotero-key", optional=True),
        zotero_uri=zotero_uri,
        paper=paper,
        code=code,
        tags=tags,
        sections=_parse_sections(body),
    )


def _card_source(
    paper_dir: Path, slug: str
) -> tuple[PaperManifest | None, Path, PurePosixPath]:
    persisted = manifest_path(paper_dir, slug)
    if persisted.exists():
        manifest = load_manifest(persisted)
        if manifest.slug != slug:
            raise ValueError("paper manifest slug does not match its directory")
        markdown_artifact = manifest.artifacts.markdown
        if not manifest.status.converted or markdown_artifact is None:
            raise ValueError("paper manifest has no completed Markdown artifact")
        relative = PurePosixPath(markdown_artifact.path)
        markdown = paper_dir.joinpath(*relative.parts)
        if not markdown.is_file():
            raise FileNotFoundError(f"paper Markdown does not exist: {relative}")
        return manifest, markdown, relative

    relative = PurePosixPath(f"{slug}.md")
    markdown = paper_dir / relative
    if not markdown.is_file():
        raise FileNotFoundError(f"paper Markdown does not exist: {relative}")
    return None, markdown, relative


def _card_bibliography(
    completion: CardCompletion, state: PaperManifest | None
) -> Bibliography:
    canonical = state.bibliography if state is not None else Bibliography()
    if state is not None and state.source.kind == "zotero":
        if canonical.title is None:
            raise ValueError(
                "Zotero paper state needs a canonical title for card output"
            )
        return canonical
    return Bibliography(
        title=canonical.title or completion.title,
        authors=canonical.authors or completion.authors,
        year=canonical.year if canonical.year is not None else completion.year,
        venue=canonical.venue or completion.venue,
        doi=canonical.doi or completion.doi,
        citation_key=canonical.citation_key or completion.citation_key,
        zotero_key=canonical.zotero_key or completion.zotero_key,
        zotero_uri=canonical.zotero_uri or completion.zotero_uri,
    )


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_card(
    completion: CardCompletion,
    *,
    state: PaperManifest | None,
    markdown: PurePosixPath,
) -> bytes:
    """Render canonical card bytes from validated analysis and source-owned metadata."""
    bibliography = _card_bibliography(completion, state)
    assert bibliography.title is not None
    lines = ["---", f"title: {_quoted(bibliography.title)}"]
    if bibliography.authors:
        lines.append("authors:")
        lines.extend(f"  - {_quoted(author)}" for author in bibliography.authors)
    for key, value in (
        ("year", bibliography.year),
        ("venue", bibliography.venue),
        ("doi", bibliography.doi),
        ("citation-key", bibliography.citation_key),
        ("zotero-key", bibliography.zotero_key),
        ("zotero-uri", bibliography.zotero_uri),
    ):
        if value is not None and value != "":
            lines.append(
                f"{key}: {_quoted(value) if isinstance(value, str) else value}"
            )
    lines.extend(
        (
            f"paper: {_quoted(f'./{markdown.as_posix()}')}",
            f"code: {_quoted(completion.code)}",
            "tags:",
        )
    )
    lines.extend(f"  - {_quoted(tag)}" for tag in completion.tags)
    lines.extend(("---", "", f"# {bibliography.title}", ""))
    for index, (section, content) in enumerate(completion.sections):
        lines.extend((f"## {section}", content))
        if index + 1 < len(completion.sections):
            lines.append("")
    return ("\n".join(lines) + "\n").encode()


def model_slug(model: str) -> str:
    """Return the filename component for an OpenRouter model identifier."""
    return model.rsplit("/", 1)[-1].replace(":", "-")


def _read_prompt_file(path_value: str | Path, label: str) -> str:
    path = Path(path_value).expanduser()
    if not path.is_file():
        raise SystemExit(f"error: {label} is not a regular file: {path}")
    try:
        with path.open("r", encoding="utf-8", newline="") as prompt_file:
            text = prompt_file.read()
    except UnicodeDecodeError as exc:
        raise SystemExit(f"error: {label} is not valid UTF-8: {path}") from exc
    except OSError as exc:
        raise SystemExit(f"error: cannot read {label} {path}: {exc}") from exc
    if not text.strip():
        raise SystemExit(f"error: {label} must not be empty: {path}")
    return text


def load_prompt(
    prompt_path: str | Path | None = None,
    context_path: str | Path | None = None,
) -> str:
    """Select a complete prompt override or fill the packaged prompt's context slot."""
    if prompt_path is not None and context_path is not None:
        raise SystemExit("error: card prompt and context are mutually exclusive")
    if prompt_path is not None:
        return _read_prompt_file(prompt_path, "card prompt")

    prompt = _read_prompt_file(PROMPT_PATH, "packaged card prompt")
    if prompt.count(CONTEXT_SENTINEL) != 1:
        raise SystemExit(
            "error: packaged card prompt has an invalid research-context sentinel"
        )
    context = (
        _read_prompt_file(context_path, "card context")
        if context_path is not None
        else NO_CONTEXT
    )
    return prompt.replace(CONTEXT_SENTINEL, context)


def create_client(
    base_url: str, api_key: str, max_retries: int = CARD_MAX_RETRIES
) -> object:
    """Construct one reusable OpenAI-compatible client."""
    from openai import OpenAI

    return OpenAI(base_url=base_url, api_key=api_key, max_retries=max_retries)


def card_path(paper_dir: Path, slug: str, model: str) -> Path:
    return paper_dir / f"{slug}-card-{model_slug(model)}.md"


class CardModelUnavailable(RuntimeError):
    """OpenRouter confirmed that no provider serves the requested card model."""


def request_completion(
    client: object,
    *,
    model: str,
    prompt: str,
    markdown: str,
    request_settings: tuple[tuple[str, str | int | bool | None], ...] = (
        ("max_tokens", CARD_MAX_TOKENS),
    ),
) -> object:
    """Issue one card request using the exact approved settings."""
    import openai

    create = getattr(getattr(getattr(client, "chat"), "completions"), "create")
    try:
        return create(
            model=model,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": markdown},
            ],
            **dict(request_settings),
        )
    except openai.NotFoundError as exc:
        # OpenRouter also returns 404 for account-specific routing restrictions.
        message = exc.body.get("message") if isinstance(exc.body, Mapping) else None
        if not isinstance(message, str) or not re.search(
            r"\bno provider serves this model(?: anymore)?(?:[.!]|$)", message, re.I
        ):
            raise
        raise CardModelUnavailable(
            f"OpenRouter no longer serves {model}. "
            "Set [card].model to a model from https://openrouter.ai/models."
        ) from exc


def _json_value(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return _json_value(model_dump(mode="json"))
    try:
        attributes = vars(value)
    except TypeError as exc:
        raise TypeError("card response is not JSON serializable") from exc
    return {
        key: _json_value(item)
        for key, item in attributes.items()
        if not key.startswith("_")
    }


def response_bytes(response: object) -> bytes:
    """Serialize the complete received provider response for durable recovery."""
    return (
        json.dumps(
            _json_value(response),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode()
        + b"\n"
    )


def completion_content(response: object) -> str:
    """Return the text from one OpenAI-compatible response object."""
    try:
        choices = (
            response["choices"]  # type: ignore[index]
            if isinstance(response, Mapping)
            else getattr(response, "choices")
        )
        message = (
            choices[0]["message"]
            if isinstance(choices[0], Mapping)
            else getattr(choices[0], "message")
        )
        content = (
            message["content"]
            if isinstance(message, Mapping)
            else getattr(message, "content")
        )
    except (AttributeError, KeyError, IndexError, TypeError) as exc:
        raise ValueError("card response has no completion content") from exc
    if not isinstance(content, str) or not content:
        raise ValueError("empty completion")
    return content


def response_content(path: Path) -> str:
    """Read completion content back from a durably saved provider response."""
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("saved card response is not valid JSON") from exc
    return completion_content(payload)


def publish_completion(
    content: str,
    *,
    paper_dir: Path,
    slug: str,
    model: str,
    prompt: str,
    request_settings: tuple[tuple[str, str | int | bool | None], ...],
    force: bool = False,
    generation_input: str | None = None,
) -> Path:
    """Validate and atomically publish one received card completion."""
    destination = card_path(paper_dir, slug, model)
    if destination.exists() and not force:
        return destination

    state, markdown_path, markdown_relative = _card_source(paper_dir, slug)
    markdown = (
        generation_input
        if generation_input is not None
        else markdown_path.read_text(encoding="utf-8")
    )
    rendered = render_card(
        parse_completion(content),
        state=state,
        markdown=markdown_relative,
    )
    previous = destination.read_bytes() if destination.exists() else None
    atomic_write(destination, rendered)
    try:
        record_card_artifact(
            paper_dir,
            slug,
            card_path=destination,
            model=model,
            prompt=prompt,
            generation_input=markdown,
            request_settings=request_settings,
        )
    except BaseException:
        if previous is None:
            destination.unlink(missing_ok=True)
        else:
            atomic_write(destination, previous)
        raise
    return destination


def generate_one(
    client: object,
    *,
    paper_dir: Path,
    slug: str,
    model: str,
    prompt: str,
    force: bool = False,
) -> Path:
    """Generate and atomically publish one validated, canonical card."""
    destination = card_path(paper_dir, slug, model)
    if destination.exists() and not force:
        return destination

    _, markdown_path, _ = _card_source(paper_dir, slug)
    markdown = markdown_path.read_text(encoding="utf-8")
    response = request_completion(
        client,
        model=model,
        prompt=prompt,
        markdown=markdown,
    )
    content = completion_content(response)
    return publish_completion(
        content,
        paper_dir=paper_dir,
        slug=slug,
        model=model,
        prompt=prompt,
        request_settings=(("max_tokens", CARD_MAX_TOKENS),),
        force=force,
        generation_input=markdown,
    )


def run(
    out_dir: str,
    model: str,
    base_url: str,
    api_key: str,
    force: bool,
    prompt_path: str | Path | None = None,
    context_path: str | Path | None = None,
) -> None:
    prompt = load_prompt(prompt_path, context_path)
    console = Console()
    out_path = Path(out_dir)

    if not out_path.is_dir():
        console.print(f"[yellow]No converted papers found in[/] {out_path.resolve()}")
        return

    pending: list[Path] = []
    skipped = other_models = 0
    for paper_dir in sorted(
        path
        for path in out_path.iterdir()
        if path.is_dir() and not path.name.startswith(".paper-extract-")
    ):
        slug = paper_dir.name
        if not (paper_dir / f"{slug}.md").is_file():
            continue
        destination = card_path(paper_dir, slug, model)
        if not force and destination.exists():
            skipped += 1
            continue
        pending.append(paper_dir)
        if any(
            path != destination and path.is_file()
            for path in paper_dir.glob(f"{slug}-card-*.md")
        ):
            other_models += 1

    if not pending and not skipped:
        console.print(
            f"[yellow]No <paper>/<paper>.md files found in[/] {out_path.resolve()}"
        )
        return

    if not pending:
        console.print(
            f"\n[bold]Done.[/] generated=0 skipped={skipped} failed=0 "
            f"-> {out_path.resolve()}"
        )
        return

    console.print(
        f"Planned paid requests: {len(pending)} with {model}.\n"
        f"Papers with a card from another model: {other_models}.",
        markup=False,
    )
    client = create_client(base_url, api_key)
    generated = failed = 0
    model_unavailable = False

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Carding", total=len(pending))
        for paper_dir in pending:
            stem = paper_dir.name
            progress.update(task, description=f"[cyan]{stem[:48]}[/]")
            try:
                generate_one(
                    client,
                    paper_dir=paper_dir,
                    slug=stem,
                    model=model,
                    prompt=prompt,
                    force=force,
                )
                generated += 1
            except CardModelUnavailable as exc:
                failed += 1
                model_unavailable = True
                console.print(
                    f"FAILED {stem}: {exc} Or use card --model ID.",
                    style="red",
                    markup=False,
                )
                progress.advance(task)
                break
            except Exception as exc:  # noqa: BLE001 - one paper must not abort the batch
                failed += 1
                console.print(f"[red]FAILED[/] {stem}: {exc}")
            progress.advance(task)

    blocked = len(pending) - generated - failed
    console.print(
        f"\n[bold]Done.[/] generated={generated} skipped={skipped} failed={failed} "
        f"model-skipped={blocked} -> {out_path.resolve()}"
    )
    if model_unavailable:
        raise SystemExit(1)
