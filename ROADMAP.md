# Roadmap

`paper-extract` turns local scientific-paper PDFs into a durable Markdown library with structured cards and extracted results. Its current direction is an offline-first library whose writer commands reconcile manual PDFs and Zotero-managed sources, while read-only commands consume portable catalog snapshots without requiring machine-local source state.

## Current focus

The offline-first core and first reviewed portable corpus are complete, including durable conversion state, explicit catalog writers, read-only catalog search and listing, optional tagged Zotero discovery, and the cross-tool paper-library skill. A sole writer built the 17-paper corpus, and a separate read-only machine accepted the same catalog and artifacts. Publishing the Zotero extra still waits for the ordered ZotMD 0.4 and 0.5 releases.

## Workstreams

| Workstream | State | Why | Next |
|---|---|---|---|
| Source state and safe operations | Complete | Prevent partial output, ambiguous identity, and destructive refresh failures. | Use the state contract in later orchestration. |
| Deterministic cards | Complete | Cards must not retain malformed metadata, placeholders, broken paper links, or unbounded provider output requests. | Use the validated card contract during the guarded migration. |
| Catalog and local query | Complete | Agents need deterministic offline lookup by bibliographic identifiers and metadata. | Maintain reviewed portable catalog snapshots for read-only consumers. |
| Zotero sync and packaging | Complete | Tagged Zotero papers should join manual PDFs without weakening the base install. | Publish the optional extra after ZotMD 0.5 reaches PyPI. |
| Agent and picker integration | Complete | Local papers should be discoverable before web retrieval from agent and picker workflows. | Preserve fresh-agent and picker checks against the accepted portable catalog. |

## Later

Publish the optional Zotero extra after ZotMD 0.5, then validate installation and local lookup from a clean public environment.

Defer Zotero-native and ZotMD-generated note integration to a separate design. That work must define note ownership, synchronization, conflict handling, privacy, and the relationship between notes and generated paper artifacts before changing the current source or catalog contracts.
