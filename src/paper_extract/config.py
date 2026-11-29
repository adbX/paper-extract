"""Load and validate paper-extract workspace configuration."""

from dataclasses import dataclass
from pathlib import Path
import tomllib


DEFAULT_MODEL = "google/gemini-2.5-flash"
DEFAULT_CONVERT_MODEL = "google/gemini-3.5-flash"
DEFAULT_PDFS = "papers/pdfs"
DEFAULT_OUT = "papers/md"
DEFAULT_CATALOG = "paper-library.jsonl"
DEFAULT_ATTACHMENT_SELECTIONS = "attachment-selections.toml"


class ConfigError(ValueError):
    """A user-facing configuration error."""


@dataclass(frozen=True)
class PathsConfig:
    pdfs: str
    out: str
    catalog: str


@dataclass(frozen=True)
class ZoteroConfig:
    attachment_selections: str


@dataclass(frozen=True)
class RemoteExecutionConfig:
    ssh_host: str
    workspace: str
    executable: str
    rsync_path: str


@dataclass(frozen=True)
class ExecutionConfig:
    mode: str
    remote: RemoteExecutionConfig | None


@dataclass(frozen=True)
class ConvertConfig:
    mode: str | None
    force_ocr: bool
    ocr_inline_math: bool | None
    highres_dpi: int | None
    use_llm: bool
    redo_inline_math: bool
    model: str


@dataclass(frozen=True)
class CardConfig:
    model: str
    context: str | None
    prompt: str | None


@dataclass(frozen=True)
class Config:
    source: Path | None
    paths: PathsConfig
    convert: ConvertConfig
    card: CardConfig
    zotero: ZoteroConfig | None
    execution: ExecutionConfig


def _defaults(source: Path | None = None) -> Config:
    root = source.parent if source else None

    def workspace_path(value: str) -> str:
        return str((root / value).resolve()) if root else value

    return Config(
        source=source,
        paths=PathsConfig(
            pdfs=workspace_path(DEFAULT_PDFS),
            out=workspace_path(DEFAULT_OUT),
            catalog=workspace_path(DEFAULT_CATALOG),
        ),
        convert=ConvertConfig(
            mode=None,
            force_ocr=False,
            ocr_inline_math=None,
            highres_dpi=None,
            use_llm=True,
            redo_inline_math=False,
            model=DEFAULT_CONVERT_MODEL,
        ),
        card=CardConfig(model=DEFAULT_MODEL, context=None, prompt=None),
        execution=ExecutionConfig(mode="local", remote=None),
        zotero=None,
    )


def _reject_credentials(value: object, location: str = "config") -> None:
    if not isinstance(value, dict):
        return
    for key, nested in value.items():
        if key.casefold() in {"api_key", "openrouter_api_key"}:
            raise ConfigError(
                f"credentials are not allowed in {location}; set OPENROUTER_API_KEY in the environment"
            )
        _reject_credentials(nested, f"{location}.{key}")


def _check_keys(table: dict[str, object], allowed: set[str], location: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"unknown key {location}.{unknown[0]}")


def _table(data: dict[str, object], name: str) -> dict[str, object]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a TOML table")
    return value


def _string(table: dict[str, object], key: str, default: str, location: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{location}.{key} must be a string")
    if not value.strip():
        raise ConfigError(f"{location}.{key} must not be empty")
    return value


def _optional_string(table: dict[str, object], key: str, location: str) -> str | None:
    if key not in table:
        return None
    return _string(table, key, "", location)


def _boolean(table: dict[str, object], key: str, default: bool, location: str) -> bool:
    value = table.get(key, default)
    if type(value) is not bool:
        raise ConfigError(f"{location}.{key} must be true or false")
    return value


def _path(value: str, root: Path) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return str(path.resolve())


def load_config(path_value: str | None) -> Config:
    """Load a selected config, or return no-config defaults when path_value is None."""
    if path_value is None:
        return _defaults()
    if not path_value.strip():
        raise ConfigError("config path must not be empty")

    source = Path(path_value).expanduser()
    if not source.is_absolute():
        source = Path.cwd() / source
    source = source.absolute()
    if not source.is_file():
        raise ConfigError(f"config file not found: {source}")

    try:
        with source.open("rb") as config_file:
            data = tomllib.load(config_file)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {source}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"config is not valid UTF-8: {source}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read config {source}: {exc}") from exc

    _reject_credentials(data)
    _check_keys(data, {"paths", "convert", "card", "zotero", "execution"}, "config")
    paths = _table(data, "paths")
    convert = _table(data, "convert")
    card = _table(data, "card")
    zotero = _table(data, "zotero")
    execution = _table(data, "execution")
    _check_keys(paths, {"pdfs", "out", "catalog"}, "paths")
    _check_keys(
        convert,
        {
            "mode",
            "force_ocr",
            "ocr_inline_math",
            "highres_dpi",
            "use_llm",
            "redo_inline_math",
            "model",
        },
        "convert",
    )
    _check_keys(card, {"model", "context", "prompt"}, "card")
    _check_keys(zotero, {"attachment_selections"}, "zotero")
    _check_keys(execution, {"mode", "remote"}, "execution")
    remote = execution.get("remote", {})
    if not isinstance(remote, dict):
        raise ConfigError("execution.remote must be a TOML table")
    _check_keys(
        remote,
        {"ssh_host", "workspace", "executable", "rsync_path"},
        "execution.remote",
    )

    defaults = _defaults(source)
    mode = convert.get("mode", defaults.convert.mode)
    if mode is not None and (
        not isinstance(mode, str) or mode not in {"balanced", "fast"}
    ):
        raise ConfigError("convert.mode must be 'balanced' or 'fast'")
    highres_dpi = convert.get("highres_dpi", defaults.convert.highres_dpi)
    if highres_dpi is not None and (type(highres_dpi) is not int or highres_dpi <= 0):
        raise ConfigError("convert.highres_dpi must be a positive integer")

    context = _optional_string(card, "context", "card")
    prompt = _optional_string(card, "prompt", "card")
    if context is not None and prompt is not None:
        raise ConfigError("card.context and card.prompt are mutually exclusive")
    execution_mode = _string(execution, "mode", "local", "execution")
    if execution_mode not in {"local", "remote"}:
        raise ConfigError("execution.mode must be 'local' or 'remote'")
    remote_config = (
        RemoteExecutionConfig(
            ssh_host=_string(remote, "ssh_host", "", "execution.remote"),
            workspace=_string(remote, "workspace", "", "execution.remote"),
            executable=_string(
                remote, "executable", "paper-extract", "execution.remote"
            ),
            rsync_path=_string(remote, "rsync_path", "rsync", "execution.remote"),
        )
        if "remote" in execution
        else None
    )
    if execution_mode == "remote" and remote_config is None:
        raise ConfigError(
            "execution.mode 'remote' requires an [execution.remote] table"
        )

    root = source.parent
    return Config(
        source=source,
        paths=PathsConfig(
            pdfs=_path(_string(paths, "pdfs", DEFAULT_PDFS, "paths"), root),
            out=_path(_string(paths, "out", DEFAULT_OUT, "paths"), root),
            catalog=_path(_string(paths, "catalog", DEFAULT_CATALOG, "paths"), root),
        ),
        convert=ConvertConfig(
            mode=mode,
            force_ocr=_boolean(
                convert, "force_ocr", defaults.convert.force_ocr, "convert"
            ),
            ocr_inline_math=(
                _boolean(convert, "ocr_inline_math", False, "convert")
                if "ocr_inline_math" in convert
                else None
            ),
            highres_dpi=highres_dpi,
            use_llm=_boolean(convert, "use_llm", defaults.convert.use_llm, "convert"),
            redo_inline_math=_boolean(
                convert,
                "redo_inline_math",
                defaults.convert.redo_inline_math,
                "convert",
            ),
            model=_string(convert, "model", DEFAULT_CONVERT_MODEL, "convert"),
        ),
        card=CardConfig(
            model=_string(card, "model", DEFAULT_MODEL, "card"),
            context=_path(context, root) if context is not None else None,
            prompt=_path(prompt, root) if prompt is not None else None,
        ),
        zotero=(
            ZoteroConfig(
                attachment_selections=_path(
                    _string(
                        zotero,
                        "attachment_selections",
                        DEFAULT_ATTACHMENT_SELECTIONS,
                        "zotero",
                    ),
                    root,
                )
            )
            if "zotero" in data
            else None
        ),
        execution=ExecutionConfig(mode=execution_mode, remote=remote_config),
    )
