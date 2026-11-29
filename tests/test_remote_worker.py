import hashlib
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from paper_extract import card, remote_worker
from paper_extract.batches import BATCH_SCHEMA_VERSION, StagedJob, stage_batch
from paper_extract.catalog import Bibliography
from paper_extract.convert import ConversionArtifacts
from paper_extract.jobs import (
    JOB_SCHEMA_VERSION,
    ApprovedJob,
    CardRecipe,
    ConversionRecipe,
    finalize_job,
    write_job,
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


def approved_job(tmp_path: Path, name: str) -> tuple[ApprovedJob, Path]:
    source = tmp_path / f"{name}.pdf"
    content = f"pdf:{name}".encode()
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
                canonical_id=f"manual:{name}.pdf",
                library_type=None,
                library_id=None,
                item_key=None,
                item_type=None,
            ),
            slug=name,
            bibliography=Bibliography(title=f"Paper {name}"),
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


def submission(
    job: ApprovedJob, source: Path, *, paid_retry_attempt: int = 0
) -> StagedJob:
    return StagedJob(
        job=job,
        source_path=source,
        discovery=DiscoveryProvenance(None, None, None),
        card_prompt=PROMPT,
        paid_retry_attempt=paid_retry_attempt,
    )


def fake_conversion(
    _converter: object, _source: Path, destination: Path, slug: str
) -> ConversionArtifacts:
    markdown = destination / f"{slug}.md"
    metadata = destination / f"{slug}_meta.json"
    markdown.write_text("No figures or tables.\n", encoding="utf-8")
    metadata.write_text('{"page_stats": []}\n', encoding="utf-8")
    return ConversionArtifacts(markdown, metadata, (), 1, 0)


def successful_client(requests: list[str], content: str = VALID_CARD) -> object:
    def create(**kwargs: object) -> object:
        requests.append(str(kwargs["model"]))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
        )

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def test_approved_job_rejects_path_like_slug(tmp_path: Path) -> None:
    job, _source = approved_job(tmp_path, "paper")

    with pytest.raises(ValueError, match="slug is invalid"):
        finalize_job(replace(job, job_id="", slug="../escape"))


def test_batch_acceptance_is_atomic_durable_and_idempotent(tmp_path: Path) -> None:
    first_job, first_source = approved_job(tmp_path, "first")
    second_job, second_source = approved_job(tmp_path, "second")
    staged = tmp_path / "staged"
    batch = stage_batch(
        staged,
        (
            submission(first_job, first_source),
            submission(second_job, second_source),
        ),
    )
    assert batch.schema_version == BATCH_SCHEMA_VERSION

    damaged = staged / "objects" / second_job.document.sha256
    damaged.write_bytes(b"corrupt")
    workspace = tmp_path / "worker"
    with pytest.raises(ValueError, match="staged document mismatch"):
        remote_worker.accept_batch(workspace, staged)
    assert not workspace.exists()

    damaged.write_bytes(second_source.read_bytes())
    first_receipt = remote_worker.accept_batch(workspace, staged)
    second_receipt = remote_worker.accept_batch(workspace, staged)

    assert second_receipt == first_receipt
    assert first_receipt.accepted_jobs == 2
    premature_retry = tmp_path / "premature-retry"
    stage_batch(
        premature_retry,
        (submission(first_job, first_source, paid_retry_attempt=1),),
    )
    with pytest.raises(ValueError, match="requires a failed or uncertain job"):
        remote_worker.accept_batch(workspace, premature_retry)
    status = remote_worker.inspect_workspace(workspace, batch.batch_id)
    assert status["batches"][0]["counts"]["queued"] == 2
    assert len(tuple((workspace / "objects").iterdir())) == 3


def test_worker_finishes_entire_accepted_batch_without_staging_or_zotero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_job, first_source = approved_job(tmp_path, "first")
    second_job, second_source = approved_job(tmp_path, "second")
    staged = tmp_path / "staged"
    batch = stage_batch(
        staged,
        (
            submission(first_job, first_source),
            submission(second_job, second_source),
        ),
    )
    workspace = tmp_path / "worker"
    remote_worker.accept_batch(workspace, staged)
    for path in sorted(staged.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    staged.rmdir()
    first_source.unlink()
    second_source.unlink()

    monkeypatch.setattr("paper_extract.worker.convert_one", fake_conversion)
    requests: list[str] = []
    client = successful_client(requests)
    summary = remote_worker.run_worker(
        workspace,
        api_key="worker-key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda _options, _api_key: object(),
        card_client_factory=lambda _base_url, _api_key: client,
    )

    assert summary.processed == 2
    assert summary.ready == 2
    assert requests == ["provider/model", "provider/model"]
    status = remote_worker.inspect_workspace(workspace, batch.batch_id)
    assert status["batches"][0]["counts"]["ready"] == 2
    for job in (first_job, second_job):
        bundle = workspace / "work" / job.job_id / "bundle"
        manifest = load_manifest(manifest_path(bundle, job.slug))
        assert manifest.status.complete is True
        assert (bundle / "results" / "INDEX.md").is_file()
        assert (workspace / "objects" / job.document.sha256).is_file()


def test_worker_restart_resumes_an_interrupted_unpaid_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job, source = approved_job(tmp_path, "paper")
    staged = tmp_path / "staged"
    batch = stage_batch(staged, (submission(job, source),))
    workspace = tmp_path / "worker"
    remote_worker.accept_batch(workspace, staged)

    def interrupt_conversion(
        _converter: object, _source: Path, _destination: Path, _slug: str
    ) -> ConversionArtifacts:
        raise KeyboardInterrupt

    monkeypatch.setattr("paper_extract.worker.convert_one", interrupt_conversion)
    with pytest.raises(KeyboardInterrupt):
        remote_worker.run_worker(
            workspace,
            api_key="worker-key",
            card_base_url="https://example.invalid",
            stop_when_idle=True,
            converter_factory=lambda _options, _api_key: object(),
            card_client_factory=lambda _base_url, _api_key: pytest.fail(
                "card stage started before conversion completed"
            ),
        )

    monkeypatch.setattr("paper_extract.worker.convert_one", fake_conversion)
    requests: list[str] = []
    client = successful_client(requests)
    resumed = remote_worker.run_worker(
        workspace,
        api_key="worker-key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda _options, _api_key: object(),
        card_client_factory=lambda _base_url, _api_key: client,
    )

    assert resumed.ready == 1
    assert requests == ["provider/model"]
    status = remote_worker.inspect_workspace(workspace, batch.batch_id)
    assert status["batches"][0]["counts"]["ready"] == 1


def test_interrupted_paid_request_needs_a_new_retry_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job, source = approved_job(tmp_path, "paper")
    staged = tmp_path / "initial"
    initial = stage_batch(staged, (submission(job, source),))
    workspace = tmp_path / "worker"
    remote_worker.accept_batch(workspace, staged)
    monkeypatch.setattr("paper_extract.worker.convert_one", fake_conversion)

    class InterruptedCompletions:
        def create(self, **_kwargs: object) -> object:
            raise KeyboardInterrupt

    interrupted_client = SimpleNamespace(
        chat=SimpleNamespace(completions=InterruptedCompletions())
    )
    with pytest.raises(KeyboardInterrupt):
        remote_worker.run_worker(
            workspace,
            api_key="worker-key",
            card_base_url="https://example.invalid",
            stop_when_idle=True,
            converter_factory=lambda _options, _api_key: object(),
            card_client_factory=lambda _base_url, _api_key: interrupted_client,
        )

    no_retry = remote_worker.run_worker(
        workspace,
        api_key="worker-key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda _options, _api_key: pytest.fail(
            "saved conversion was rerun"
        ),
        card_client_factory=lambda _base_url, _api_key: pytest.fail(
            "uncertain request was retried without approval"
        ),
    )
    assert no_retry.processed == 0
    status = remote_worker.inspect_workspace(workspace, initial.batch_id)
    assert status["batches"][0]["counts"]["uncertain"] == 1

    retry_staging = tmp_path / "retry"
    retry_batch = stage_batch(
        retry_staging, (submission(job, source, paid_retry_attempt=1),)
    )
    assert retry_batch.batch_id != initial.batch_id
    remote_worker.accept_batch(workspace, retry_staging)
    requests: list[str] = []
    client = successful_client(requests)
    retried = remote_worker.run_worker(
        workspace,
        api_key="worker-key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda _options, _api_key: pytest.fail(
            "saved conversion was rerun"
        ),
        card_client_factory=lambda _base_url, _api_key: client,
    )

    assert retried.ready == 1
    assert requests == ["provider/model"]
    status = remote_worker.inspect_workspace(workspace, retry_batch.batch_id)
    assert status["batches"][0]["counts"]["ready"] == 1


ONE_TAG_CARD = VALID_CARD.replace('  - "evaluation"\n  - "reproducibility"\n', "")


def rejected_card_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str = ONE_TAG_CARD
) -> tuple[Path, ApprovedJob, str]:
    job, source = approved_job(tmp_path, "paper")
    staged = tmp_path / "initial"
    batch = stage_batch(staged, (submission(job, source),))
    workspace = tmp_path / "worker"
    remote_worker.accept_batch(workspace, staged)
    parse = card.parse_completion

    def previous_validator(text: str) -> card.CardCompletion:
        completion = parse(text)
        if len(completion.tags) < 3:
            raise ValueError("card frontmatter 'tags' must contain 3 to 6 values")
        return completion

    requests: list[str] = []
    with monkeypatch.context() as old:
        old.setattr(card, "parse_completion", previous_validator)
        old.setattr("paper_extract.worker.convert_one", fake_conversion)
        summary = remote_worker.run_worker(
            workspace,
            api_key="worker-key",
            card_base_url="https://example.invalid",
            stop_when_idle=True,
            converter_factory=lambda *_: object(),
            card_client_factory=lambda *_: successful_client(requests, content),
        )
    assert summary.failed == 1
    assert requests == ["provider/model"]
    return workspace, job, batch.batch_id


def test_revalidate_card_completes_original_response_without_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, job, batch_id = rejected_card_job(tmp_path, monkeypatch)
    assert job.card is not None
    checkpoint = workspace / "work" / job.job_id
    bundle = checkpoint / "bundle"
    (response,) = (checkpoint / "responses").glob("*.json")
    retained = {
        path: path.read_bytes()
        for path in (
            response,
            checkpoint / "job.json",
            workspace / "jobs" / job.job_id / "job.json",
            workspace / "objects" / job.card.prompt_sha256,
            workspace / "objects" / job.document.sha256,
            bundle / f"{job.slug}.md",
        )
    }
    for target in (
        "paper_extract.worker.convert_one",
        "paper_extract.convert.create_converter",
        "paper_extract.card.create_client",
        "paper_extract.card.request_completion",
    ):
        monkeypatch.setattr(
            target, lambda *a, **kw: pytest.fail("replay used a provider")
        )

    with (
        remote_worker._runner_lock(workspace),
        pytest.raises(RuntimeError, match="owns"),
    ):
        remote_worker.revalidate_card(workspace, job.job_id)
    remote_worker.revalidate_card(workspace, job.job_id)

    (row,) = remote_worker.inspect_workspace(workspace, batch_id)["batches"][0]["jobs"]
    assert (row["state"], row["error"], row["paid_retry_attempt"]) == ("ready", None, 0)
    assert row["delivered"] is False
    assert list((checkpoint / "responses").iterdir()) == [response]
    assert retained == {path: path.read_bytes() for path in retained}
    manifest = load_manifest(manifest_path(bundle, job.slug))
    assert manifest.status.complete
    (artifact,) = manifest.artifacts.cards
    assert artifact.prompt_sha256 == job.card.prompt_sha256
    assert artifact.input_sha256 == sha256_text((bundle / f"{job.slug}.md").read_text())
    assert artifact.model == job.card.model
    assert artifact.request_settings == job.card.request_settings
    assert (bundle / "results" / "INDEX.md").is_file()
    with pytest.raises(ValueError, match="requires a failed job, not ready"):
        remote_worker.revalidate_card(workspace, job.job_id)


def test_revalidate_card_still_invalid_preserves_response_and_paid_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invalid = ONE_TAG_CARD.replace('"agents"', '"not-a-controlled-tag"')
    workspace, job, batch_id = rejected_card_job(tmp_path, monkeypatch, invalid)
    checkpoint = workspace / "work" / job.job_id
    (response,) = (checkpoint / "responses").glob("*.json")
    original = response.read_bytes()
    with pytest.raises(ValueError, match="unsupported value") as error:
        remote_worker.revalidate_card(workspace, job.job_id)
    (row,) = remote_worker.inspect_workspace(workspace, batch_id)["batches"][0]["jobs"]
    assert row["state"] == "failed"
    assert row["error"] == f"ValueError: {error.value}"
    assert response.with_suffix(".error.txt").read_text().strip() == row["error"]
    assert response.read_bytes() == original
    bundle = checkpoint / "bundle"
    assert not list(bundle.glob("*-card-*.md"))
    assert not (bundle / "results").exists()
    assert not load_manifest(manifest_path(bundle, job.slug)).status.complete

    retry = tmp_path / "retry"
    stage_batch(retry, (submission(job, tmp_path / "paper.pdf", paid_retry_attempt=1),))
    remote_worker.accept_batch(workspace, retry)
    with pytest.raises(ValueError, match="requires a failed job, not queued"):
        remote_worker.revalidate_card(workspace, job.job_id)
    requests: list[str] = []
    summary = remote_worker.run_worker(
        workspace,
        api_key="worker-key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda *_: pytest.fail("reran conversion"),
        card_client_factory=lambda *_: successful_client(requests),
    )
    assert summary.ready == 1
    assert requests == ["provider/model"]
    assert response.read_bytes() == original
    assert len(list((checkpoint / "responses").glob("*.json"))) == 2


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        ("other-checkpoint", "cannot load approved job"),
        ("different-job", "different approved job"),
        ("missing-manifest", "no completed conversion"),
        ("missing-response", "no saved card response"),
        ("markdown", "artifact checksum mismatch"),
        ("prompt", "prompt does not match"),
        ("source", "input size does not match"),
        ("accepted-job", "does not match its accepted hash"),
    ],
)
def test_revalidate_card_requires_intact_bound_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, error: str
) -> None:
    workspace, job, batch_id = rejected_card_job(tmp_path, monkeypatch)
    checkpoint = workspace / "work" / job.job_id
    bundle = checkpoint / "bundle"
    if damage == "other-checkpoint":
        checkpoint.rename(checkpoint.with_name("different-checkpoint"))
    elif damage == "different-job":
        wrong = finalize_job(
            replace(job, bibliography=Bibliography(title="Other title"))
        )
        write_job(checkpoint / "job.json", wrong)
    elif damage == "missing-manifest":
        manifest_path(bundle, job.slug).unlink()
    elif damage == "missing-response":
        (response,) = (checkpoint / "responses").glob("*.json")
        response.unlink()
    elif damage == "markdown":
        (bundle / f"{job.slug}.md").write_text("different paper input")
    elif damage == "prompt":
        assert job.card is not None
        (workspace / "objects" / job.card.prompt_sha256).write_text(PROMPT + "!")
    elif damage == "source":
        (workspace / "objects" / job.document.sha256).write_bytes(b"x")
    else:
        with (workspace / "jobs" / job.job_id / "job.json").open("ab") as payload:
            payload.write(b"\n")

    with pytest.raises(ValueError, match=error):
        remote_worker.revalidate_card(workspace, job.job_id)
    (row,) = remote_worker.inspect_workspace(workspace, batch_id)["batches"][0]["jobs"]
    assert row["state"] == "failed"
    assert not list(bundle.glob("*-card-*.md"))
    assert not (bundle / "results").exists()
    if damage == "other-checkpoint":
        assert not checkpoint.exists()


@pytest.mark.parametrize("results_complete", [False, True])
def test_interrupted_revalidation_only_resumes_on_explicit_revalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results_complete: bool
) -> None:
    workspace, job, batch_id = rejected_card_job(tmp_path, monkeypatch)
    from paper_extract import results

    harvest = results.harvest_one

    def interrupt(*args, **kwargs):
        if results_complete:
            harvest(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(results, "harvest_one", interrupt)
        with pytest.raises(KeyboardInterrupt):
            remote_worker.revalidate_card(workspace, job.job_id)
    batch = remote_worker.inspect_workspace(workspace, batch_id)["batches"][0]
    assert batch["counts"]["failed"] == 1
    summary = remote_worker.run_worker(
        workspace,
        api_key="worker-key",
        card_base_url="https://example.invalid",
        stop_when_idle=True,
        converter_factory=lambda *_: pytest.fail("interrupted replay ran conversion"),
        card_client_factory=lambda *_: pytest.fail("interrupted replay requested card"),
    )
    assert summary.processed == 0
    remote_worker.revalidate_card(workspace, job.job_id)
    batch = remote_worker.inspect_workspace(workspace, batch_id)["batches"][0]
    assert batch["counts"]["ready"] == 1


def test_read_only_status_supports_v1_queue_until_next_worker_write(
    tmp_path: Path,
) -> None:
    job, source = approved_job(tmp_path, "paper")
    staged = tmp_path / "staged"
    batch = stage_batch(staged, (submission(job, source),))
    workspace = tmp_path / "worker"
    remote_worker.accept_batch(workspace, staged)
    database = workspace / "queue.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE deliveries")
        connection.execute("PRAGMA user_version = 1")

    status = remote_worker.inspect_workspace(workspace, batch.batch_id)
    assert status["batches"][0]["jobs"][0]["delivered"] is False
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

    remote_worker.accept_batch(workspace, staged)
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
