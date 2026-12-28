# Catalogue security boundaries

## Repository separation

This repository contains the server only. It must not be added to the RipWeaver
desktop repository as a submodule, package dependency, build input, or installer
asset. The desktop may share only a secret-free protocol specification, public
signature-verification keys, and synthetic test vectors.

Server database credentials, administrator credentials, deployment files, and
future signing private keys must remain server-side. Catalogue responses contain
metadata only and must never become an update or executable-delivery channel.

## Public submission quarantine

Every request to `POST /v1/submissions` is untrusted. The boundary:

1. requires `application/json` without content encoding;
2. enforces a 256 KiB limit while streaming, independent of `Content-Length`;
3. rejects duplicate object keys, non-finite numbers, excessive nesting and
   excessive JSON node counts;
4. validates the exact Pydantic schema with unknown fields forbidden;
5. rejects paths, unsafe identifiers, control characters, duplicate structural
   identifiers, invalid assignments and containment cycles; and
6. canonicalizes and hashes the validated model before persistence.

Validated requests are inserted only into `submission_quarantine`. Its database
constraint permits `pending` and `rejected` status values only. It references an
installation identity but has no relationship to catalogue revisions, consensus
assertions, consensus results, lookup events, or credits.

There is a private rejection route and deliberately no approve, promote, vote,
credit, or publish route for quarantine IDs. Legacy approval routes query the
historical `submissions` table and therefore cannot resolve a quarantine ID.

## Trouble-ticket attachment quarantine and malware scanning

Requests to `POST /v1/attachments` accept diagnostic logs and trouble-ticket
attachments under strict multi-layer defense:

1. Requires installation bearer authentication (`require_installation`).
2. Enforces application-level streaming size limits (default 10 MiB, max 50 MiB).
3. Pre-scan content inspection rejects executable payloads (PE, ELF, Mach-O, scripts).
4. Deep archive inspection rejects password-protected/encrypted archives, archive
   bombs, path traversals, and excessive nesting.
5. Scans streaming bytes via private ClamAV sidecar (`clamav`) over the
   internal-only `scanner` Docker network using the clamd `INSTREAM` protocol.
6. Separates signature updates into `clamav-updater` (FreshClam only, on
   `clamav-egress`), mounting the shared `clamav-db` volume read-only into
   `clamav` so the scanning daemon never requires outbound internet access.
   Engine updates remain separate and require pulling a newer image.
7. Fail-closed architecture: if ClamAV is unavailable, initializing, times out, or
   returns an error, the upload is rejected immediately (HTTP 503/422).
8. Infected files or scan failures leave zero files on disk and create no records.
9. Only clean-scanned files enter the non-executable pending quarantine directory
   with opaque generated UUID filenames (`<uuid4>.dat`) and `0600` permissions.
10. Stored in the `attachment_quarantine` table with status `pending` (constraint:
    only `pending` or `rejected`).
11. Antivirus-clean status does not publish or approve anything. Quarantined
    attachments have no route to the published catalogue, lookup engine, or
    static web assets.

## Published catalogue

Public lookups may continue to read already-reviewed revisions and historical
consensus records. The public submission route cannot create or modify either
source. Tests for historical consensus seed isolated databases through an
explicitly guarded trusted-internal function; production API composition does
not import that function.

The compatibility content hash is an identifier, not security authentication or
proof that a physical disc was observed. A future promotion design must add
independent trust, corroboration, rollback, and response signing before any
quarantined claim can influence clients. That future work must use a new,
reviewed boundary rather than adding an approval method to the quarantine.

## Next cryptographic milestone

The next protocol milestone is per-installation proof of key possession for
submissions and server-signed catalogue responses. Until that is complete,
quarantined data remains non-publishable and protocol schema version 4 advertises
`submissions_quarantined: true` and
`quarantine_publication_enabled: false`.
