import builtins
import json
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

import paper_extract
from paper_extract import convert, results


def test_no_config_results_dispatch_preserves_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PAPER_EXTRACT_CONFIG", raising=False)
    monkeypatch.setattr(results, "run", lambda **kwargs: called.update(kwargs))

    paper_extract.main(["results"])

    assert called == {"out_dir": "papers/md", "force": False}


def test_config_values_and_cli_overrides_reach_convert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text(
        """
[paths]
pdfs = "configured/pdfs"
out = "configured/md"

[convert]
mode = "fast"
force_ocr = true
ocr_inline_math = true
highres_dpi = 240
use_llm = false
redo_inline_math = true
model = "provider/configured"
""",
        encoding="utf-8",
    )
    called = {}
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    monkeypatch.chdir(invocation)
    monkeypatch.setenv("OPENROUTER_API_KEY", "process-key")
    monkeypatch.setattr(convert, "run", lambda **kwargs: called.update(kwargs))

    paper_extract.main(
        [
            "--config",
            str(config_path),
            "convert",
            "--pdfs",
            "cli-pdfs",
            "--no-force-ocr",
            "--no-ocr-inline-math",
            "--use-llm",
            "--no-redo-inline-math",
            "--model",
            "provider/cli",
        ]
    )

    assert called == {
        "pdfs_dir": "cli-pdfs",
        "out_dir": str((tmp_path / "configured/md").resolve()),
        "mode": "fast",
        "force_ocr": False,
        "ocr_inline_math": False,
        "highres_dpi": 240,
        "use_llm": True,
        "redo_inline_math": False,
        "model": "provider/cli",
        "api_key": "process-key",
        "workspace_dir": str(tmp_path),
    }


def test_cli_config_overrides_environment_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_config = tmp_path / "env.toml"
    env_config.write_text("[paths]\nout = 'env-output'\n", encoding="utf-8")
    cli_config = tmp_path / "cli.toml"
    cli_config.write_text("[paths]\nout = 'cli-output'\n", encoding="utf-8")
    called = {}
    monkeypatch.setenv("PAPER_EXTRACT_CONFIG", str(env_config))
    monkeypatch.setattr(results, "run", lambda **kwargs: called.update(kwargs))

    paper_extract.main(["--config", str(cli_config), "results"])

    assert called["out_dir"] == str((tmp_path / "cli-output").resolve())


def test_environment_selects_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text("[paths]\nout = 'configured-output'\n", encoding="utf-8")
    called = {}
    monkeypatch.setenv("PAPER_EXTRACT_CONFIG", str(config_path))
    monkeypatch.setattr(results, "run", lambda **kwargs: called.update(kwargs))

    paper_extract.main(["results"])

    assert called["out_dir"] == str((tmp_path / "configured-output").resolve())


@pytest.mark.parametrize("use_config", [False, True])
def test_dotenv_is_loaded_from_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_config: bool
) -> None:
    workspace = tmp_path / "workspace"
    invocation = tmp_path / "invocation"
    workspace.mkdir()
    invocation.mkdir()
    config_path = workspace / "paper-extract.toml"
    config_path.write_text("", encoding="utf-8")
    dotenv_dir = workspace if use_config else invocation
    (dotenv_dir / ".env").write_text("OPENROUTER_API_KEY=file-key\n", encoding="utf-8")
    called = {}
    monkeypatch.chdir(invocation)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("PAPER_EXTRACT_CONFIG", raising=False)
    monkeypatch.setattr(convert, "run", lambda **kwargs: called.update(kwargs))
    argv = ["--config", str(config_path), "convert"] if use_config else ["convert"]

    paper_extract.main(argv)

    assert called["api_key"] == "file-key"


def test_process_key_overrides_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("OPENROUTER_API_KEY=file-key\n", encoding="utf-8")
    called = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "process-key")
    monkeypatch.setattr(convert, "run", lambda **kwargs: called.update(kwargs))

    paper_extract.main(["convert"])

    assert called["api_key"] == "process-key"


def test_convert_without_key_warns_and_disables_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(convert, "run", lambda **kwargs: called.update(kwargs))

    paper_extract.main(["convert"])

    assert called["use_llm"] is False
    assert capsys.readouterr().err.count("OPENROUTER_API_KEY not set") == 1


def test_card_cli_selection_overrides_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "paper-extract.toml"
    config_path.write_text("[card]\nprompt = 'configured.md'\n", encoding="utf-8")
    called = {}
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        "paper_extract.card.run", lambda **kwargs: called.update(kwargs)
    )

    paper_extract.main(
        ["--config", str(config_path), "card", "--context", "cli-context.md"]
    )

    assert called["prompt_path"] is None
    assert called["context_path"] == "cli-context.md"


def test_card_without_key_stops_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def fake_run(**kwargs: object) -> None:
        nonlocal called
        called = True

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr("paper_extract.card.run", fake_run)

    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY not set"):
        paper_extract.main(["card"])

    assert called is False


def test_invalid_config_stops_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "invalid.toml"
    config_path.write_text("[convert]\nforce = true\n", encoding="utf-8")
    called = False

    def fake_run(**kwargs: object) -> None:
        nonlocal called
        called = True

    monkeypatch.setattr(convert, "run", fake_run)

    with pytest.raises(SystemExit, match="unknown key convert.force"):
        paper_extract.main(["--config", str(config_path), "convert"])

    assert called is False


def test_catalog_commands_reconcile_from_unrelated_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    paper_dir = workspace / "papers" / "md" / "legacy-paper"
    invocation = tmp_path / "invocation"
    paper_dir.mkdir(parents=True)
    invocation.mkdir()
    (paper_dir / "legacy-paper.md").write_text("# Legacy Paper\n", encoding="utf-8")
    config = workspace / "paper-extract.toml"
    config.write_text(
        '[paths]\nout = "papers/md"\ncatalog = "paper-library.jsonl"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(invocation)

    paper_extract.main(["--config", str(config), "index"])
    indexed = capsys.readouterr().out
    assert "Indexed 1 papers" in indexed
    assert (workspace / "paper-library.jsonl").is_file()

    paper_extract.main(
        [
            "--config",
            str(config),
            "search",
            "legacy-paper",
            "--field",
            "title",
            "--json",
        ]
    )
    search_output = json.loads(capsys.readouterr().out)
    assert search_output[0]["matched_fields"] == ["title"]
    assert search_output[0]["record"]["artifacts"]["directory"] == str(paper_dir)

    paper_extract.main(["--config", str(config), "list", "--format", "jsonl"])
    jsonl_record = json.loads(capsys.readouterr().out)
    assert jsonl_record["artifacts"]["directory"] == str(paper_dir)

    paper_extract.main(["--config", str(config), "list", "--format", "tsv"])
    assert capsys.readouterr().out.split("\t", 1)[0] == str(paper_dir)


def test_search_rejects_unknown_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit, match="unsupported search field"):
        paper_extract.main(["search", "paper", "--field", "abstract"])


def test_base_catalog_command_does_not_import_zotmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_import = builtins.__import__

    def block_zotmd(name: str, *args: object, **kwargs: object):
        if name == "zotmd":
            raise AssertionError("base command imported optional ZotMD")
        return original_import(name, *args, **kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(builtins, "__import__", block_zotmd)

    paper_extract.main(["index"])

    assert (tmp_path / "paper-library.jsonl").read_bytes() == b""


def test_zotero_sync_without_extra_prints_exact_install_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "paper-extract.toml"
    config.write_text("[zotero]\ntag = 'paper-extract'\n", encoding="utf-8")
    original_import = builtins.__import__

    def hide_zotmd(name: str, *args: object, **kwargs: object):
        if name == "zotmd":
            raise ModuleNotFoundError("No module named 'zotmd'", name="zotmd")
        return original_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "zotmd", raising=False)
    monkeypatch.setattr(builtins, "__import__", hide_zotmd)

    with pytest.raises(
        SystemExit,
        match=(
            r"uv tool install 'paper-extract\[zotero\] @ "
            r"git\+https://github.com/adbX/paper-extract.git'"
        ),
    ):
        paper_extract.main(["--config", str(config), "sync", "--dry-run"])


def test_zotero_sync_calls_public_provider_with_configured_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "paper-extract.toml"
    config.write_text("[zotero]\ntag = 'reading-list'\n", encoding="utf-8")
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "zotmd",
        SimpleNamespace(iter_papers=lambda **kwargs: calls.append(kwargs) or ()),
    )

    paper_extract.main(["--config", str(config), "sync", "--dry-run"])

    assert calls == [{"tag": "reading-list"}]
    assert "convert=0" in capsys.readouterr().out
