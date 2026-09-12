# Roadmap

`paper-extract` turns local scientific-paper PDFs into a durable Markdown library with structured cards and extracted results. Its current direction is an offline-first library that reconciles manual PDFs and Zotero-managed sources, preserves source identity and conversion state, and supports deterministic local search before web retrieval.

## Current focus

The offline-first core is complete, including durable conversion state, deterministic local catalog search, optional tagged Zotero discovery, and the cross-tool paper-library skill. Publishing the Zotero extra still waits for the ordered ZotMD 0.4 and 0.5 releases.

## Workstreams

| Workstream | State | Why | Next |
|---|---|---|---|
| Source state and safe operations | Complete | Prevent partial output, ambiguous identity, and destructive refresh failures. | Use the state contract in later orchestration. |
| Deterministic cards | Complete | Cards must not retain malformed metadata, placeholders, broken paper links, or unbounded provider output requests. | Use the validated card contract during the guarded migration. |
| Catalog and local query | Complete | Agents need deterministic offline lookup by bibliographic identifiers and metadata. | Use canonical identifiers to inspect the migrated corpus. |
| Zotero sync and packaging | Complete | Tagged Zotero papers should join manual PDFs without weakening the base install. | Publish the optional extra after ZotMD 0.5 reaches PyPI. |
| Agent and picker integration | Complete | Local papers should be discoverable before web retrieval from agent and picker workflows. | Validate fresh agent lookups after the pilot supplies canonical Zotero metadata. |

## Later

Publish the optional Zotero extra after ZotMD 0.5, then validate installation and local lookup from a clean public environment.
