from pathlib import Path

import pytest

from paper_extract.config import ConfigError, load_config


def write_config(tmp_path: Path, text: str) -> Path:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text(text, encoding="utf-8")
    return config_path


def test_no_config_preserves_relative_defaults() -> None:
    config = load_config(None)

    assert config.source is None
    assert config.paths.pdfs == "papers/pdfs"
    assert config.paths.out == "papers/md"
    assert config.paths.catalog == "paper-library.jsonl"
    assert config.convert.mode is None
    assert config.convert.ocr_inline_math is None
    assert config.convert.use_llm is True
    assert config.card.context is None
    assert config.card.prompt is None
    assert config.zotero is None
    assert config.execution.mode == "local"
    assert config.execution.remote is None


def test_public_example_uses_only_local_workspace_paths(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "paper-extract.example.toml"
    selected = write_config(tmp_path, example.read_text(encoding="utf-8"))
    config = load_config(str(selected))

    assert config.execution.mode == "local"
    assert config.execution.remote is None
    assert config.zotero is None
    assert Path(config.paths.pdfs).is_relative_to(tmp_path)
    assert Path(config.paths.out).is_relative_to(tmp_path)
    assert Path(config.paths.catalog).is_relative_to(tmp_path)


def test_config_loads_typed_values_and_resolves_paths(tmp_path: Path) -> None:
    config_path = write_config(
        tmp_path,
        """
[paths]
pdfs = "library/pdfs"
out = "library/md"
catalog = "library/catalog.jsonl"

[convert]
mode = "fast"
force_ocr = true
ocr_inline_math = true
highres_dpi = 300
use_llm = false
redo_inline_math = true
model = "provider/converter"

[card]
model = "provider/card"
context = "prompts/focus.md"

[zotero]
attachment_selections = "state/attachment-selections.toml"

[execution]
mode = "remote"

[execution.remote]
ssh_host = "paper-worker"
workspace = "/srv/paper-extract"
executable = "/home/worker/.local/bin/paper-extract"
rsync_path = "/opt/homebrew/bin/rsync"
""",
    )

    config = load_config(str(config_path))

    assert config.source == config_path.resolve()
    assert config.paths.pdfs == str((tmp_path / "library/pdfs").resolve())
    assert config.paths.out == str((tmp_path / "library/md").resolve())
    assert config.paths.catalog == str((tmp_path / "library/catalog.jsonl").resolve())
    assert config.convert.mode == "fast"
    assert config.convert.force_ocr is True
    assert config.convert.ocr_inline_math is True
    assert config.convert.highres_dpi == 300
    assert config.convert.use_llm is False
    assert config.convert.redo_inline_math is True
    assert config.convert.model == "provider/converter"
    assert config.card.model == "provider/card"
    assert config.card.context == str((tmp_path / "prompts/focus.md").resolve())
    assert config.zotero is not None
    assert config.zotero.attachment_selections == str(
        (tmp_path / "state/attachment-selections.toml").resolve()
    )
    assert config.execution.mode == "remote"
    assert config.execution.remote is not None
    assert config.execution.remote.ssh_host == "paper-worker"
    assert config.execution.remote.workspace == "/srv/paper-extract"
    assert config.execution.remote.executable == "/home/worker/.local/bin/paper-extract"
    assert config.execution.remote.rsync_path == "/opt/homebrew/bin/rsync"


def test_remote_executable_defaults_to_command_name(tmp_path: Path) -> None:
    config = load_config(
        str(
            write_config(
                tmp_path,
                "[execution.remote]\nssh_host = 'worker'\nworkspace = '/srv/worker'\n",
            )
        )
    )

    assert config.execution.remote is not None
    assert config.execution.remote.executable == "paper-extract"
    assert config.execution.remote.rsync_path == "rsync"


def test_config_defaults_become_workspace_relative(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, "")))

    assert config.paths.pdfs == str((tmp_path / "papers/pdfs").resolve())
    assert config.paths.out == str((tmp_path / "papers/md").resolve())
    assert config.paths.catalog == str((tmp_path / "paper-library.jsonl").resolve())


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("extra = true", "unknown key config.extra"),
        ("[paths]\nextra = 'x'", "unknown key paths.extra"),
        ("[convert]\nforce = true", "unknown key convert.force"),
        ("[paths]\ncatalog = ''", "paths.catalog must not be empty"),
        ("[convert]\nforce_ocr = 1", "convert.force_ocr must be true or false"),
        ("[convert]\nmode = 'slow'", "convert.mode must be 'balanced' or 'fast'"),
        ("[convert]\nmode = ['fast']", "convert.mode must be 'balanced' or 'fast'"),
        ("[convert]\nhighres_dpi = 0", "must be a positive integer"),
        ("[convert]\nmodel = '  '", "convert.model must not be empty"),
        ("[paths]\nout = ''", "paths.out must not be empty"),
        (
            "[card]\ncontext = 'focus.md'\nprompt = 'card.md'",
            "card.context and card.prompt are mutually exclusive",
        ),
        (
            "[card]\nOPENROUTER_API_KEY = 'secret'",
            "credentials are not allowed",
        ),
        ("[zotero]\nextra = true", "unknown key zotero.extra"),
        (
            "[zotero]\nattachment_selections = '  '",
            "zotero.attachment_selections must not be empty",
        ),
        (
            "[execution]\nmode = 'automatic'",
            "execution.mode must be 'local' or 'remote'",
        ),
        (
            "[execution]\nmode = 'remote'",
            "requires an \\[execution.remote\\] table",
        ),
        (
            "[execution.remote]\nextra = true",
            "unknown key execution.remote.extra",
        ),
        (
            "[execution]\nmode = 'remote'\n[execution.remote]\nssh_host = ''\nworkspace = '/srv/worker'",
            "execution.remote.ssh_host must not be empty",
        ),
        (
            "[execution.remote]\nssh_host = 'worker'\nworkspace = '/srv/worker'\nexecutable = ''",
            "execution.remote.executable must not be empty",
        ),
        (
            "[execution.remote]\nssh_host = 'worker'\nworkspace = '/srv/worker'\nrsync_path = ''",
            "execution.remote.rsync_path must not be empty",
        ),
    ],
)
def test_config_rejects_invalid_schema(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(str(write_config(tmp_path, text)))


def test_config_rejects_missing_and_malformed_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="config file not found"):
        load_config(str(tmp_path / "missing.toml"))
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(str(write_config(tmp_path, "[paths\n")))


def test_config_rejects_non_utf8(tmp_path: Path) -> None:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_bytes(b"[paths]\nout = '\xff'\n")

    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_config(str(config_path))


def test_symlinked_config_uses_selected_directory_as_workspace(tmp_path: Path) -> None:
    target_dir = tmp_path / "target"
    workspace_dir = tmp_path / "workspace"
    target_dir.mkdir()
    workspace_dir.mkdir()
    target = write_config(target_dir, "[paths]\nout = 'output'\n")
    selected = workspace_dir / "paper-extract.toml"
    selected.symlink_to(target)

    config = load_config(str(selected))

    assert config.source == selected.absolute()
    assert config.paths.out == str((workspace_dir / "output").resolve())
