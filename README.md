# paper-extract

`paper-extract` converts scientific papers from PDF to Markdown, saves tables and figures as separate files, and builds a searchable catalog.

```text
papers/
├── pdfs/example.pdf
└── md/example/
    ├── example.md
    ├── …
    └── results/
        ├── INDEX.md
        └── table-01.md
paper-library.jsonl
```

[Agent setup](#set-up-with-an-agent) | [Reference](#reference) | [Blog post](https://adhi.dev/writing/paper-extract)

## Try one PDF

Install with [uv](https://docs.astral.sh/uv/). You don't need an API key or Zotero for this example.

```bash
uv tool install --python 3.13 'git+https://github.com/adbX/paper-extract.git'
```

In an empty folder, start a new Bash session and copy in one PDF. Replace `/path/to/paper.pdf` with its path.

```bash
unset PAPER_EXTRACT_CONFIG  # Use this folder for the example
mkdir -p papers/pdfs
cp "/path/to/paper.pdf" papers/pdfs/example.pdf
```

[Marker](https://github.com/datalab-to/marker) downloads several gigabytes of model weights on the first run. These commands process the PDF locally:

```bash
paper-extract convert --mode fast --no-use-llm  # Convert the PDF to Markdown
paper-extract results                           # Save tables and figures
paper-extract index                             # Build the catalog
paper-extract search example --field title      # Find the converted paper
```

Check that `convert` reports `converted=1` and `failed=0`. If conversion failed, [check the installation](#model-setup) before continuing. The catalog uses the filename without `.pdf` as the title. The last command prints the path to the converted paper:

```text
example [unresolved]
  …/papers/md/example/example.md
```

Here `unresolved` means you skipped the card, an optional summary of the paper. You can already read `example.md` and open `results/INDEX.md` to find the extracted tables and figures.

## Set up with an agent

Paste this into a coding agent that can run commands on your computer. If it can't open the link, paste the [setup instructions](docs/agent-setup.md) instead.

```text
Help me set up paper-extract for one PDF. Read these instructions first:
https://raw.githubusercontent.com/adbX/paper-extract/main/docs/agent-setup.md
Ask which PDF and folder to use. Run the local example without paid calls.
Show me the search result and where to find the converted paper.
```

## What else you can do

[Add cards](#cards) with summaries that cite sections and pages of the PDF. Set `OPENROUTER_API_KEY` first. Each request sends the full converted paper through [OpenRouter](https://openrouter.ai/) and may incur charges.

The default card model has changed. `card` can request a second paid card for a paper that already has one from another model, even without `--force`. `sync` keeps existing cards when only the model changes.

```bash
paper-extract card
paper-extract index
```

[Preview a Zotero sync](#zotero-setup) after installing the Zotero extra and enabling the local API. Check the proposed conversions, paid cards and unresolved items before you approve any work.

```bash
paper-extract --config paper-extract.toml sync --dry-run
```

[Let an agent find a paper](#search-skill) in your catalog before searching the web. Each match gives the path to the converted paper in `record.artifacts.markdown`.

```bash
paper-extract search example --field title --json
```

## Reference

Run `paper-extract --help` to list commands. Use `-h` or `--help` after any command, including `paper-extract worker run --help`, to see its options.

### Setup and configuration

<details>
<summary><code>--config</code> Select a folder and settings</summary>

```bash
paper-extract --config paper-extract.toml convert --no-use-llm
paper-extract --config paper-extract.toml search example
```

Put `--config PATH` before the command. It overrides `PAPER_EXTRACT_CONFIG`. Without either, commands use the current folder and built-in defaults. They don't search for a config file. `worker` ignores `PAPER_EXTRACT_CONFIG`.

Start with the [example TOML](paper-extract.example.toml). Command options override TOML values, which override the defaults below. Omit any settings you don't need. Unknown keys are errors.

| TOML key | Default or accepted values |
|---|---|
| `paths.pdfs` | `papers/pdfs` |
| `paths.out` | `papers/md` |
| `paths.catalog` | `paper-library.jsonl` |
| `convert.mode` | Marker chooses by device. Set `fast` or `balanced` to override. |
| `convert.force_ocr` | `false` |
| `convert.ocr_inline_math` | Marker chooses by mode. Set `true` or `false` to override. |
| `convert.highres_dpi` | Marker uses `192`. Set a positive integer to override. |
| `convert.use_llm` | `true` for cleanup with an API key |
| `convert.redo_inline_math` | `false` |
| `convert.model` | `google/gemini-3.5-flash` |
| `card.model` | `google/gemini-3.8-flash` |
| `card.context` | Optional path to research interests |
| `card.prompt` | Optional path to a replacement prompt, instead of `card.context` |
| `zotero.attachment_selections` | `attachment-selections.toml` when `[zotero]` is present |
| `execution.mode` | `local` by default, or `remote` |
| `execution.remote.ssh_host` | SSH destination, required in `[execution.remote]` |
| `execution.remote.workspace` | Folder on the worker, required in `[execution.remote]` |
| `execution.remote.executable` | `paper-extract` |
| `execution.remote.rsync_path` | `rsync` |

The config file's folder is the starting point for relative paths in TOML and for the default paths. Paths you pass on the command line start in the current folder. The worker interprets its own paths.

</details>

<a name="model-setup"></a>

<details>
<summary>Python, Marker and OpenRouter</summary>

The package requires Python 3.13 or later. If an older installation reports that `torch.jit.script` is missing, add `--reinstall` to the [base](#try-one-pdf) or [Zotero](#zotero-setup) install command and run it again.

Marker 2.0.0 reuses weights in `~/.cache/huggingface`. On Apple Silicon, install `llama.cpp` if you use Marker's vision model:

```bash
brew install llama.cpp
```

For paid requests, set `OPENROUTER_API_KEY` in the environment or a private `.env` beside the selected config file. Without a config, put `.env` in the current folder. The environment takes precedence. Never put a key in TOML. For remote processing, set the key on the worker.

| Operation | What goes to OpenRouter |
|---|---|
| Conversion with LLM cleanup | Selected text or page images. Marker may make several requests per PDF. |
| Card generation | The full converted paper and the prompt, including any research context |
| `results`, `index`, `search`, `list` | Nothing. These commands run offline. |

Use `convert --no-use-llm` to keep conversion local even with a key set. To disable cleanup for `sync` too, set `use_llm = false` under `[convert]`. This does not disable cards.

</details>

<a name="zotero-setup"></a>

<details>
<summary>Zotero setup and eligible PDFs</summary>

Install this variant instead of the base command. It includes [ZotMD](https://github.com/adbX/zotmd) 0.6 from PyPI.

```bash
uv tool install --python 3.13 \
  'paper-extract[zotero] @ git+https://github.com/adbX/paper-extract.git'
```

Open Zotero 10 and enable its local API in **Settings → Advanced**. Add this section to `paper-extract.toml` in your working folder:

```toml
[zotero]
attachment_selections = "attachment-selections.toml"
```

Run the [preview](#what-else-you-can-do) with Zotero open. `sync` checks all top-level bibliographic items in your Zotero library except those in the trash. It skips standalone notes and attachments. Each paper needs a citation key and a Zotero-managed PDF stored on this computer.

`paper-extract` doesn't change Zotero, download attachments or need a Zotero web API key. Linked or unavailable PDFs remain unresolved. For multiple PDFs, use `select-attachment` under [Update a collection](#update-a-collection). Omit `[zotero]` to use only files in the input folder.

</details>

### Convert PDFs

<details>
<summary><code>convert</code> Turn PDFs into Markdown</summary>

`paper-extract convert [options]` reads `*.pdf` directly inside the input folder. It doesn't search subfolders. With a key, cleanup can send text and images to OpenRouter. Without a key, `convert` warns and skips cleanup.

```bash
paper-extract convert --pdfs drafts --out converted --mode fast --no-use-llm
```

| Option | Effect |
|---|---|
| `--pdfs DIR`, `--out DIR` | Read `papers/pdfs` and write `papers/md` by default. |
| `--mode MODE` | `fast` uses CPU detectors. `balanced` uses a vision model for layout. Marker defaults to `balanced` on CUDA and `fast` on CPU or Apple Silicon. |
| `--force-ocr`, `--no-force-ocr` | Recognize text on every page. By default Marker uses the PDF text when usable. |
| `--ocr-inline-math`, `--no-ocr-inline-math` | Recognize equations inside lines of text. On by default in `balanced`, off in `fast`. |
| `--highres-dpi N` | Resolution of saved figures and page crops, in dots per inch. Positive integer, normally `192`. |
| `--use-llm`, `--no-use-llm` | Enable or disable model cleanup. On by default with a key. |
| `--redo-inline-math`, `--no-redo-inline-math` | Revisit inline equations during cleanup. Off by default. |
| `--model ID` | OpenRouter cleanup model. See [defaults](#setup-and-configuration). |

`My Paper.pdf` becomes `my-paper/my-paper.md` under the output folder. The paper's folder also holds images, Marker metadata and a `_manifest.json` file that ties the output to the PDF. Keep those files together. In the converted paper, `{0}` marks the start of PDF page 1.

`convert` skips matching conversions. If two names map to the same folder, rename one PDF. If a folder lacks matching files or a manifest, inspect it before choosing another output path. For a changed PDF, see `sync --refresh-changed` under [Update a collection](#update-a-collection).

</details>

<details>
<summary><code>results</code> Save tables and figures</summary>

`paper-extract results [--out DIR] [--force]` reads converted papers under `papers/md` by default. It skips existing `results/` folders. **`--force` replaces those folders, including your edits.**

```bash
paper-extract results --out converted
```

Open `results/INDEX.md` in the paper's folder. It lists the files and flags captions with no matching table or figure. The Page column counts from zero, like the page markers. The index can list zero items.

- `table-01.md` holds a table and its caption, if present.
- `figure-01.jpeg` keeps the image format. `figure-01.caption.md` holds its caption.
- `figure-p00-1.jpeg` uses the page marker and position when there's no usable figure number.

This command works from the converted paper. If a table is missing, compare the converted paper with the PDF before rerunning extraction.

</details>

<a name="cards"></a>

<details>
<summary><code>card</code> Summarize converted papers with sources</summary>

`paper-extract card [--out DIR] [--model ID] [--context FILE | --prompt FILE] [--force]` requires `OPENROUTER_API_KEY`. It prints the model, the number of planned paid requests and how many of those papers have cards from other models. Requests start without an approval prompt.

```bash
paper-extract card --context research-focus.md
```

- `--out DIR` reads and writes under `papers/md` by default.
- `--model ID` selects an OpenRouter model. The default is in [Setup and configuration](#setup-and-configuration).
- `--context FILE` inserts your research interests into the [packaged prompt](src/paper_extract/prompts/card.md) for the “Reusable for My Research” section.
- `--prompt FILE` replaces the whole prompt. Keep the required headings, `Source:` lines and one to six distinct tags from the prompt's list. Both file options require nonempty UTF-8 text. Choose only one.
- `--force` requests and replaces existing cards for the selected model, even if only the prompt changed.

A card such as `example-card-gemini-3.8-flash.md` sits beside the converted paper. Use its `Source:` lines to check claims against the PDF. The tool checks the format, not whether a claim is true. Run `paper-extract index` after adding cards. If there is no card for the selected model, the catalog can still point to an older card.

</details>

### Find papers

<details>
<summary><code>index</code> Rebuild the local catalog</summary>

```bash
paper-extract index
```

There are no command-specific options. `index` reads manifests and recognizable older folders under `paths.out` and replaces `paths.catalog` if the records changed. Run it after standalone commands or if the catalog is missing or invalid. Use the machine with the converted papers, not one with only a copy of the catalog.

`sync` updates the catalog itself. `search` and `list` only read it. Neither checks whether the source PDFs have changed since the last sync.

</details>

<details>
<summary><code>search</code> Find papers by metadata</summary>

`paper-extract search QUERY [--field FIELD] [--json]` searches metadata, not the full text. Without `--field`, it searches all fields. Exact matches come before prefixes, then partial matches.

```bash
paper-extract search '10.1098/rsta.2020.0069' --field doi --json
```

Fields: `doi`, `arxiv`, `citation-key`, `zotero-key`, `title`, `author`, `venue`, `tag`, `year`. The DOI example needs a catalog record with that DOI, such as one from Zotero.

The default output points to a card when available, otherwise to the converted paper. `--json` returns an array of matches with `score`, `matched_fields` and `record`. Lower scores rank first. No matches gives `[]`.

Check `record.state.converted` and `record.artifacts.markdown` before reading. Paths in `record.artifacts` are absolute. `preferred_card` favors the configured card model when available. `results` lists the extracted files.

| State | Meaning |
|---|---|
| `ready` | No issues recorded. |
| `inactive` | The last full sync no longer found this source. |
| `source-unavailable` | The source PDF wasn't available. A previous conversion can still be readable. |
| `stale` | The PDF changed. The converted paper may be out of date. |
| `unresolved` | A source or file is missing or invalid. A manual PDF without a card can still have a usable converted paper. |

</details>

<details>
<summary><code>list</code> Export the catalog</summary>

`paper-extract list [--format human|jsonl|tsv]` lists every record. The default is `human`, as in `search`.

```bash
paper-extract list --format tsv
```

`jsonl` writes one JSON record per line with resolved paths. `tsv` writes tab-separated rows without a header: folder, preview path (card or converted paper), title, authors, year, venue, identifiers, citation key and state.

</details>

<a name="search-skill"></a>

<details>
<summary>Install the <code>paper-library</code> search skill</summary>

Use the [skill](.claude/skills/paper-library/SKILL.md) with an existing catalog. Zotero is optional. In the folder where you ran `index`, create an empty `paper-extract.toml` if you used the default paths. Otherwise use the config that built the catalog.

```bash
touch paper-extract.toml
export PAPER_EXTRACT_CONFIG="$PWD/paper-extract.toml"
paper-extract list
```

Set `PAPER_EXTRACT_CONFIG` in the environment that launches your agent. Keep a clone of the repository for the skill. Skip the clone if you already have one. From the clone, create only the links you need.

```bash
git clone https://github.com/adbX/paper-extract.git
cd paper-extract
mkdir -p "$HOME/.claude/skills" "$HOME/.agents/skills"
ln -s "$PWD/.claude/skills/paper-library" "$HOME/.claude/skills/paper-library"
ln -s "$HOME/.claude/skills/paper-library" "$HOME/.agents/skills/paper-library"
```

Claude Code and OpenCode can read the first location. Codex and OMP use the second. Add this instruction to your agent's project or global rules:

```text
Use the paper-library skill to search the local catalog before looking
for a paper online. If the tool, config or converted paper is missing,
use your usual search. Don't update the catalog or generate cards unless asked.
```

</details>

### Update a collection

<details>
<summary><code>sync</code> Preview or apply changes</summary>

`paper-extract sync [options]` checks the input folder and, if [configured](#zotero-setup), your Zotero library. If both contain an identical PDF, it prefers Zotero. A full sync marks sources it no longer finds inactive without deleting their files.

```bash
paper-extract sync --dry-run --source-id manual:papers/pdfs/example.pdf
```

Check `paid-cards`, cleanup settings and any retries. A normal `sync` asks before processing. It converts new PDFs, adds missing cards and extracts missing tables and figures. Paid steps use the [OpenRouter settings](#setup-and-configuration). Use `--dry-run` if you don't want any changes to files or the catalog.

During local `sync`, `[3/7] lee-2025` identifies the third of seven approved jobs. Each progress line names the paper and step. Each attempted job ends with its outcome and elapsed time. `CHECKPOINTED` means the work is saved but the paper isn't ready to publish.

| Option | Effect |
|---|---|
| `--dry-run` | Show the work without writing, loading models or making paid calls. Remote mode can check earlier batches over SSH. |
| `--source-id ID` | Limit work to an exact identifier. Repeat for multiple papers. A Zotero ID looks like `zotero:user:123:ABCD1234`. The scan still checks Zotero. Unselected sources keep their state. |
| `--refresh-changed` | Replace stale files only after the new conversion, card and extracted files pass validation. |
| `--no-card` | Skip cards. This does **not** turn off paid conversion cleanup. |
| `--no-results` | Skip table and figure extraction. |
| `--yes` | Approve this run's processing, including paid calls, without prompting. Required for unattended processing. |
| `--execution local` | Run here, even if the config names a worker. No SSH connection. |
| `--execution remote` | Use the [configured worker](#run-on-another-machine). Never fall back to local processing. |
| `--wait` | Follow a new remote batch and collect files as they become ready. Incompatible with `--dry-run`. |
| `--fetch-only` | Collect ready remote files without discovering papers or submitting work. Don't combine with preview, processing, approval, scope or wait options. |
| `--batch ID` | With `--fetch-only`, collect just this batch. Otherwise collection covers all known batches. |

`sync` makes a new paper's folder visible only when the converted paper, card and `results/INDEX.md` are all ready. Skipping a step can leave work under `paths.out/.paper-extract-work/` until a later sync finishes it. For visible files without cards, use [the standalone commands](#try-one-pdf).

Paid requests don't retry automatically. If a step fails or the provider's response is uncertain, preview again before approving another attempt. A failed refresh leaves the previous files in place.

If OpenRouter reports that no provider serves the card model, `card` and local `sync` skip later papers that need a new request to that model. They report `model-skipped` and exit with an error. Choose a [supported model](https://openrouter.ai/models) under `[card]` in your config and preview `sync --dry-run` again. Local sync reuses completed conversions for unchanged PDFs.

</details>

<details>
<summary><code>select-attachment</code> Pick a Zotero PDF</summary>

For `multiple-pdf-candidates`, supply the parent item's key first and the PDF attachment's key second. Replace the example keys with yours.

```bash
paper-extract --config paper-extract.toml select-attachment ABCD1234 EFGH5678
```

This checks both keys against Zotero and saves your choice in `attachment_selections`, not in Zotero. If that PDF becomes unavailable, `sync` reports the item as unresolved rather than choosing another PDF.

</details>

### Run on another machine

<details>
<summary>Set up SSH, submit a batch and collect the files</summary>

The computer with your PDFs is the coordinator. It handles Zotero, approval and the catalog. The worker receives the approved PDFs, prompts and job metadata over SSH. It keeps copies of the inputs and output. Use a machine you trust.

Install the same `paper-extract` revision and Marker version on both computers, plus OpenSSH and rsync 3 with `--protect-args`. Only the coordinator needs the Zotero extra. Check that SSH works without a prompt. On the coordinator, add this to `paper-extract.toml`, replacing the host and worker folder:

```toml
[execution]
mode = "remote"

[execution.remote]
ssh_host = "paper-worker"
workspace = "/srv/paper-extract"
```

Use an absolute folder writable by the SSH and worker accounts. If the SSH session can't find the commands, set `executable` and `rsync_path` to their absolute paths on the worker.

Start [one runner](#worker-run) on the worker. Preview on the coordinator. To send the batch, run the second command and approve the jobs it lists:

```bash
paper-extract --config paper-extract.toml sync --dry-run
paper-extract --config paper-extract.toml sync
```

Once the worker accepts the batch, you can disconnect. Use the returned batch ID in place of `BATCH`:

```bash
paper-extract --config paper-extract.toml status --batch BATCH
paper-extract --config paper-extract.toml sync --fetch-only --batch BATCH
```

A later remote `sync` collects ready files before proposing new work. Collection verifies each paper's files, updates the catalog and confirms delivery. It can restore missing files but won't overwrite local edits. On conflict, compare the paper's folder with the download under `.paper-extract-coordinator/imports/` in the output folder. Preserve your changes separately before restoring the expected files and collecting again.

If the worker lacks a previous local conversion needed for a card or table extraction, finish that paper with `--execution local`.

</details>

<details>
<summary><code>status</code> Check a remote batch from the coordinator</summary>

`paper-extract status --batch ID [--json]` requires a remote profile. It reads the worker's counts without scanning sources or downloading files. Add `--json` for individual jobs and their IDs.

```bash
paper-extract --config paper-extract.toml status --batch BATCH --json
```

`queued` and `running` mean work remains. Collect `ready` files. For `incomplete`, check skipped stages. For `failed` or `uncertain`, inspect the job before approving a retry.

</details>

<a name="worker-run"></a>

<details>
<summary><code>worker run</code> Process queued jobs</summary>

`paper-extract worker run --workspace DIR [--once] [--poll-seconds N]` runs one process per workspace. Submission doesn't start it. For the example, create a readable `/srv/paper-extract/worker.toml` on the worker. It can be empty. Put credentials for paid work in the worker's environment or `/srv/paper-extract/.env`.

```bash
paper-extract --config /srv/paper-extract/worker.toml worker run --workspace /srv/paper-extract
```

Leave it running or use a service manager. `--poll-seconds` sets the idle interval to a positive number of seconds, default `2`. `--once` processes the queue and exits. It can make paid calls. Stop the existing runner before starting another.

</details>

<details>
<summary><code>worker inspect</code> Read the queue</summary>

`paper-extract worker inspect --workspace DIR [--batch ID] [--json]` shows all batches unless you name one. It doesn't change the queue. `--json` prints compact JSON instead of indented JSON.

```bash
paper-extract worker inspect --workspace /srv/paper-extract --batch BATCH --json
```

</details>

<details>
<summary><code>worker revalidate-card</code> Recheck a saved response</summary>

If a card failed validation and the validation rules have changed, stop the runner while idle. Use the failed job's ID, not the batch ID.

```bash
paper-extract worker revalidate-card --workspace /srv/paper-extract --job JOB_ID
```

This rechecks the saved response against the original prompt and conversion. Restart the runner. If the job is ready, collect it with `sync --fetch-only`. An invalid response stays on the worker.

</details>

<details>
<summary><code>worker accept</code> Queue a batch</summary>

The coordinator runs this over SSH after uploading the batch. Both paths are on the worker. Don't run it to check status: acceptance lets the runner start paid work.

```bash
paper-extract worker accept --workspace /srv/paper-extract --batch-dir /srv/paper-extract/incoming/BATCH
```

The worker checks the whole batch before queuing any jobs and prints a JSON receipt. Accepting the same batch again doesn't duplicate jobs.

</details>

<details>
<summary><code>worker acknowledge</code> Record delivery</summary>

The coordinator sends a delivery receipt on standard input after collecting a paper. The worker records it and returns the receipt without deleting the files. The equivalent command with a saved receipt is:

```bash
paper-extract worker acknowledge --workspace /srv/paper-extract < delivery.json
```

</details>

### Adopt older files

<details>
<summary><code>migration-check</code> Check older folders without changing them</summary>

`paper-extract migration-check [--paper SLUG]` checks folders with a `_paper.json` file but no `_manifest.json`. Omit `--paper` to check all of them. `SLUG` is the paper's folder name.

```bash
paper-extract --config paper-extract.toml migration-check --paper example
```

The check compares the current source, selected PDF and files with the old record. It prints `READY` or `BLOCKED` with the reasons. It makes no model requests and exits with status `1` if any folder is blocked.

</details>

<details>
<summary><code>migration-adopt</code> Write a manifest for one verified folder</summary>

For a folder marked `READY`, pass its name with `--paper`. Adoption repeats the checks and writes only the manifest. Rebuild the catalog separately.

```bash
paper-extract --config paper-extract.toml migration-adopt --paper example
paper-extract --config paper-extract.toml index
```

</details>

<details>
<summary>Run the tests from a clone</summary>

The tests don't need an API key, a running Zotero instance or an SSH worker.

```bash
uv sync --locked --python 3.13 --extra zotero
uv run --locked --extra zotero pytest
```

</details>

`paper-extract` uses the [Apache License 2.0](LICENSE). [Marker](https://github.com/datalab-to/marker) licenses its code and model weights separately.
