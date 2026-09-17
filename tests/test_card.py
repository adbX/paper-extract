import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from paper_extract import card

from paper_extract.catalog import (
    ArtifactState,
    Bibliography,
    FileFingerprint,
    PaperState,
    PaperStatus,
    Provenance,
    SourceState,
    load_state,
    state_path,
    write_state,
)

VALID_CARD = """---
title: "Model title"
authors:
  - "Model Author"
year: 2024
venue: "Model Venue"
doi: "10.1234/model"
citation-key: "model2024"
zotero-key: "MODEL123"
zotero-uri: "zotero://select/library/items/MODEL123"
paper: "./wrong.md"
code: "https://example.com/code"
tags:
  - "agents"
  - "evaluation"
  - "reproducibility"
---

# Model title

## TL;DR
The paper has one concise contribution.

## Key Ideas
- **KI-1**: The first idea.
Source: "Introduction" (p. 1)

## Method
- The method has one step.
Source: "Method" (p. 2)

## Prompting Methods
Not applicable.
Source: "Method" (p. 2)

## Agentic Architecture
Not applicable.
Source: "Method" (p. 2)

## Experiment Design
- The experiment uses one benchmark.
Source: "Experiments" (p. 3)

## Key Numbers
| Metric | Value | Setting |
|---|---|---|
| Accuracy | 91.2 | Test |
Source: "Results" (p. 4)

## Limitations & Failure Modes
- The evaluation is narrow.
Source: "Limitations" (p. 5)

## Reusable for My Research
- Reuse the evaluation design.

## Terminology
- **Card**: A compact paper digest.
"""


def _zotero_state(paper_dir: Path) -> PaperState:
    fingerprint = FileFingerprint(
        sha256="a" * 64,
        size=3,
        mtime_ns=1,
        device=2,
        inode=3,
    )
    state = PaperState(
        schema_version=1,
        source=SourceState(
            kind="zotero",
            identity="zotero:server:user:0:REAL1234",
            path=str(paper_dir / "source.pdf"),
            server_id="server",
            library_type="user",
            library_id=0,
            item_key="REAL1234",
            item_version=7,
            item_type="journalArticle",
        ),
        slug="paper",
        bibliography=Bibliography(
            title="Canonical title",
            authors=("First Author", "Second Author"),
            year=2026,
            venue="Canonical Venue",
            doi="10.5678/canonical",
            citation_key="canonical2026",
            zotero_key="REAL1234",
            zotero_uri="zotero://select/library/items/REAL1234",
        ),
        attachments=(),
        primary_attachment_key=None,
        attachment_resolution=None,
        converted_fingerprint=fingerprint,
        current_fingerprint=fingerprint,
        artifacts=ArtifactState(markdown="canonical.md", metadata="paper_meta.json"),
        status=PaperStatus(True, True, True, False, False, True, "converted"),
        provenance=Provenance(conversion=()),
    )
    write_state(state_path(paper_dir, "paper"), state)
    return state


def test_packaged_prompt_has_generic_fallback() -> None:
    prompt = card.load_prompt()

    assert card.CONTEXT_SENTINEL not in prompt
    assert card.NO_CONTEXT in prompt
    assert 'authors:\n  - "<author>"' in prompt
    assert "Choose three to six distinct lowercase tags" in prompt
    assert 'tags:\n  - "<tag 1>"\n  - "<tag 2>"\n  - "<tag 3>"' in prompt
    assert "Return only the card" in prompt


def test_context_is_inserted_literally(tmp_path: Path) -> None:
    context = (
        "Focus on {N}, braces {unchanged}, Unicode λ, and:\n```text\n{0}----\n```\n"
    )
    context_path = tmp_path / "context.md"
    context_path.write_text(context, encoding="utf-8")

    prompt = card.load_prompt(context_path=context_path)

    assert context in prompt
    assert card.CONTEXT_SENTINEL not in prompt


def test_complete_prompt_is_returned_unchanged(tmp_path: Path) -> None:
    prompt_bytes = b"Complete {prompt}\r\nwith a sentinel-shaped string.\r\n"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_bytes(prompt_bytes)

    assert card.load_prompt(prompt_path=prompt_path) == prompt_bytes.decode("utf-8")


@pytest.mark.parametrize("kind", ["missing", "directory", "empty", "invalid-utf8"])
def test_prompt_files_are_validated(tmp_path: Path, kind: str) -> None:
    prompt_path = tmp_path / kind
    if kind == "directory":
        prompt_path.mkdir()
    elif kind == "empty":
        prompt_path.write_text(" \n", encoding="utf-8")
    elif kind == "invalid-utf8":
        prompt_path.write_bytes(b"\xff")

    with pytest.raises(SystemExit, match="error: card prompt"):
        card.load_prompt(prompt_path=prompt_path)


def test_prompt_and_context_are_mutually_exclusive(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="mutually exclusive"):
        card.load_prompt(tmp_path / "prompt.md", tmp_path / "context.md")


def test_invalid_context_is_rejected(tmp_path: Path) -> None:
    context_path = tmp_path / "context.md"
    context_path.write_text("\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="card context must not be empty"):
        card.load_prompt(context_path=context_path)


def test_invalid_prompt_stops_before_openai_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "openai", raising=False)

    with pytest.raises(SystemExit, match="card prompt"):
        card.run(
            out_dir=str(tmp_path),
            model="provider/model",
            base_url="https://example.invalid",
            api_key="test-key",
            force=False,
            prompt_path=tmp_path / "missing.md",
        )

    assert "openai" not in sys.modules


def test_card_request_and_skip_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "paper.md").write_text("full paper", encoding="utf-8")
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("complete {prompt}", encoding="utf-8")
    calls = []

    class FakeCompletions:
        def create(self, **kwargs: object) -> object:
            if kwargs.get("max_tokens") != 8192:
                raise RuntimeError("provider rejected unbounded card output")
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=VALID_CARD))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs == {
                "base_url": "https://example.invalid",
                "api_key": "test-key",
            }
            self.chat = SimpleNamespace(completions=FakeCompletions())

    openai = ModuleType("openai")
    openai.OpenAI = FakeOpenAI
    monkeypatch.setitem(sys.modules, "openai", openai)

    card.run(
        out_dir=str(tmp_path),
        model="provider/test:model",
        base_url="https://example.invalid",
        api_key="test-key",
        force=False,
        prompt_path=prompt_path,
    )

    card_path = paper_dir / "paper-card-test-model.md"
    generated = card_path.read_text(encoding="utf-8")
    assert generated.startswith(
        '---\ntitle: "Model title"\nauthors:\n  - "Model Author"\n'
    )
    assert 'paper: "./paper.md"\n' in generated
    assert "./wrong.md" not in generated

    card_path.write_text("curated card", encoding="utf-8")
    card.run(
        out_dir=str(tmp_path),
        model="provider/test:model",
        base_url="https://example.invalid",
        api_key="test-key",
        force=False,
        prompt_path=prompt_path,
    )

    assert card_path.read_text(encoding="utf-8") == "curated card"
    assert len(calls) == 1

    card.run(
        out_dir=str(tmp_path),
        model="provider/test:model",
        base_url="https://example.invalid",
        api_key="test-key",
        force=True,
        prompt_path=prompt_path,
    )

    assert card_path.read_text(encoding="utf-8") == generated
    assert len(calls) == 2


def test_generate_one_reuses_injected_client_and_propagates_failure(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "paper.md").write_text("first", encoding="utf-8")
    (second / "paper.md").write_text("second", encoding="utf-8")
    calls = []

    class Completions:
        def create(self, **kwargs: object) -> object:
            calls.append(kwargs)
            if len(calls) == 2:
                raise RuntimeError("request failed")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=VALID_CARD))]
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

    generated = card.generate_one(
        client,
        paper_dir=first,
        slug="paper",
        model="provider/model",
        prompt="prompt",
    )
    with pytest.raises(RuntimeError, match="request failed"):
        card.generate_one(
            client,
            paper_dir=second,
            slug="paper",
            model="provider/model",
            prompt="prompt",
        )

    assert generated.read_text(encoding="utf-8").startswith("---\n")
    assert not (second / "paper-card-model.md").exists()
    assert len(calls) == 2


def test_zotero_card_uses_canonical_state_and_records_variant(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "canonical.md").write_text("full paper", encoding="utf-8")
    (paper_dir / "paper_meta.json").write_text("{}\n", encoding="utf-8")
    _zotero_state(paper_dir)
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

    destination = card.generate_one(
        client,
        paper_dir=paper_dir,
        slug="paper",
        model="provider/model",
        prompt="prompt",
    )

    rendered = destination.read_text(encoding="utf-8")
    assert rendered.startswith(
        "---\n"
        'title: "Canonical title"\n'
        "authors:\n"
        '  - "First Author"\n'
        '  - "Second Author"\n'
        "year: 2026\n"
        'venue: "Canonical Venue"\n'
        'doi: "10.5678/canonical"\n'
        'citation-key: "canonical2026"\n'
        'zotero-key: "REAL1234"\n'
        'zotero-uri: "zotero://select/library/items/REAL1234"\n'
        'paper: "./canonical.md"\n'
        'code: "https://example.com/code"\n'
        "tags:\n"
        '  - "agents"\n'
        '  - "evaluation"\n'
        '  - "reproducibility"\n'
        "---\n\n"
        "# Canonical title\n"
    )
    assert "Model title" not in rendered
    state = load_state(state_path(paper_dir, "paper"))
    assert state.artifacts.cards == ("paper-card-model.md",)


@pytest.mark.parametrize(
    ("completion", "message"),
    [
        ("preamble\n" + VALID_CARD, "exact frontmatter fence"),
        (
            VALID_CARD.replace(
                'title: "Model title"\n',
                'title: "Model title"\ntitle: "Duplicate"\n',
            ),
            "duplicate key",
        ),
        (
            VALID_CARD.replace(
                'authors:\n  - "Model Author"',
                'authors: ["Model Author"]',
            ),
            "block list",
        ),
        (
            VALID_CARD.replace("## Method\n", "## Methods\n"),
            "headings",
        ),
        (
            VALID_CARD.replace(
                'Source: "Method" (p. 2)',
                'Source: "" (p. 2)',
                1,
            ),
            "source anchor",
        ),
        (
            VALID_CARD.replace(
                "- **KI-1**: The first idea.",
                "- **KI-2**: …",
            ),
            "placeholder",
        ),
    ],
)
def test_card_completion_rejects_malformed_contract(
    completion: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        card.parse_completion(completion)


def test_card_completion_accepts_multiple_source_citations() -> None:
    completion = VALID_CARD.replace(
        'Source: "Introduction" (p. 1)',
        'Source: "Introduction" (p. 1–2); "Results" (p. 4, p. 5, footnote 1)',
    )

    parsed = card.parse_completion(completion)

    assert parsed.sections[1][1].endswith(
        'Source: "Introduction" (p. 1–2); "Results" (p. 4, p. 5, footnote 1)'
    )


def test_invalid_forced_completion_preserves_existing_card(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "paper.md").write_text("full paper", encoding="utf-8")
    destination = paper_dir / "paper-card-model.md"
    destination.write_bytes(b"curated card\n")
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kwargs: SimpleNamespace(
                    choices=[
                        SimpleNamespace(message=SimpleNamespace(content="invalid"))
                    ]
                )
            )
        )
    )

    with pytest.raises(ValueError, match="exact frontmatter fence"):
        card.generate_one(
            client,
            paper_dir=paper_dir,
            slug="paper",
            model="provider/model",
            prompt="prompt",
            force=True,
        )

    assert destination.read_bytes() == b"curated card\n"


def test_skipped_batch_reconciles_artifact_state_without_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_dir = tmp_path / "paper"
    paper_dir.mkdir()
    (paper_dir / "paper.md").write_text("paper", encoding="utf-8")
    (paper_dir / "paper-card-model.md").write_text("card", encoding="utf-8")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("prompt", encoding="utf-8")
    reconciled = []
    monkeypatch.setattr(
        card,
        "record_artifacts",
        lambda directory, slug: reconciled.append((directory, slug)),
    )
    monkeypatch.setattr(
        card,
        "create_client",
        lambda *_args: pytest.fail("client was constructed"),
    )

    card.run(
        out_dir=str(tmp_path),
        model="provider/model",
        base_url="https://example.invalid",
        api_key="unused",
        force=False,
        prompt_path=prompt,
    )

    assert reconciled == [(paper_dir, "paper")]
