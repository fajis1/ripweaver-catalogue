"""Pending-only persistence for validated catalogue submissions and clean-scanned attachments."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .ingest import VALIDATION_VERSION
from .models import QuarantinedAttachment, QuarantinedSubmission
from .schemas import (
    AttachmentQuarantineReceipt,
    AttachmentQuarantineSummary,
    DiscSubmissionInput,
    QuarantineReceipt,
    QuarantineSummary,
)


class QuarantineConflictError(RuntimeError):
    """Raised when an immutable quarantine operation conflicts."""


class QuarantineNotFoundError(RuntimeError):
    """Raised when a private quarantine record does not exist."""


def canonical_payload(payload: DiscSubmissionInput) -> tuple[str, str]:
    encoded = json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return encoded, digest


def _receipt(row: QuarantinedSubmission) -> QuarantineReceipt:
    return QuarantineReceipt(
        submission_id=row.submission_id,
        content_hash=row.content_hash,
        payload_sha256=row.payload_sha256,
        status=row.status,
        validation_version=row.validation_version,
    )


def _attachment_receipt(row: QuarantinedAttachment) -> AttachmentQuarantineReceipt:
    return AttachmentQuarantineReceipt(
        attachment_id=row.attachment_id,
        ticket_id=row.ticket_id,
        sanitized_filename=row.sanitized_filename,
        file_sha256=row.file_sha256,
        size_bytes=row.size_bytes,
        detected_mime_type=row.detected_mime_type,
        scan_status=row.scan_status,
        status=row.status,
    )


def sanitize_filename(filename: str | None) -> str:
    """Sanitize client-provided filename to prevent path traversal and unsafe characters."""
    if not filename:
        return "attachment.dat"

    # Remove any directory separators (both POSIX and Windows)
    basename = os.path.basename(filename.replace("\\", "/"))
    # Remove control characters and null bytes
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", basename).strip(". ")
    # Replace unsafe characters
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", cleaned)
    if not safe or safe in (".", ".."):
        return "attachment.dat"
    return safe[:200]


def quarantine_submission(
    session: Session,
    payload: DiscSubmissionInput,
    *,
    installation_id: str,
    idempotency_key: str,
    client_version: str,
) -> QuarantineReceipt:
    """Store one validated claim without creating publication-linked rows."""

    encoded, payload_sha256 = canonical_payload(payload)
    idempotency_sha256 = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    existing = session.scalar(
        select(QuarantinedSubmission).where(
            QuarantinedSubmission.installation_id == installation_id,
            QuarantinedSubmission.idempotency_key_sha256 == idempotency_sha256,
        )
    )
    if existing is not None:
        if existing.payload_sha256 != payload_sha256:
            raise QuarantineConflictError(
                "Idempotency key was already used for a different submission"
            )
        return _receipt(existing)

    row = QuarantinedSubmission(
        submission_id=str(uuid.uuid4()),
        installation_id=installation_id,
        content_hash=payload.content_hash,
        payload_sha256=payload_sha256,
        payload_json=encoded,
        idempotency_key_sha256=idempotency_sha256,
        client_version=client_version,
        validation_version=VALIDATION_VERSION,
        status="pending",
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise QuarantineConflictError(
            "Submission could not be quarantined idempotently"
        ) from exc
    return _receipt(row)


def list_quarantine(
    session: Session, *, status: str = "pending", limit: int = 100
) -> tuple[QuarantineSummary, ...]:
    rows = session.scalars(
        select(QuarantinedSubmission)
        .where(QuarantinedSubmission.status == status)
        .order_by(QuarantinedSubmission.created_at)
        .limit(limit)
    ).all()
    return tuple(
        QuarantineSummary(
            **_receipt(row).model_dump(),
            client_version=row.client_version,
            rejection_code=row.rejection_code,
            created_at=row.created_at.isoformat(),
            reviewed_at=row.reviewed_at.isoformat() if row.reviewed_at else None,
        )
        for row in rows
    )


def reject_quarantined_submission(
    session: Session, submission_id: str, *, reason_code: str
) -> QuarantineReceipt:
    row = session.get(QuarantinedSubmission, submission_id)
    if row is None:
        raise QuarantineNotFoundError("Quarantined submission does not exist")
    if row.status == "rejected":
        if row.rejection_code != reason_code:
            raise QuarantineConflictError(
                "Submission was already rejected with a different reason"
            )
        return _receipt(row)
    if row.status != "pending":
        raise QuarantineConflictError("Only pending submissions can be rejected")
    row.status = "rejected"
    row.rejection_code = reason_code
    row.reviewed_at = datetime.now(UTC)
    session.commit()
    return _receipt(row)


def quarantine_attachment(
    session: Session,
    *,
    installation_id: str,
    idempotency_key: str,
    file_bytes: bytes,
    original_filename: str | None,
    file_sha256: str,
    detected_mime_type: str,
    scan_status: str,
    scanner_version: str | None = None,
    ticket_id: str | None = None,
    storage_dir: str | Path,
) -> AttachmentQuarantineReceipt:
    """Save clean attachment to non-executable pending quarantine storage and persist record."""
    idempotency_sha256 = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    existing = session.scalar(
        select(QuarantinedAttachment).where(
            QuarantinedAttachment.installation_id == installation_id,
            QuarantinedAttachment.idempotency_key_sha256 == idempotency_sha256,
        )
    )
    if existing is not None:
        if existing.file_sha256 != file_sha256:
            raise QuarantineConflictError(
                "Idempotency key was already used for a different attachment"
            )
        return _attachment_receipt(existing)

    attachment_id = str(uuid.uuid4())
    stored_filename = f"{attachment_id}.dat"
    sanitized = sanitize_filename(original_filename)

    # Ensure storage directory exists and write file securely with 0600 permissions
    target_dir = Path(storage_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / stored_filename

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(str(target_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(file_bytes)
    except Exception:
        if target_path.exists():
            target_path.unlink(missing_ok=True)
        raise

    row = QuarantinedAttachment(
        attachment_id=attachment_id,
        installation_id=installation_id,
        ticket_id=ticket_id,
        stored_filename=stored_filename,
        sanitized_filename=sanitized,
        file_sha256=file_sha256,
        size_bytes=len(file_bytes),
        detected_mime_type=detected_mime_type,
        scan_status=scan_status,
        scanner_version=scanner_version,
        idempotency_key_sha256=idempotency_sha256,
        status="pending",
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        target_path.unlink(missing_ok=True)
        raise QuarantineConflictError(
            "Attachment could not be quarantined idempotently"
        ) from exc

    return _attachment_receipt(row)


def list_attachment_quarantine(
    session: Session, *, status: str = "pending", limit: int = 100
) -> tuple[AttachmentQuarantineSummary, ...]:
    rows = session.scalars(
        select(QuarantinedAttachment)
        .where(QuarantinedAttachment.status == status)
        .order_by(QuarantinedAttachment.created_at)
        .limit(limit)
    ).all()
    return tuple(
        AttachmentQuarantineSummary(
            **_attachment_receipt(row).model_dump(),
            created_at=row.created_at.isoformat(),
            reviewed_at=row.reviewed_at.isoformat() if row.reviewed_at else None,
            rejection_code=row.rejection_code,
        )
        for row in rows
    )


def reject_quarantined_attachment(
    session: Session,
    attachment_id: str,
    *,
    reason_code: str,
    storage_dir: str | Path | None = None,
) -> AttachmentQuarantineReceipt:
    row = session.get(QuarantinedAttachment, attachment_id)
    if row is None:
        raise QuarantineNotFoundError("Quarantined attachment does not exist")
    if row.status == "rejected":
        if row.rejection_code != reason_code:
            raise QuarantineConflictError(
                "Attachment was already rejected with a different reason"
            )
        return _attachment_receipt(row)
    if row.status != "pending":
        raise QuarantineConflictError("Only pending attachments can be rejected")

    row.status = "rejected"
    row.rejection_code = reason_code
    row.reviewed_at = datetime.now(UTC)

    # Clean up quarantined file on disk upon rejection if storage_dir is provided
    if storage_dir:
        file_path = Path(storage_dir) / row.stored_filename
        file_path.unlink(missing_ok=True)

    session.commit()
    return _attachment_receipt(row)
