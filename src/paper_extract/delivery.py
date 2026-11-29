"""Portable acknowledgments for coordinator publication of worker bundles."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Any

DELIVERY_SCHEMA_VERSION = 1
_ID_RE = re.compile(r"(?:batch|delivery|job)-[0-9a-f]{24}")


@dataclass(frozen=True, slots=True)
class DeliveryItem:
    job_id: str
    manifest_sha256: str


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    schema_version: int
    delivery_id: str
    batch_id: str
    delivered_at: str
    jobs: tuple[DeliveryItem, ...]


def _payload(receipt: DeliveryReceipt, *, include_id: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "batch_id": receipt.batch_id,
        "delivered_at": receipt.delivered_at,
        "jobs": [
            {
                "job_id": item.job_id,
                "manifest_sha256": item.manifest_sha256,
            }
            for item in receipt.jobs
        ],
        "schema_version": receipt.schema_version,
    }
    if include_id:
        payload["delivery_id"] = receipt.delivery_id
    return payload


def _canonical_bytes(receipt: DeliveryReceipt) -> bytes:
    return json.dumps(
        _payload(receipt, include_id=False),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()


def delivery_id(receipt: DeliveryReceipt) -> str:
    return f"delivery-{hashlib.sha256(_canonical_bytes(receipt)).hexdigest()[:24]}"


def finalize_delivery(
    batch_id: str, jobs: tuple[DeliveryItem, ...], *, delivered_at: str
) -> DeliveryReceipt:
    receipt = DeliveryReceipt(
        schema_version=DELIVERY_SCHEMA_VERSION,
        delivery_id="",
        batch_id=batch_id,
        delivered_at=delivered_at,
        jobs=jobs,
    )
    receipt = replace(receipt, delivery_id=delivery_id(receipt))
    validate_delivery(receipt)
    return receipt


def _hash(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"delivery {name} must be a lowercase SHA-256")
    return value


def _identifier(value: object, name: str, prefix: str) -> str:
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        raise ValueError(f"delivery {name} is invalid")
    if not value.startswith(f"{prefix}-"):
        raise ValueError(f"delivery {name} is invalid")
    return value


def validate_delivery(receipt: DeliveryReceipt) -> None:
    if receipt.schema_version != DELIVERY_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported delivery receipt schema {receipt.schema_version}"
        )
    _identifier(receipt.batch_id, "batch_id", "batch")
    if not receipt.delivered_at.strip():
        raise ValueError("delivery delivered_at must be nonempty")
    if not receipt.jobs:
        raise ValueError("delivery receipt must contain at least one job")
    if tuple(sorted(receipt.jobs, key=lambda item: item.job_id)) != receipt.jobs:
        raise ValueError("delivery jobs must be sorted by identifier")
    if len({item.job_id for item in receipt.jobs}) != len(receipt.jobs):
        raise ValueError("delivery receipt contains duplicate jobs")
    for item in receipt.jobs:
        _identifier(item.job_id, "job_id", "job")
        _hash(item.manifest_sha256, "manifest_sha256")
    if receipt.delivery_id != delivery_id(replace(receipt, delivery_id="")):
        raise ValueError("delivery identifier does not match its contents")


def delivery_bytes(receipt: DeliveryReceipt) -> bytes:
    validate_delivery(receipt)
    return (
        json.dumps(
            _payload(receipt, include_id=True),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode()
        + b"\n"
    )


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"delivery {name} must be an object")
    return value


def load_delivery(data: bytes) -> DeliveryReceipt:
    try:
        root = _mapping(json.loads(data), "root")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load delivery receipt: {exc}") from exc
    expected = {
        "batch_id",
        "delivered_at",
        "delivery_id",
        "jobs",
        "schema_version",
    }
    unexpected = sorted(set(root) - expected)
    missing = sorted(expected - set(root))
    if unexpected:
        raise ValueError(f"delivery root has unexpected field {unexpected[0]}")
    if missing:
        raise ValueError(f"delivery root is missing field {missing[0]}")
    jobs_value = root["jobs"]
    if not isinstance(jobs_value, list):
        raise ValueError("delivery jobs must be an array")
    jobs = []
    for value in jobs_value:
        item = _mapping(value, "job")
        if set(item) != {"job_id", "manifest_sha256"}:
            raise ValueError("delivery job fields are invalid")
        jobs.append(
            DeliveryItem(
                job_id=_identifier(item["job_id"], "job_id", "job"),
                manifest_sha256=_hash(item["manifest_sha256"], "manifest_sha256"),
            )
        )
    schema_version = root["schema_version"]
    if type(schema_version) is not int:
        raise ValueError("delivery schema_version must be an integer")
    delivered_at = root["delivered_at"]
    if not isinstance(delivered_at, str):
        raise ValueError("delivery delivered_at must be a string")
    receipt = DeliveryReceipt(
        schema_version=schema_version,
        delivery_id=_identifier(root["delivery_id"], "delivery_id", "delivery"),
        batch_id=_identifier(root["batch_id"], "batch_id", "batch"),
        delivered_at=delivered_at,
        jobs=tuple(jobs),
    )
    validate_delivery(receipt)
    return receipt
