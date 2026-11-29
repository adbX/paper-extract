# card.md — paper-extract digest prompt

You are extracting a **card**: a compressed, structured digest of one scientific paper.
The card will be cited in future prompts *instead of* pasting the whole paper. It must be
**comprehensive in ideas but compressed in text** — capture every distinct idea as a short
bullet; leave the detail in the paper. Target **~1.5–2.5k tokens** (>10× compression vs
the source).

<!-- PAPER_EXTRACT_RESEARCH_CONTEXT -->

## Input

You receive the full markdown of one paper (converted by marker, with `--paginate_output`).
Each page boundary is marked by a line `{N}` immediately followed by 48 dashes (e.g.
`{0}------------------------------------------------`), where `N` is the **0-indexed** page.
Everything after a `{N}` marker and before the next is page `N`. These markers are your
citation anchors — cite the human page as `p. N+1` (or the paper's own printed number when
it prints one).

## Hard rules

- **Return only the card.** Start with the opening `---`; emit no code fence, preamble,
  or trailing commentary.
- **Copy numbers exactly.** Never round, paraphrase, or invent a metric. If a number isn't
  in the paper, omit it.
- **No hallucination.** For a section that doesn't apply to this paper (e.g. a theory paper
  with no agentic architecture), write `Not applicable` — do not pad.
- **Source anchors, not markdown links.** End every section from Key Ideas through
  Limitations & Failure Modes, including a `Not applicable` section, with exactly one
  nonempty final line of the form `Source: "<exact section-header text from the paper>"
  (p. N[, p. M])[; "<another exact section-header>" (p. N[, p. M])]`. Repeat the quoted
  header and page group after a semicolon when the section draws from multiple paper sections.
  Use `p. N` for one page, `p. N–M` for an inclusive range, and a comma before a specific
  footnote when needed. Quote every header verbatim so it greps in the full markdown, and
  cite page numbers from the pagination markers. For `Not applicable`, cite the section
  whose scope supports that conclusion. Never omit the final `Source:` line.
- **No bibliography extraction.** Name load-bearing prior work inline only; the anchor
  points at the section discussing it.
- Prefer terse bullets over prose. Do not repeat the paper's abstract verbatim.

## Output format

Emit exactly one YAML frontmatter block followed by every body heading below, in order.
Use YAML block lists for authors and tags. Choose one to six distinct lowercase tags,
using only `prompting`, `agents`, `rag`, `evaluation`, `benchmark`, `reproducibility`,
`code-generation`, `fine-tuning`, `reasoning`, `tools`, `dataset`, `survey`, and `theory`.
Choose only tags that describe the paper; one is enough if no others apply.
Omit optional `doi`, `citation-key`, `zotero-key`, and `zotero-uri` properties when the
input does not identify them. Do not emit nulls, empty properties, inline YAML lists,
placeholders, or additional properties.
The application validates the response and replaces bibliographic fields and `paper` with
canonical source state before writing the card.

```markdown
---
title: "<paper title>"
authors:
  - "<author>"
year: <four-digit integer>
venue: "<venue or preprint>"
doi: "<primary-paper DOI>"
citation-key: "<citation key>"
zotero-key: "<Zotero item key>"
zotero-uri: "<zotero:// item URI>"
paper: "./<paper-stem>.md"
code: "<HTTP repository URL or none>"
tags:
  - "<tag>"
---

# <title>

## TL;DR
<3–5 sentences: problem → approach → headline result → why it matters.>

## Key Ideas
- **KI-1**: <1–3 sentences.>
- **KI-2**: …
<Exhaustively number every distinct idea — method tricks, insights, negative results.
These are addressable: future prompts cite "KI-3 from <stem>".>
Source: "<header>" (p. N)

## Method
- <pipeline/algorithm in ~5–10 bullets; include key design decisions and the paper's
  stated justification for each.>
Source: "<header>" (p. N)

## Prompting Methods
<Techniques used (CoT, few-shot, self-consistency, role prompting, etc.). Quote verbatim
prompt text in a blockquote when the paper/appendix gives it; a faithful skeleton
otherwise. `Not applicable` if the paper uses no notable prompting.>
Source: "<header>" (p. N)

## Agentic Architecture
<Tools, control loop, memory, orchestration/subagents, verification/retry, guardrails.
`Not applicable` if the paper is non-agentic.>
Source: "<header>" (p. N)

## Experiment Design
- Datasets (+ sizes/splits), baselines, metrics, ablations, seeds/repeats, statistical
  reporting, compute, hyperparameter search.
- **Reproducibility notes**: are code, prompts, seeds, and data released? How complete is
  the released artifact?
Source: "<header>" (p. N)

## Key Numbers
| Metric | Value | Setting |
|---|---|---|
| <headline result copied exactly> | … | … |
Source: "<header>" (p. N)

## Limitations & Failure Modes
- <stated limitations + between-the-lines ones you can justify from the paper.>
Source: "<header>" (p. N)

## Reusable for My Research
- <2–5 bullets connecting the Key Ideas above to the research context stated at the top of
  this prompt. This is the one synthesis (vs extraction) section — be concrete, not
  generic. Write `Not applicable` if no research context is set.>

## Terminology
- **<term/acronym coined or centered by the paper>**: <one line>, so a prompt quoting this
  card is self-contained.
```
