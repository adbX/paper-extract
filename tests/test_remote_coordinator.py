import hashlib
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from paper_extract import coordinator, remote_worker, worker
from paper_extract.catalog import Bibliography
from paper_extract.convert import ConversionArtifacts
from paper_extract.jobs import (
    JOB_SCHEMA_VERSION,
    ApprovedJob,
    CardRecipe,
    ConversionRecipe,
    finalize_job,
)
from paper_extract.manifest import (
    ContentFingerprint,
    DiscoveryProvenance,
    SourceIdentity,
    load_manifest,
    manifest_path,
    sha256_text,
)

PROMPT = "Summarize the supplied paper."
VALID_CARD = """---
title: "Example Paper"
authors:
  - "Example Author"
year: 2026
venue: "Example Venue"
paper: "./example-paper.md"
code: "none"
tags:
  - "agents"
  - "evaluation"
  - "reproducibility"
---

# Example Paper

## TL;DR
Summary.

## Key Ideas
Idea.
Source: "Introduction" (p. 1)

## Method
Method.
Source: "Method" (p. 2)

## Prompting Methods
Not applicable.
Source: "Method" (p. 2)

## Agentic Architecture
Not applicable.
Source: "Method" (p. 2)

## Experiment Design
Design.
Source: "Experiments" (p. 3)

## Key Numbers
One result.
Source: "Results" (p. 4)

## Limitations & Failure Modes
One limitation.
Source: "Limitations" (p. 5)

## Reusable for My Research
Reusable.

## Terminology
Term.
"""


class LocalRemote:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

    def submit(self, staged: Path, batch_id: str) -> dict[str, object]:
        receipt = remote_worker.accept_batch(self.workspace, staged)
        assert receipt.batch_id == batch_id
        return remote_worker.receipt_dict(receipt)

    def cleanup_submission(self, _batch_id: str) -> None:
        return

    def inspect(self, batch_id: str | None = None) -> dict[str, object]:
        return remote_worker.inspect_workspace(self.workspace, batch_id)

    def fetch_bundle(self, job_id: str, destination: Path) -> None:
        shutil.copytree(
            self.workspace / "work" / job_id / "bundle",
            destination,
            dirs_exist_ok=True,
        )

    def acknowledge(self, receipt: object) -> None:
        from paper_extract.delivery import delivery_bytes

        remote_worker.acknowledge_delivery(
            self.workspace,
            delivery_bytes(receipt),  # type: ignore[arg-type]
        )


def approved_job(tmp_path: Path) -> tuple[ApprovedJob, Path]:
    source = tmp_path / "example-paper.pdf"
    content = b"pdf:example-paper"
    source.write_bytes(content)
    document = ContentFingerprint(
        hashlib.sha256(content).hexdigest(),
        len(content),
        hashlib.md5(content, usedforsecurity=False).hexdigest(),
    )
    job = finalize_job(
        ApprovedJob(
            schema_version=JOB_SCHEMA_VERSION,
            job_id="",
            source=SourceIdentity(
                kind="manual",
                canonical_id="manual:example-paper.pdf",
                library_type=None,
                library_id=None,
                item_key=None,
                item_type=None,
            ),
            slug="example-paper",
            bibliography=Bibliography(title="Example Paper"),
            attachment_key=None,
            document=document,
            requested_stages=("conversion", "card", "results"),
            conversion=ConversionRecipe(
                settings=(
                    ("cleanup_max_retries", 0),
                    ("force_ocr", False),
                    ("highres_dpi", None),
                    ("mode", "fast"),
                    ("model", None),
                    ("ocr_inline_math", None),
                    ("redo_inline_math", False),
                    ("use_llm", False),
                ),
                marker_version=None,
                paper_extract_version=None,
            ),
            card=CardRecipe(
                model="provider/model",
                prompt_sha256=sha256_text(PROMPT),
                request_settings=(("max_tokens", 8192),),
                max_retries=0,
            ),
        )
    )
    return job, source


def fake_conversion(
    _converter: object, _source: Path, destination: Path, slug: str
) -> ConversionArtifacts:
    markdown = destination / f"{slug}.md"
    metadata = destination / f"{slug}_meta.json"
    markdown.write_text("No figures or tables.\n", encoding="utf-8")
    metadata.write_text('{"page_stats": []}\n', encoding="utf-8")
    return ConversionArtifacts(markdown, metadata, (), 1, 0)


def successful_client() -> object:
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **_kwargs: SimpleNamespace(
                    choices=[
                        SimpleNamespace(message=SimpleNamespace(content=VALID_CARD))
                    ]
                )
            )
        )
    )


def test_ssh_remote_uses_configured_remote_rsync_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(command)
        return SimpleNamespace(stdout=b"", stderr=b"")

    monkeypatch.setattr(coordinator.subprocess, "run", fake_run)
    remote = coordinator.SSHRemote(
        "paper-worker",
        "/srv/paper-extract",
        rsync_path="/opt/homebrew/bin/rsync",
    )

    remote._rsync("source/", "paper-worker:/srv/paper-extract/incoming/")

    assert calls == [
        [
            "rsync",
            "--archive",
            "--partial",
            "--delay-updates",
            "--protect-args",
            "--rsync-path=/opt/homebrew/bin/rsync",
            "--",
            "source/",
            "paper-worker:/srv/paper-extract/incoming/",
        ]
    ]


def prepare_ready_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[LocalRemote, Path, Path, str]:
    job, source = approved_job(tmp_path)
    out_dir = tmp_path / "out"
    state_root = coordinator.coordinator_root(out_dir)
    remote = LocalRemote(tmp_path / "worker")
    record = coordinator.stage_submission(
        state_root,
        (
            coordinator.SubmissionJob(
                job=job,
                source_path=source,
                card_prompt=PROMPT,
                discovery=DiscoveryProvenance(),
                paid_retry_attempt=0,
                slug=job.slug,
                action="new",
                destination=out_dir / job.slug,
            ),
        ),
    )
    record, warning = coordinator.submit(remote, record)
    assert warning is None
    assert record.accepted is not None
    monkeypatch.setattr(worker, "convert_one", fake_conversion)
    summary = remote_worker.run_worker(
        remote.workspace,
        api_key="key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda _options, _key: object(),
        card_client_factory=lambda _url, _key: successful_client(),
    )
    assert summary.ready == 1
    return remote, state_root, out_dir, record.batch_id


def test_ready_bundle_is_published_cataloged_and_acknowledged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, state_root, out_dir, batch_id = prepare_ready_batch(tmp_path, monkeypatch)
    catalog = tmp_path / "catalog.jsonl"

    result = coordinator.collect_ready(
        remote,
        state_root,
        workspace=tmp_path,
        out_dir=out_dir,
        catalog_path=catalog,
        preferred_model="provider/model",
    )

    assert result.acknowledged == 1
    assert result.errors == ()
    published = out_dir / "example-paper"
    manifest = load_manifest(manifest_path(published, "example-paper"))
    assert manifest.status.complete
    assert '"canonical_id":"manual:example-paper.pdf"' in catalog.read_text()
    status = remote_worker.inspect_workspace(remote.workspace, batch_id)
    job_status = status["batches"][0]["jobs"][0]
    assert job_status["state"] == "ready"
    assert job_status["delivered"] is True
    assert status["batches"][0]["delivered_count"] == 1

    repeated = coordinator.collect_ready(
        remote,
        state_root,
        workspace=tmp_path,
        out_dir=out_dir,
        catalog_path=catalog,
        preferred_model="provider/model",
    )
    assert repeated.acknowledged == 0
    assert repeated.collected == 0
    assert repeated.errors == ()


def test_missing_published_artifact_is_repaired_from_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, state_root, out_dir, _batch_id = prepare_ready_batch(tmp_path, monkeypatch)
    catalog = tmp_path / "catalog.jsonl"
    first = coordinator.collect_ready(
        remote,
        state_root,
        workspace=tmp_path,
        out_dir=out_dir,
        catalog_path=catalog,
        preferred_model="provider/model",
    )
    assert first.acknowledged == 1
    manifest = load_manifest(manifest_path(out_dir / "example-paper", "example-paper"))
    card = out_dir / "example-paper" / manifest.artifacts.cards[0].artifact.path
    card.unlink()

    repaired = coordinator.collect_ready(
        remote,
        state_root,
        workspace=tmp_path,
        out_dir=out_dir,
        catalog_path=catalog,
        preferred_model="provider/model",
    )

    assert repaired.acknowledged == 1
    assert repaired.conflicts == 0
    assert repaired.errors == ()
    assert card.is_file()


def test_local_change_blocks_publication_and_preserves_both_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, state_root, out_dir, batch_id = prepare_ready_batch(tmp_path, monkeypatch)
    destination = out_dir / "example-paper"
    destination.mkdir(parents=True)
    (destination / "notes.md").write_text("local edit\n", encoding="utf-8")

    result = coordinator.collect_ready(
        remote,
        state_root,
        workspace=tmp_path,
        out_dir=out_dir,
        catalog_path=tmp_path / "catalog.jsonl",
        preferred_model="provider/model",
    )

    assert result.conflicts == 1
    assert (destination / "notes.md").read_text() == "local edit\n"
    download = (
        state_root
        / "imports"
        / batch_id
        / result.status[0]["jobs"][0]["job_id"]
        / "download"
    )
    assert manifest_path(download, "example-paper").is_file()
    status = remote_worker.inspect_workspace(remote.workspace, batch_id)
    assert status["batches"][0]["delivered_count"] == 0


def test_latest_job_state_uses_highest_paid_retry_attempt() -> None:
    latest_job = {
        "job_id": "job-example",
        "paid_retry_attempt": 2,
        "state": "failed",
    }
    older_job = {
        "job_id": "job-example",
        "paid_retry_attempt": 0,
        "state": "failed",
    }

    states = coordinator.latest_job_states(
        ({"jobs": [latest_job]}, {"jobs": [older_job]})
    )

    assert states["job-example"] is latest_job
