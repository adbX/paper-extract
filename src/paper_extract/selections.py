"""Explicit, coordinator-owned Zotero attachment selections."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .catalog import atomic_write

SELECTION_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class AttachmentSelection:
    paper_id: str
    attachment_key: str


def zotero_identity(library_type: str, library_id: int, item_key: str) -> str:
    return f"zotero:{library_type}:{library_id}:{item_key}"


def load_selections(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as source:
            root = tomllib.load(source)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"cannot load attachment selections {path}: {exc}") from exc
    if set(root) != {"schema_version", "selection"}:
        raise ValueError("attachment selections have unexpected fields")
    if root.get("schema_version") != SELECTION_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported attachment selection schema {root.get('schema_version')}"
        )
    records = root.get("selection")
    if not isinstance(records, list):
        raise ValueError("attachment selections selection must be an array of tables")
    selections: dict[str, str] = {}
    attachment_owners: dict[str, str] = {}
    for index, raw in enumerate(records):
        if not isinstance(raw, dict) or set(raw) != {"paper", "attachment"}:
            raise ValueError(f"attachment selection {index} is invalid")
        paper = raw.get("paper")
        attachment = raw.get("attachment")
        if not isinstance(paper, str) or not paper.startswith("zotero:"):
            raise ValueError(f"attachment selection {index} paper is invalid")
        if not isinstance(attachment, str) or not attachment.strip():
            raise ValueError(f"attachment selection {index} attachment is invalid")
        if paper in selections:
            raise ValueError(f"duplicate attachment selection for {paper}")
        owner = attachment_owners.get(attachment)
        if owner is not None and owner != paper:
            raise ValueError(f"attachment {attachment} is selected for multiple papers")
        selections[paper] = attachment
        attachment_owners[attachment] = paper
    return selections


def write_selections(path: Path, selections: dict[str, str]) -> None:
    lines = [f"schema_version = {SELECTION_SCHEMA_VERSION}"]
    for paper, attachment in sorted(selections.items()):
        if not paper.startswith("zotero:") or not attachment.strip():
            raise ValueError("attachment selection identity is invalid")
        lines.extend(
            (
                "",
                "[[selection]]",
                f"paper = {json.dumps(paper, ensure_ascii=False)}",
                f"attachment = {json.dumps(attachment, ensure_ascii=False)}",
            )
        )
    atomic_write(path, ("\n".join(lines) + "\n").encode())


def save_selection(path: Path, selection: AttachmentSelection) -> None:
    selections = load_selections(path)
    selections[selection.paper_id] = selection.attachment_key
    write_selections(path, selections)
