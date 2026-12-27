# Set up paper-extract for one PDF

Help the user convert one PDF to Markdown, extract its tables and figures, and find the converted paper in a local catalog. Stop there. This example needs no API key, Zotero or remote worker.

## Choose the PDF and folder

Ask for the path to one local PDF and a new folder for the example. Use an empty folder, not an existing collection. Copy the PDF rather than moving or editing it. Do not upload the PDF, paste its contents into chat or send the converted paper to an external model.

Run the following commands in the new folder, in one Bash session. If your tool starts a new shell for each step, repeat the `unset` in each shell. Do not edit shell startup files or read keys from an existing `.env`.

```bash
unset PAPER_EXTRACT_CONFIG OPENROUTER_API_KEY
command -v paper-extract
```

## Check the installation

If `paper-extract` is already available, use `paper-extract --help` and `paper-extract convert --help` to check that it supports the commands below. If it does not, ask before replacing it.

If it is missing, explain that [uv](https://docs.astral.sh/uv/) will install the command from GitHub with Python 3.13. Check `command -v uv` first. If uv is missing, help the user install it with their permission. Confirm before installing software.

```bash
uv tool install --python 3.13 \
  --with torch==2.12.1 --with torchvision==0.27.1 \
  'git+https://github.com/adbX/paper-extract.git'
paper-extract --help
```

Keep both `--with` options. With PyTorch 2.16.0 the layout engine fails because `torch.jit.script` is missing. If an existing installation fails this way, explain the version conflict and ask before reinstalling.

Tell the user that the first conversion downloads several gigabytes of model weights unless they are already cached. Confirm they want to proceed before starting the download.

## Convert the copy

Set `PDF` to the absolute path the user chose. Check that it names a readable file. Run these steps in order, stopping if a command fails or reports `FAILED` or a nonzero `failed` count.

```bash
mkdir -p papers/pdfs
cp "$PDF" papers/pdfs/example.pdf
paper-extract convert --mode fast --no-use-llm
paper-extract results
paper-extract index
paper-extract search example --field title
```

Keep `--no-use-llm` even if the user already has an OpenRouter key. Do not run `card` or `sync` or ask for credentials.

## Check the result

- Confirm the search returns `example` and points to `papers/md/example/example.md` in the new folder. Check that the file is readable and nonempty. A successful exit alone does not mean the search found anything.
- Expect `example [unresolved]` because this run skips cards. If the files are present, don't treat that label as a failure or try to remove it by generating a card.
- Check that `paper-library.jsonl` and `papers/md/example/results/INDEX.md` exist. Report the number of items and any coverage warnings. A PDF without tables or figures can have an empty list.
- Show the search result and give the user the paths to the converted paper, the tables and figures, and the catalog. If a check failed, say which step failed and what to fix instead of reporting success.

Offer to help with cards, a Zotero preview or the `paper-library` search skill. Wait for the user to choose before doing any of them.
