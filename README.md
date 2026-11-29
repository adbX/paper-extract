# paper-extract

`paper-extract` turns scientific-paper PDFs into a Markdown library with extracted figures and tables. It can also generate a compact, structured card for each paper so later prompts can cite the card instead of including the full paper.

[marker](https://github.com/datalab-to/marker) performs PDF conversion. Optional conversion cleanup and card generation use models through [OpenRouter](https://openrouter.ai).

## Requirements

- Python 3.13 (the version used for the commands below)
- [uv](https://docs.astral.sh/uv/)
- An OpenRouter API key for card generation or conversion cleanup
- `llama.cpp` on Apple Silicon when marker uses its vision model
- Zotero 10 with its local API enabled and the optional `zotero` extra for all-library bibliographic discovery
- OpenSSH and rsync 3 on both hosts when remote execution is enabled

```bash
brew install llama.cpp
```

The first conversion downloads several gigabytes of marker model weights to `~/.cache/huggingface`. Later runs reuse them.

## Installation

Install the base command from the public GitHub default branch (not a PyPI release or a version tag):

```bash
uv tool install --python 3.13 'git+https://github.com/adbX/paper-extract.git'
paper-extract --help
```

The base installation supports manual PDF conversion, catalog indexing, and offline search. Zotero discovery additionally requires `paper-extract[zotero]`:

```bash
uv tool install --python 3.13 'paper-extract[zotero] @ git+https://github.com/adbX/paper-extract.git'
```

The extra installs ZotMD 0.6 from PyPI. To enable discovery, open Zotero 10, enable its local API in Settings → Advanced, and add the `[zotero]` section shown under [Configuration](#configuration). Only already-local Zotero-managed PDFs can be processed; no Zotero web API key or attachment download is needed. Omit the section for a manual-PDF-only workspace.

## Credentials

Set `OPENROUTER_API_KEY` in the process environment or in a `.env` file. Credentials cannot be stored in the TOML configuration.

When a config is selected, `.env` is loaded from the config file's directory; otherwise it is loaded from the invocation directory. An existing process-level value takes precedence. Worker commands ignore `PAPER_EXTRACT_CONFIG`: pass the root `--config` option explicitly to select a worker-side `.env`.

`card` requires a key. Local `sync` requires one before making paid card requests; `convert` warns and disables optional LLM cleanup without one. For remote jobs, provide the key on the worker, not the coordinator. `index`, `search`, `list`, and `results` require no key and make no network requests.

## Basic usage

Start in your workspace directory. Place a PDF in `papers/pdfs/` and preview the plan. No config file, credentials, Zotero, or SSH worker is needed for this preview. Output defaults to `papers/md/` and the catalog to `paper-library.jsonl`:

```bash
paper-extract sync --dry-run
paper-extract sync                      # review before approving paid stages
paper-extract search '10.1000/example' --field doi --json
paper-extract list --format jsonl
```

`sync` reconciles manual PDFs and, when `[zotero]` is configured, every non-trashed top-level bibliographic Zotero item. By default it plans an exact batch and executes approved work on the invoking machine without SSH or a service. New eligible sources are converted, missing cards are generated, missing results are harvested, and the catalog is rebuilt. Standalone notes and attachments are excluded. Zotero items need a valid citation key and an already-local managed PDF; linked and unavailable PDFs remain unresolved without downloads or Zotero mutations.

The dry run performs source discovery and reports each processing job, document hash, requested stages, model, retry, conversion, paid card, result, duplicate, stale, unresolved, and inactive count without writing or loading models. Ordinary processing asks for approval after printing that plan; `--yes` explicitly approves the same invocation for automation. Non-interactive processing fails closed without `--yes`. Use `--no-card` to avoid paid card generation, `--no-results` to skip result harvesting, and `--refresh-changed` to transactionally replace stale output.

Paid cleanup and card clients use zero automatic retries. One approval permits one attempt for each provider request in the frozen job; Marker may still issue a data-dependent number of distinct cleanup requests. A failed or uncertain paid stage remains checkpointed and requires a newly approved retry instead of silently repeating a request.

Use repeatable `--source-id ID` arguments to restrict one invocation to exact canonical source identities, such as `zotero:user:<library-id>:<item-key>`. A scoped sync still discovers and validates its configured Zotero snapshot, but plans, reconciles, and processes only the named sources. It does not mark unselected manifests inactive, and a missing or ineligible requested identity fails before processing. Omitting the option preserves full-library reconciliation. `--fetch-only` cannot be combined with a source scope.

Omitting `[execution]` selects local execution. `sync --execution local` can explicitly override a configured remote profile for one invocation and never contacts the configured worker.

### Optional: run a batch on a separate SSH worker

On the coordinator, copy `paper-extract.example.toml` to `paper-extract.toml`, set `[execution] mode = "remote"`, and uncomment `[execution.remote]`, `ssh_host`, and `workspace`. Use an SSH alias accessible noninteractively and an absolute worker directory writable by the SSH and worker account. Set `executable` to the worker installation's absolute command path if it is not on the SSH session's `PATH`. Zotero and its extra are needed only on the coordinator for Zotero discovery.

Install the same paper-extract revision and Marker version on both hosts: conversion checks the installed `paper-extract` and `marker-pdf` versions against the approved recipe. On the worker, create a readable `/srv/paper-extract/worker.toml` (an empty TOML file uses defaults); the batch supplies the approved settings and inputs. For paid stages, provision `OPENROUTER_API_KEY` in the worker process environment or in a private `/srv/paper-extract/.env`. Start **one** runner for that workspace:

```bash
paper-extract --config /srv/paper-extract/worker.toml worker run --workspace /srv/paper-extract
```

Leave it running in a separate session or supervise that same command with the host's service manager. Submission does not start it. Stop the existing runner before replacing it or using `--once`, which drains the queue and exits; it is not a read-only inspection command.

On the coordinator, preview first. A remote dry run may inspect previously accepted batches over SSH but does not submit, fetch, publish, or make paid calls. Run the second command only when ready to approve the printed jobs; use the batch ID it reports for status and collection:

```bash
paper-extract --config paper-extract.toml sync --dry-run
paper-extract --config paper-extract.toml sync
paper-extract --config paper-extract.toml status --batch BATCH
paper-extract --config paper-extract.toml sync --fetch-only --batch BATCH
```

Remote `sync` transfers approved inputs with rsync over SSH and exits after durable acceptance; interrupted transfers resume and repeated acceptance is idempotent. `status` reads worker state without discovery or mutation. `--fetch-only` collects ready bundles without Zotero discovery, submission, or paid requests; omit `--batch` to collect from all known accepted batches. `sync --wait` submits normally and then observes and collects; disconnecting does not stop the worker. A later ordinary remote `sync` collects known ready bundles before proposing new work.

Collection downloads each ready bundle into hidden same-filesystem staging, verifies its complete portable manifest and artifacts, checks that the destination has not changed since approval, publishes it atomically, rebuilds the catalog, and sends a durable delivery acknowledgment. A conflict leaves the local destination and downloaded worker version intact for resolution. Missing previously delivered files are repaired from the retained worker bundle; changed or additional local files are treated as conflicts rather than overwritten.

The coordinator invokes `worker accept` over SSH to verify each whole batch before any job becomes runnable. For read-only diagnostics directly on the worker, use `paper-extract worker inspect --workspace /srv/paper-extract --batch BATCH --json`. An interrupted paid operation without a durable completion checkpoint requires a newly numbered approval before retrying.

If a saved card response failed validation and the validator has since changed, stop the runner while it is idle and recheck that exact job on the worker:

```bash
paper-extract worker revalidate-card --workspace /srv/paper-extract --job JOB_ID
```

This uses the retained conversion, original prompt snapshot and saved response. It makes no model requests and does not submit a retry. Restart the runner after the check. If the bundle is ready, use `sync --fetch-only --batch BATCH` on the coordinator. A response that still fails validation stays unpublished.

### Select an attachment and query the catalog

When an item has multiple PDF candidates, `sync` reports `multiple-pdf-candidates` until an explicit choice is persisted:

```bash
paper-extract --config paper-extract.toml select-attachment ITEM_KEY ATTACHMENT_KEY
```

The command validates both keys against one stable read-only Zotero snapshot and atomically updates the configured selections file. Every later scan revalidates the chosen attachment. If it disappears or becomes ineligible, the item returns to unresolved state rather than selecting another PDF.

`index` deliberately reconciles portable per-paper manifests and recognizable legacy output, then replaces the catalog. `sync` is the source-aware writer and also rebuilds the catalog after completing its pipeline. `search` and `list` strictly load and validate the existing catalog without discovery or writes. A Git-pulled catalog is therefore a durable offline snapshot even when the consumer has no local source state. A missing or malformed catalog is an error that directs the current writer to run `paper-extract index` or `paper-extract sync`.

`search --field` accepts `doi`, `arxiv`, `citation-key`, `zotero-key`, `title`, `author`, `venue`, `tag`, or `year`. Human output is the default; `search --json` returns ranked matches with state and resolved artifact paths. `list --format jsonl` emits resolved catalog records for agents, while `list --format tsv` emits directory, preview, title, authors, year, venue, identifiers, citation key, and state for external pickers.

The original stage-specific commands remain available:

```bash
paper-extract convert
paper-extract card
paper-extract results
```

Each stage-specific command skips complete work that already exists. `convert` rejects a same-named output directory without a matching portable manifest rather than treating partial or legacy output as complete. `card --force` regenerates existing cards. `results --force` rebuilds existing `results/` folders, including any manual curation. The standalone commands remain available for manual workflows, but `sync` publishes only complete bundles.

Run `paper-extract <command> --help` for all command options.

## Configuration

Pass a TOML file as a root option before the subcommand:

```bash
paper-extract --config paper-extract.toml convert
paper-extract --config paper-extract.toml card
paper-extract --config paper-extract.toml sync --dry-run
paper-extract --config paper-extract.toml search 'paper title'
```

Except for `worker`, `PAPER_EXTRACT_CONFIG` can select the file when `--config` is absent. There is no implicit home-directory or parent-directory search. See [`paper-extract.example.toml`](paper-extract.example.toml) for a generic example.

Only the following schema is accepted:

```toml
[paths]
pdfs = "papers/pdfs"
out = "papers/md"
catalog = "paper-library.jsonl"

[execution]
mode = "local"                 # "local" or "remote"

# Required when mode = "remote":
# [execution.remote]
# ssh_host = "worker.example.org"  # replace with your SSH destination
# workspace = "/srv/paper-extract"
# executable = "/home/worker/.local/bin/paper-extract"
# rsync_path = "/usr/local/bin/rsync"  # optional worker-side override

# Optional: uncomment both lines to enable local Zotero discovery.
# [zotero]
# attachment_selections = "attachment-selections.toml"

[convert]
mode = "fast"                 # "fast" or "balanced"
force_ocr = false
ocr_inline_math = true
highres_dpi = 192
use_llm = true
redo_inline_math = false
model = "google/gemini-3.5-flash"

[card]
model = "google/gemini-2.5-flash"
# context = "research-focus.md"  # optional; supply your own file
# prompt = "card-prompt.md"   # complete override; cannot be combined with context
```

Unknown sections and keys are rejected. Configured modes, value types, paths, models, and DPI are validated before marker or OpenAI is imported. `force` is deliberately CLI-only because persistent force settings could cause paid calls or erase curated output.

The presence of `[zotero]` enables all-library bibliographic discovery during `sync`; omitting the table keeps every command independent of ZotMD. `attachment_selections` names a private TOML file that stores validated parent-item-to-attachment choices for ambiguous items. ZotMD owns local API access and Zotero record parsing.

Omitting `[execution]` is equivalent to `mode = "local"`. A remote profile requires a non-empty SSH host and worker workspace; the workspace string is interpreted on the worker and is never resolved relative to the coordinator's config file. `sync --execution local|remote` overrides the mode for one invocation. Remote selection never falls back to local processing. The SSH alias must resolve through the user's SSH configuration, and the rsync executables on both hosts must support `--protect-args`. The optional remote `executable` defaults to `paper-extract`; set it to an absolute worker-side path when noninteractive SSH does not include the installation directory in `PATH`. The optional `rsync_path` defaults to `rsync`; set it to the worker-side rsync 3 path when noninteractive SSH resolves an incompatible system rsync.

Precedence is:

1. `--config` over `PAPER_EXTRACT_CONFIG` when selecting a file.
2. Explicit subcommand flags over TOML values.
3. TOML values over built-in defaults.
4. A process-level `OPENROUTER_API_KEY` over the selected `.env` file.

Relative paths in TOML resolve from the TOML file's directory. Built-in paper paths also resolve there when a config is selected, so that directory becomes the workspace root. Explicit CLI paths remain relative to the invocation directory.

Configurable booleans have positive and negative CLI forms. For example, `--ocr-inline-math` can override `false` in TOML, while `--no-ocr-inline-math` can override `true`.

## Agent skill

This repository ships a cross-tool `paper-library` skill in [`.claude/skills/paper-library`](.claude/skills/paper-library). The directory name identifies the shared source location; using the skill does not require Claude Code.

Keep a local clone so the skill can stay linked to the version you update. Install the [`zotero` extra](#installation) for all-library Zotero discovery, then copy and edit the example configuration:

```bash
git clone https://github.com/adbX/paper-extract.git
cd paper-extract
uv tool install --python 3.13 'paper-extract[zotero] @ git+https://github.com/adbX/paper-extract.git'
mkdir -p "$HOME/.config/paper-extract"
cp paper-extract.example.toml "$HOME/.config/paper-extract/paper-extract.toml"
export PAPER_EXTRACT_CONFIG="$HOME/.config/paper-extract/paper-extract.toml"
```

Set `PAPER_EXTRACT_CONFIG` in the environment that launches the agent. Paths in the copied TOML remain relative to its directory until you replace them. Uncomment `[zotero]` and its setting if you want Zotero discovery. Run `paper-extract sync --dry-run` to check discovery and planned paid stages, then `paper-extract sync` or `paper-extract index` to create the catalog.

OpenCode scans the Claude-compatible skill root, while Codex and OMP use the shared agents root. From the repository clone, deploy one direct link and one shared-root link:

```bash
mkdir -p "$HOME/.claude/skills" "$HOME/.agents/skills"
ln -s "$(pwd -P)/.claude/skills/paper-library" "$HOME/.claude/skills/paper-library"
ln -s "$HOME/.claude/skills/paper-library" "$HOME/.agents/skills/paper-library"
```

Add the following rule to the relevant project or global `AGENTS.md`:

```markdown
## Scholarly papers

Before web search or PDF retrieval for a scholarly paper, technical article, DOI, arXiv ID, or citation-key lookup, use the `paper-library` skill and search the configured local catalog. Fall back normally when `paper-extract`, `PAPER_EXTRACT_CONFIG`, or a usable local match is absent.
```

## Card Prompts

The packaged prompt produces a generic card with one to six distinct tags from its controlled vocabulary. Choose only tags that describe the paper; one accurate tag is sufficient.

To tailor the final synthesis section without changing the card schema, provide a UTF-8 research-context file:

```bash
paper-extract card --context research-focus.md
```

The file's text is inserted literally. Braces, Markdown fences, and pagination-shaped text are not interpreted.

To replace the complete system prompt, use:

```bash
paper-extract card --prompt card-prompt.md
```

`--prompt` and `--context` are mutually exclusive. Their TOML equivalents are `[card].prompt` and `[card].context`. Files must be regular, non-empty UTF-8 files. A full override is read unchanged and receives no interpolation or appended context.

## Local and cloud boundaries

When `[zotero]` is enabled, `sync` discovers papers through Zotero 10's local HTTP API and reads validated Zotero-managed PDFs in place. It does not send discovery requests or PDFs through Zotero's service or change Zotero records. Zotero's own synchronization settings are independent of paper-extract.

The default worker runs locally in the CLI process. PDF conversion runs marker on that machine, with one reusable converter per approved batch. When conversion cleanup is enabled, marker can send selected text blocks or page crops to the configured OpenRouter model. Card generation sends the complete converted paper Markdown to the selected model. Result harvesting, catalog indexing, search, and listing remain local. `sync --dry-run` reports the exact batch before approval; local mode makes no SSH connection and starts no persistent service.

In remote mode, discovery, approval, publication, catalog generation, and all Zotero access remain on the coordinator. The worker receives only approved content-addressed PDFs, prompt snapshots, jobs, and discovery provenance. Conversion and card credentials stay in the worker environment; they are never copied from the coordinator or written into a manifest. SSH supplies connection details through the user's existing configuration.

## Output

```text
paper-library.jsonl
papers/
├── pdfs/
└── md/
    └── <paper>/
        ├── <paper>.md
        ├── <paper>-card-<model>.md
        ├── <paper>_meta.json
        ├── <paper>_manifest.json
        └── results/
```

The portable `<paper>_manifest.json` is the single durable paper-to-artifact authority. It stores server-independent Zotero library and item identity, the selected attachment key, the processed PDF content hash, conversion and card provenance, and every artifact's relative path, size, and SHA-256. It excludes absolute paths, enclosure URIs, device numbers, and inode numbers. Local Zotero server and item versions appear only as discovery provenance and never participate in canonical identity.

Approved local work is staged under `<out>/.paper-extract-work/<job-id>/`, on the same filesystem as publication. The content-derived job freezes the document, stages, conversion recipe, card model, prompt hash, and request settings. Input bytes are verified before processing, and the full conversion, card, results, manifest, and references must validate before an atomic publish. `--no-card` or `--no-results` leaves useful work only in the hidden checkpoint until a later approved sync supplies the missing stage.

A card response is written to its checkpoint before validation. A malformed response leaves the conversion and exact response available for recovery; the next dry run discloses the paid retry, and a fresh prompt approval or `--yes` authorizes one new request. Successful publication removes the checkpoint and raw response. A failed refresh keeps the previous complete bundle in place and marks it stale until its validated replacement publishes.

Remote coordinator receipts and recoverable imports live under `<out>/.paper-extract-coordinator/`. Accepted contract files remain there without duplicate PDF objects. Downloads, prior bundles, and publication journals stay hidden until the import either succeeds or requires conflict resolution. The worker independently retains its queue, exact PDF and prompt objects, checkpoints, responses, complete bundles, acceptance receipts, and delivery receipts under its configured workspace.

Existing v1 `<paper>_paper.json` files are machine-local migration evidence, not a second active identity store. Check them against current item identity, attachment choice, PDF bytes, and bundle files without writing or making model calls:

```bash
paper-extract --config paper-extract.toml migration-check
paper-extract --config paper-extract.toml migration-check --paper PAPER_SLUG
```

The checker accepts unavailable historical card request fields as `legacy-observed` provenance while requiring exact source and artifact evidence. It never creates a manifest. Adopt one ready bundle with a separate explicit write:

```bash
paper-extract --config paper-extract.toml migration-adopt --paper PAPER_SLUG
```

Adoption repeats every check and atomically writes only the portable manifest. Rebuild the catalog separately after reviewing the adopted bundle.

The public repository ignores everything under `papers/`, the default generated catalog, local configuration, prompt and context files, legacy per-paper state, and interrupted transaction files because they are user data or can contain local paths.

## Development

From a clone of this repository, install the locked dependencies and run the public tests. No API keys, Zotero session, model requests, or SSH worker are needed:

```bash
uv sync --locked --python 3.13 --extra zotero
uv run --locked --extra zotero pytest
```

## License

[Apache-2.0](LICENSE). marker is licensed separately: its code uses Apache-2.0 and its model weights have their own licenses.
