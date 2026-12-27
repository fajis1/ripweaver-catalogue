"""Strict validation, quarantine persistence, and lookup for Family Plans."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import PublishedFamilyPlan, QuarantinedFamilyPlan

FAMILY_PLAN_VALIDATION_VERSION = 1
MAX_FAMILY_PLAN_BYTES = 1_048_576  # 1 MiB
MAX_FAMILY_PLAN_JSON_DEPTH = 16
MAX_FAMILY_PLAN_JSON_NODES = 100_000
DURATION_TOLERANCE_MS = 2000

_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")
_CONTENT_HASH_RE = re.compile(r"^[0-9A-F]{32}$")
_SOURCE_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_TIER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_FINDING_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

Millis = Annotated[int, Field(strict=True, ge=0, le=43_200_000)]
Category = Literal["profanity", "sexual_dialogue", "sexual_scene"]
Action = Literal["mute", "skip"]


class FamilyPlanEnvelopeError(ValueError):
    """A path- and payload-free rejection safe to return to a caller."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        super().__init__(detail)


class FamilyPlanConflictError(RuntimeError):
    """Raised when an immutable Family Plan operation conflicts."""


class FamilyPlanNotFoundError(RuntimeError):
    """Raised when a quarantined or published Family Plan does not exist."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class FamilyPlanRange(_StrictModel):
    start_ms: Millis
    end_ms: Millis

    @model_validator(mode="after")
    def _positive_length(self) -> FamilyPlanRange:
        if self.start_ms >= self.end_ms:
            raise ValueError("Range must have positive length")
        return self


class FamilyPlanEdit(FamilyPlanRange):
    action: Action


class FamilyPlanDecision(_StrictModel):
    finding_id: str = Field(pattern=_FINDING_ID_RE.pattern)
    category: Category
    modality: Literal["audio", "video"]
    tier: str | None = None
    uncertain: Annotated[bool, Field(strict=True)]
    original_start_ms: Millis
    original_end_ms: Millis
    final_decision: Literal["restore", "mute", "skip", "disabled"]
    final_start_ms: Millis | None = None
    final_end_ms: Millis | None = None
    user_modified: Annotated[bool, Field(strict=True)]
    source: Literal["ai_finding", "manual"]

    @model_validator(mode="after")
    def _validate_decision(self) -> FamilyPlanDecision:
        if self.original_start_ms >= self.original_end_ms:
            raise ValueError("Original span must have positive length")
        if self.tier is not None and _TIER_RE.fullmatch(self.tier) is None:
            raise ValueError("Tier token is invalid")
        if self.final_decision in ("restore", "disabled"):
            if self.final_start_ms is not None or self.final_end_ms is not None:
                raise ValueError("Restored or disabled decisions must omit final spans")
        else:
            if self.final_start_ms is None or self.final_end_ms is None:
                raise ValueError("Active mute/skip decisions require final spans")
            if self.final_start_ms >= self.final_end_ms:
                raise ValueError("Final span must have positive length")
        return self


class FamilyPlanSubmissionInput(_StrictModel):
    schema_version: Literal[1] = 1
    mode: Literal["ripweaver-family-plan"] = "ripweaver-family-plan"
    disc_fingerprint: str
    content_hash: str | None = None
    title_index: int | None = Field(default=None, strict=True, ge=0, le=9999)
    source_file: str | None = None
    segment_map: tuple[str, ...] = ()
    media_type: Literal["dvd", "bluray", "uhd"] | None = None
    media_title: str | None = Field(default=None, max_length=300)
    media_year: int | None = Field(default=None, strict=True, ge=1880, le=2100)
    duration_ms: int = Field(strict=True, gt=0, le=43_200_000)
    completed_categories: tuple[Category, ...]
    include_profanity: Annotated[bool, Field(strict=True)]
    revision_sha256: str = Field(pattern=_SHA256_RE.pattern)
    decisions: tuple[FamilyPlanDecision, ...] = Field(max_length=5000)
    range_restores: tuple[FamilyPlanRange, ...] = Field(default=(), max_length=500)
    effective_edits: tuple[FamilyPlanEdit, ...] = Field(default=(), max_length=5000)

    def _validate_identity_fields(self) -> None:
        if _FINGERPRINT_RE.fullmatch(self.disc_fingerprint) is None:
            raise ValueError("disc_fingerprint must be 16 lowercase hex characters")
        if (
            self.content_hash is not None
            and _CONTENT_HASH_RE.fullmatch(self.content_hash) is None
        ):
            raise ValueError("content_hash must be 32 uppercase hex characters")
        if (
            self.source_file is not None
            and _SOURCE_FILE_RE.fullmatch(self.source_file) is None
        ):
            raise ValueError("source_file token is invalid")
        if any(_SEGMENT_RE.fullmatch(part) is None for part in self.segment_map):
            raise ValueError("segment_map contains an invalid token")
        if self.media_title is not None and (
            "/" in self.media_title
            or "\\" in self.media_title
            or any(ord(ch) < 32 for ch in self.media_title)
        ):
            raise ValueError("media_title must not contain path separators or controls")

    def _validate_timeline_bounds(self) -> None:
        if len(set(self.completed_categories)) != len(self.completed_categories):
            raise ValueError("completed_categories must be unique")
        if len({row.finding_id for row in self.decisions}) != len(self.decisions):
            raise ValueError("decision finding_id values must be unique")
        for row in self.decisions:
            if row.original_end_ms > self.duration_ms or (
                row.final_end_ms is not None and row.final_end_ms > self.duration_ms
            ):
                raise ValueError("decision span exceeds duration_ms")
        if any(item.end_ms > self.duration_ms for item in self.range_restores):
            raise ValueError("range_restore exceeds duration_ms")
        if any(edit.end_ms > self.duration_ms for edit in self.effective_edits):
            raise ValueError("effective_edit exceeds duration_ms")

    @model_validator(mode="after")
    def _validate_payload(self) -> FamilyPlanSubmissionInput:
        self._validate_identity_fields()
        self._validate_timeline_bounds()
        return self


class FamilyPlanQuarantineReceipt(BaseModel):
    submission_id: str
    disc_fingerprint: str
    payload_sha256: str
    status: Literal["pending", "rejected"]
    validation_version: Literal[1] = 1
    publication_eligible: Literal[False] = False


class FamilyPlanQuarantineSummary(FamilyPlanQuarantineReceipt):
    content_hash: str | None = None
    title_index: int | None = None
    duration_ms: int
    client_version: str
    rejection_code: str | None = None
    created_at: str
    reviewed_at: str | None = None
    promoted_plan_id: str | None = None


class PublishedFamilyPlanEntry(BaseModel):
    plan_id: str
    content_hash: str | None = None
    title_index: int | None = None
    state: Literal["confirmed", "provisional"]
    independent_support: int
    plan: dict[str, object]


class FamilyPlanLookupResponse(BaseModel):
    disc_fingerprint: str
    plans: tuple[PublishedFamilyPlanEntry, ...]


def _unique_object(pairs: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise FamilyPlanEnvelopeError(
                422, "Family plan JSON contains duplicate object keys"
            )
        result[key] = value
    return result


def _reject_non_finite(_value: str) -> None:
    raise FamilyPlanEnvelopeError(422, "Family plan JSON contains a non-finite number")


def _validate_shape(value: object) -> None:
    nodes = 0
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        nodes += 1
        if nodes > MAX_FAMILY_PLAN_JSON_NODES:
            raise FamilyPlanEnvelopeError(422, "Family plan JSON is too complex")
        if depth > MAX_FAMILY_PLAN_JSON_DEPTH:
            raise FamilyPlanEnvelopeError(422, "Family plan JSON is nested too deeply")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)


async def parse_family_plan_request(request: Request) -> FamilyPlanSubmissionInput:
    """Read and strictly validate one bounded Family Plan JSON upload."""

    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().casefold() != "application/json":
        raise FamilyPlanEnvelopeError(
            415, "Family plan submissions require application/json"
        )
    content_encoding = request.headers.get("content-encoding", "identity")
    if content_encoding.strip().casefold() not in {"", "identity"}:
        raise FamilyPlanEnvelopeError(
            415, "Compressed family plan submissions are not accepted"
        )
    declared_length = request.headers.get("content-length")
    if declared_length is not None:
        try:
            parsed_length = int(declared_length)
        except ValueError as exc:
            raise FamilyPlanEnvelopeError(
                400, "Family plan Content-Length is invalid"
            ) from exc
        if parsed_length < 0:
            raise FamilyPlanEnvelopeError(400, "Family plan Content-Length is invalid")
        if parsed_length > MAX_FAMILY_PLAN_BYTES:
            raise FamilyPlanEnvelopeError(413, "Family plan body is too large")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_FAMILY_PLAN_BYTES:
            raise FamilyPlanEnvelopeError(413, "Family plan body is too large")
        body.extend(chunk)
    if not body:
        raise FamilyPlanEnvelopeError(422, "Family plan body is empty")
    try:
        document = json.loads(
            bytes(body).decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_non_finite,
        )
    except FamilyPlanEnvelopeError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise FamilyPlanEnvelopeError(
            422, "Family plan body is not valid JSON"
        ) from exc
    _validate_shape(document)
    if not isinstance(document, dict):
        raise FamilyPlanEnvelopeError(422, "Family plan body must be a JSON object")
    try:
        return FamilyPlanSubmissionInput.model_validate(document)
    except ValidationError as exc:
        raise FamilyPlanEnvelopeError(
            422, "Family plan body failed strict validation"
        ) from exc


def canonical_family_plan_payload(
    payload: FamilyPlanSubmissionInput,
) -> tuple[str, str]:
    encoded = json.dumps(
        payload.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return encoded, digest


def _quarantine_receipt(row: QuarantinedFamilyPlan) -> FamilyPlanQuarantineReceipt:
    return FamilyPlanQuarantineReceipt(
        submission_id=row.submission_id,
        disc_fingerprint=row.disc_fingerprint,
        payload_sha256=row.payload_sha256,
        status=row.status,  # type: ignore[arg-type]
        validation_version=row.validation_version,  # type: ignore[arg-type]
    )


def quarantine_family_plan(
    session: Session,
    payload: FamilyPlanSubmissionInput,
    *,
    installation_id: str,
    idempotency_key: str,
    client_version: str,
) -> FamilyPlanQuarantineReceipt:
    """Persist one validated Family Plan into pending quarantine only."""

    encoded, payload_sha256 = canonical_family_plan_payload(payload)
    idempotency_sha256 = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    existing = session.scalar(
        select(QuarantinedFamilyPlan).where(
            QuarantinedFamilyPlan.installation_id == installation_id,
            QuarantinedFamilyPlan.idempotency_key_sha256 == idempotency_sha256,
        )
    )
    if existing is not None:
        if existing.payload_sha256 != payload_sha256:
            raise FamilyPlanConflictError(
                "Idempotency key was already used for a different family plan"
            )
        return _quarantine_receipt(existing)

    row = QuarantinedFamilyPlan(
        submission_id=str(uuid.uuid4()),
        installation_id=installation_id,
        disc_fingerprint=payload.disc_fingerprint,
        content_hash=payload.content_hash,
        title_index=payload.title_index,
        duration_ms=payload.duration_ms,
        payload_sha256=payload_sha256,
        payload_json=encoded,
        idempotency_key_sha256=idempotency_sha256,
        client_version=client_version,
        validation_version=FAMILY_PLAN_VALIDATION_VERSION,
        status="pending",
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise FamilyPlanConflictError(
            "Family plan could not be quarantined idempotently"
        ) from exc
    return _quarantine_receipt(row)


def list_quarantined_family_plans(
    session: Session,
    *,
    status: str = "pending",
    disc_fingerprint: str | None = None,
    limit: int = 100,
) -> tuple[FamilyPlanQuarantineSummary, ...]:
    query = select(QuarantinedFamilyPlan).where(QuarantinedFamilyPlan.status == status)
    if disc_fingerprint is not None:
        query = query.where(
            QuarantinedFamilyPlan.disc_fingerprint == disc_fingerprint.strip().lower()
        )
    rows = session.scalars(
        query.order_by(QuarantinedFamilyPlan.created_at).limit(limit)
    ).all()
    if not rows:
        return ()
    fps = {row.disc_fingerprint for row in rows}
    promoted_rows = session.scalars(
        select(PublishedFamilyPlan).where(
            PublishedFamilyPlan.disc_fingerprint.in_(fps),
            PublishedFamilyPlan.active.is_(True),
        )
    ).all()
    promoted_by_key = {
        (item.disc_fingerprint, item.payload_sha256): item.plan_id
        for item in promoted_rows
    }
    return tuple(
        FamilyPlanQuarantineSummary(
            **_quarantine_receipt(row).model_dump(),
            content_hash=row.content_hash,
            title_index=row.title_index,
            duration_ms=row.duration_ms,
            client_version=row.client_version,
            rejection_code=row.rejection_code,
            created_at=row.created_at.isoformat(),
            reviewed_at=row.reviewed_at.isoformat() if row.reviewed_at else None,
            promoted_plan_id=promoted_by_key.get(
                (row.disc_fingerprint, row.payload_sha256)
            ),
        )
        for row in rows
    )


def reject_quarantined_family_plan(
    session: Session, submission_id: str, *, reason_code: str
) -> FamilyPlanQuarantineReceipt:
    row = session.get(QuarantinedFamilyPlan, submission_id)
    if row is None:
        raise FamilyPlanNotFoundError("Quarantined family plan does not exist")
    if row.status == "rejected":
        if row.rejection_code != reason_code:
            raise FamilyPlanConflictError(
                "Family plan was already rejected with a different reason"
            )
        return _quarantine_receipt(row)
    if row.status != "pending":
        raise FamilyPlanConflictError("Only pending family plans can be rejected")
    row.status = "rejected"
    row.rejection_code = reason_code
    row.reviewed_at = datetime.now(UTC)
    session.commit()
    return _quarantine_receipt(row)


def promote_quarantined_family_plan(
    session: Session,
    submission_id: str,
    *,
    state: Literal["confirmed", "provisional"] = "confirmed",
    independent_support: int = 1,
) -> PublishedFamilyPlan:
    """Trusted server-side promotion from pending quarantine to published lookup."""

    if state not in ("confirmed", "provisional"):
        raise FamilyPlanConflictError("Invalid published family plan state")
    if independent_support < 1:
        raise FamilyPlanConflictError("independent_support must be at least 1")
    row = session.get(QuarantinedFamilyPlan, submission_id)
    if row is None:
        raise FamilyPlanNotFoundError("Quarantined family plan does not exist")
    if row.status != "pending":
        raise FamilyPlanConflictError("Only pending family plans can be promoted")

    validated = FamilyPlanSubmissionInput.model_validate_json(row.payload_json)
    encoded, digest = canonical_family_plan_payload(validated)
    existing = session.scalar(
        select(PublishedFamilyPlan).where(
            PublishedFamilyPlan.disc_fingerprint == validated.disc_fingerprint,
            PublishedFamilyPlan.payload_sha256 == digest,
        )
    )
    if existing is not None:
        existing.state = state
        existing.independent_support = max(
            existing.independent_support, independent_support
        )
        existing.active = True
        existing.updated_at = datetime.now(UTC)
        session.commit()
        session.refresh(existing)
        return existing

    now = datetime.now(UTC)
    published = PublishedFamilyPlan(
        plan_id=str(uuid.uuid4()),
        disc_fingerprint=validated.disc_fingerprint,
        content_hash=validated.content_hash,
        title_index=validated.title_index,
        duration_ms=validated.duration_ms,
        state=state,
        independent_support=independent_support,
        payload_sha256=digest,
        payload_json=encoded,
        source_submission_id=row.submission_id,
        active=True,
        published_at=now,
        updated_at=now,
    )
    session.add(published)
    row.reviewed_at = now
    session.commit()
    session.refresh(published)
    return published


def lookup_published_family_plans(
    session: Session,
    disc_fingerprint: str,
    *,
    content_hash: str | None = None,
    title_index: int | None = None,
    duration_ms: int | None = None,
) -> FamilyPlanLookupResponse | None:
    norm_fp = disc_fingerprint.strip().lower()
    query = select(PublishedFamilyPlan).where(
        PublishedFamilyPlan.disc_fingerprint == norm_fp,
        PublishedFamilyPlan.active.is_(True),
    )
    if content_hash is not None:
        query = query.where(
            PublishedFamilyPlan.content_hash == content_hash.strip().upper()
        )
    if title_index is not None:
        query = query.where(PublishedFamilyPlan.title_index == title_index)
    if duration_ms is not None:
        query = query.where(
            PublishedFamilyPlan.duration_ms >= duration_ms - DURATION_TOLERANCE_MS,
            PublishedFamilyPlan.duration_ms <= duration_ms + DURATION_TOLERANCE_MS,
        )
    rows = session.scalars(query).all()
    if not rows:
        return None
    rows.sort(
        key=lambda item: (
            0 if item.state == "confirmed" else 1,
            -item.independent_support,
            -item.published_at.timestamp(),
        )
    )
    entries = tuple(
        PublishedFamilyPlanEntry(
            plan_id=item.plan_id,
            content_hash=item.content_hash,
            title_index=item.title_index,
            state=item.state,  # type: ignore[arg-type]
            independent_support=item.independent_support,
            plan=json.loads(item.payload_json),
        )
        for item in rows
    )
    return FamilyPlanLookupResponse(disc_fingerprint=norm_fp, plans=entries)


def list_published_family_plans(
    session: Session,
    *,
    disc_fingerprint: str | None = None,
    include_inactive: bool = False,
    limit: int = 100,
) -> tuple[PublishedFamilyPlan, ...]:
    query = select(PublishedFamilyPlan)
    if not include_inactive:
        query = query.where(PublishedFamilyPlan.active.is_(True))
    if disc_fingerprint is not None:
        query = query.where(
            PublishedFamilyPlan.disc_fingerprint == disc_fingerprint.strip().lower()
        )
    return tuple(
        session.scalars(
            query.order_by(PublishedFamilyPlan.published_at.desc()).limit(limit)
        ).all()
    )


def deactivate_published_family_plan(
    session: Session, plan_id: str
) -> PublishedFamilyPlan:
    row = session.get(PublishedFamilyPlan, plan_id)
    if row is None:
        raise FamilyPlanNotFoundError("Published family plan does not exist")
    row.active = False
    row.updated_at = datetime.now(UTC)
    session.commit()
    session.refresh(row)
    return row
