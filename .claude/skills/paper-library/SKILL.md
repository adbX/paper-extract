---
name: paper-library
description: >-
  Search and read a local paper-extract library before going to the web. Use for
  scholarly papers, technical articles, DOI, arXiv ID, or citation-key lookups,
  and whenever asked to retrieve, find, open, summarize, quote, or read a paper.
  Prefer local cards, converted Markdown, and extracted results; fall back to web
  search or obtaining a PDF only when no usable local conversion exists.
---

# paper-library

Use `paper-extract` as the catalog interface. `PAPER_EXTRACT_CONFIG` selects the user's catalog from any working directory. Do not guess a private configuration or catalog path, inspect the JSONL file directly, or embed catalog records in prompts or instructions.

## Find the paper locally first

1. Confirm that `paper-extract` is available and `PAPER_EXTRACT_CONFIG` is set. If either is absent, use the normal web or PDF-retrieval path.
2. Run `paper-extract search` with `--json` before any web search. Restrict a known identifier or field whenever possible:

   ```bash
   paper-extract search "$QUERY" --field doi --json
   paper-extract search "$QUERY" --field arxiv --json
   paper-extract search "$QUERY" --field citation-key --json
   paper-extract search "$QUERY" --field title --json
   ```

   Other supported fields are `zotero-key`, `author`, `venue`, `tag`, and `year`. If a field-specific search returns no match, try one unqualified local search before falling back.
3. Select the identifier-exact match when one exists. Otherwise compare `record.bibliography`, `record.canonical_id`, and `matched_fields`; do not silently choose between genuinely ambiguous papers.
4. Inspect `record.state` and the resolved absolute paths under `record.artifacts`. A usable local conversion has `state.converted` set to `true` and a readable `artifacts.markdown` path.

## Read the right artifacts

- Read `artifacts.preferred_card` first when it exists. Use it to orient the answer, identify relevant sections, and avoid loading the complete paper before it is needed.
- Read `artifacts.markdown` for exact claims, quotations, methods, definitions, equations, tables, figures, or page references. The card is a guide, not evidence for details it omits.
- Read paths in `artifacts.results` only when the request concerns findings, measurements, comparisons, tables, figures, benchmarks, or other extracted results.
- If the preferred card is absent but converted Markdown is usable, continue with the Markdown. Do not go to the web merely because a card or results artifact is missing.

## Handle degraded and missing records

Treat readable converted Markdown as the local source even when the source is currently unavailable. If `state.stale`, `state.unresolved`, `state.active`, or `state.source_available` indicates a degraded record, state the relevant condition and limit claims accordingly.

Use web search or obtain a PDF only when the command or configuration is unavailable, local search finds no matching record, or the matching record has no usable converted Markdown. When falling back after finding a stale or unresolved record, say so explicitly. Do not run `paper-extract sync`, conversion, or paid card generation unless the user asks to update the library.
