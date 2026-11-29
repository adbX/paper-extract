# Roadmap

`paper-extract` turns local scientific-paper PDFs into a durable Markdown library with structured cards and extracted results. Its current direction is an offline-first library whose writer commands reconcile manual PDFs and Zotero-managed sources, while read-only commands consume portable catalog snapshots without requiring machine-local source state.

## Current focus

Prepare 0.2.0 for installation from GitHub. A reader should be able to preview a manual-PDF workspace locally, opt into read-only Zotero discovery, or configure a separate SSH worker without changing how completed bundles are published and queried.

## Workstreams

| Workstream | State | Why | Next |
|---|---|---|---|
| Source identity and portable manifests | Implemented | Server-independent paper identity, exact document hashes, artifact checksums, and generation provenance must survive host changes. | Keep migration explicit and limited to verified bundles. |
| Deterministic cards | Implemented | Cards must not retain malformed metadata, placeholders, broken paper links, unbounded provider output requests, or hidden automatic retries. | Preserve exact prompt and generation-input hashes during migration and approved batches. |
| Catalog and local query | Implemented | Agents need deterministic offline lookup by bibliographic identifiers and metadata. | Verify catalog reconstruction after successful remote collection. |
| Zotero discovery and attachment selection | Implemented | All eligible bibliographic records must remain visible without guessing among PDFs or mutating Zotero. | Keep later scans read-only and revalidate saved attachment choices. |
| Local and remote execution | Implemented | A coordinator can disconnect after approval and retrieve complete results later without rerunning paid work. | Keep local-default execution and generic remote profiles on the same approved-job contract. |

## Later

Release tagging and package-index publication are separate decisions.

Defer Zotero-native and ZotMD-generated note integration to a separate design. That work must define note ownership, synchronization, conflict handling, privacy, and the relationship between notes and generated paper artifacts before changing the current source or catalog contracts.
