# Changelog

## Unreleased

- Switch the default card model from Gemini 2.5 Flash to Gemini 3.8 Flash. OpenRouter no longer serves the old model. `sync` keeps existing cards. The catalog can still point to an older card. Standalone `card` can request a second paid card for each paper missing one from the new model, even without `--force`.
- Show planned paid requests before `card` starts. If no provider serves the card model, `card` and local `sync` skip later papers that need it, report the count and exit with an error.
- Show the current paper and step during local `sync`, with the job count and elapsed time for each paper processed.
- Fix PDF conversion on new installs by keeping PyTorch below 2.16. Marker still needs `torch.jit.script`, which PyTorch removed in 2.16.

## 0.2.0 (2026-11-29)

- Install the base CLI from GitHub for manual PDFs and offline catalog queries. The optional `zotero` extra uses the published ZotMD 0.6 dependency; neither install needs another checkout.
- Include `six`, which Marker 2.0.0 needs for Markdown conversion even when its other dependencies do not install it.
- Discover all non-trashed top-level bibliographic items through Zotero's local API rather than filtering by tag. Convert eligible, already-local managed PDFs; use `select-attachment` to resolve ambiguous choices without modifying Zotero.
- Preview exact jobs with `sync --dry-run` and approve processing interactively or with `--yes`. Local execution remains the default. Scoped sync uses repeatable `--source-id`; paid requests have no automatic retries.
- Record source identity, document hashes, generation provenance, and artifact checksums in portable manifests. Use `migration-check` to assess existing bundles without writes and `migration-adopt --paper` to adopt one verified bundle without regeneration.
- Optionally submit approved jobs to a separate worker via rsync over SSH. `status` inspects an accepted batch; `sync --fetch-only` retrieves verified complete bundles for local publication without new model requests.
- Accept one to six distinct controlled-vocabulary tags per card. `worker revalidate-card` can recheck a retained response against its original inputs without requesting another card.

## 2026-09-17

- **Make empty result harvesting converge.** Papers with no harvestable figures or tables now receive a deterministic zero-item results index, so `sync` recognizes the stage as complete instead of scheduling it forever.
- **Clarify the card tag contract.** The packaged prompt now states the allowed vocabulary separately and demonstrates the minimum three-entry YAML list, preventing models from treating the cardinality instruction as one tag value.
- **Normalize versioned arXiv searches.** Version suffixes on arXiv queries now resolve the same catalog record even when Zotero stores only the base identifier or a different paper version.

## 2026-09-13

- **Separate catalog writers from offline readers.** `sync` and `index` remain the deliberate catalog writers, while `search` and `list` strictly validate and read an existing portable snapshot without discovery or mutation. The test suite now removes inherited catalog and OpenRouter configuration before every test, preventing ordinary public checks from reaching a private workspace.

## 2026-09-12

- **Harden the public checkout boundary.** Default generated catalogs, local configuration, and user-authored prompt and context files are ignored alongside papers and per-paper state. Public project records exclude local deployment and corpus details.

## 2026-09-09

- **Validate Zotero synchronization end to end.** Tagged-paper discovery, in-place PDF conversion, canonical metadata, result harvesting, catalog indexing, identifier search, stale-state detection, and transactional refresh recovery were exercised against the local Zotero API.
- **Bound and validate live card completions.** Card requests now cap output at 8,192 tokens instead of asking providers to reserve their full implicit output limit. Source validation accepts multiple exact section citations, inclusive page ranges, and specific footnotes, while both prompts require a final source line even for `Not applicable` sections.
- **Publish the offline-first paper-library skill.** The repository now ships one cross-tool skill that searches structured local state before web retrieval, reads cards before full converted Markdown, uses extracted results only when relevant, and discloses stale or unresolved records. Public setup instructions cover the optional Zotero extra, catalog configuration, OpenCode, Codex, and OMP skill roots, and the matching `AGENTS.md` rule.
- **Add offline-first command and packaging surface.** The public CLI now reconciles manual and optionally tagged Zotero sources through `sync`, refreshes deterministic catalogs before `index`, `search`, and `list`, resolves configured paths from unrelated working directories, and preserves a ZotMD-free base installation. The closed configuration schema now accepts catalog paths and Zotero tags, while the `zotero` extra declares the supported ZotMD 0.5 boundary.
- **Make card output deterministic.** Card generation now safely parses one strict YAML envelope, validates the complete body and source anchors, replaces model bibliography and paper links with canonical state, preserves validated analysis fields, and publishes atomically. The packaged and configurable prompts now request the same enforceable structure.
- **Add deterministic local catalog queries.** Catalog rebuilding reconciles actual artifacts, retains unresolved, inactive, and legacy records, writes stable privacy-safe JSONL, normalizes DOI, arXiv, text, creator, tag, and key searches, and renders human, JSON, JSONL, and TSV results.

## 2026-09-08

- **Add durable paper state and safe single-paper operations.** Deterministic producer frontmatter, complete manual and Zotero source-state contracts, privacy-safe catalog records, stable source fingerprinting, slug collision checks, reusable conversion and card clients, verified result-image confinement, transactional initial conversion and refresh, interruption recovery, and artifact-state reconciliation establish the durable state boundary. Existing PDF-folder commands retain their defaults while refusing partial output that lacks matching state.
