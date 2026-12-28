"""RipWeaver Catalogue FastAPI composition."""

import io
import re
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import __version__
from .accounts import (
    InstallationAuthenticationError,
    SupportCheckoutError,
    SupportRequiredError,
    attach_checkout,
    authenticate_installation,
    checkout_receipt,
    fulfill_support_order,
    prepare_support_order,
    register_installation,
    serve_lookup,
    usage_summary,
)
from .auth import bearer_dependency
from .clamav import (
    ClamAVAdapter,
    ContentSecurityError,
    ScannerHealth,
    ScanStatus,
    validate_content_stream_header,
    validate_zip_archive,
)
from .config import Settings, get_settings
from .consensus import get_consensus_help
from .database import build_engine, build_session_factory, session_dependency
from .family_plans import (
    FamilyPlanConflictError,
    FamilyPlanEnvelopeError,
    FamilyPlanLookupResponse,
    FamilyPlanNotFoundError,
    FamilyPlanQuarantineReceipt,
    FamilyPlanQuarantineSummary,
    list_quarantined_family_plans,
    lookup_published_family_plans,
    parse_family_plan_request,
    quarantine_family_plan,
    reject_quarantined_family_plan,
)
from .ingest import SubmissionEnvelopeError, parse_submission_request
from .models import Installation
from .payments import CheckoutProvider, PaymentProviderError, StripeCheckoutProvider
from .quarantine import (
    QuarantineConflictError,
    QuarantineNotFoundError,
    list_attachment_quarantine,
    list_quarantine,
    quarantine_attachment,
    quarantine_submission,
    reject_quarantined_attachment,
    reject_quarantined_submission,
)
from .repository import (
    CatalogueConflictError,
    CatalogueNotFoundError,
    approve_submission,
    list_submissions,
    reject_submission,
)
from .schemas import (
    AttachmentQuarantineReceipt,
    AttachmentQuarantineSummary,
    DiscHelpRecord,
    DiscRecord,
    InstallationReceipt,
    LookupRequest,
    LookupResponse,
    PaymentWebhookReceipt,
    QuarantineReceipt,
    QuarantineSummary,
    RejectionRequest,
    SubmissionReceipt,
    SubmissionSummary,
    SupportCheckoutInput,
    SupportCheckoutReceipt,
    SupportPolicy,
    SupportRequired,
    UsageSummary,
)
from .support import build_support_policy


class SchemaCapabilities(BaseModel):
    schema_version: Literal[4] = 4
    service_version: str
    public_lookup: bool = False
    installation_registration: bool = True
    metered_lookup: bool = True
    manual_lookup_after_prompt: bool = True
    contribution_credits: bool = False
    support_checkout: bool
    authenticated_submissions: bool = True
    automatic_piecewise_consensus: bool = False
    provisional_help: bool = True
    independent_quorum: Literal[2] = 2
    human_moderation_required: bool = True
    submissions_quarantined: bool = True
    quarantine_publication_enabled: bool = False
    attachments_accepted: bool = False
    media_accepted: bool = False
    family_plans_supported: bool = True
    family_plan_schema_version: Literal[1] = 1
    family_plan_submissions_quarantined: bool = True


def create_app(
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    checkout_provider: CheckoutProvider | None = None,
    clamav_adapter: ClamAVAdapter | None = None,
) -> FastAPI:
    selected_settings = settings or get_settings()
    selected_engine = engine or build_engine(selected_settings)
    session_factory = build_session_factory(selected_engine)
    get_session = session_dependency(session_factory)
    SessionDependency = Annotated[Session, Depends(get_session)]
    require_admin = bearer_dependency(selected_settings.admin_token, role="Admin")
    selected_checkout_provider = checkout_provider
    if selected_checkout_provider is None and selected_settings.stripe_is_ready:
        selected_checkout_provider = StripeCheckoutProvider(
            secret_key=selected_settings.stripe_secret_key.get_secret_value(),
            webhook_secret=(selected_settings.stripe_webhook_secret.get_secret_value()),
        )
    selected_clamav = clamav_adapter
    if selected_clamav is None and selected_settings.clamav_enabled:
        selected_clamav = ClamAVAdapter(
            host=selected_settings.clamav_host,
            port=selected_settings.clamav_port,
            connect_timeout=selected_settings.clamav_connect_timeout,
            read_timeout=selected_settings.clamav_read_timeout,
            total_scan_timeout=selected_settings.clamav_total_scan_timeout,
        )

    def require_installation(
        session: SessionDependency,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Installation:
        scheme, separator, token = (authorization or "").partition(" ")
        if separator != " " or scheme.casefold() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Installation authentication is required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            return authenticate_installation(session, token)
        except InstallationAuthenticationError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(exc),
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc

    application = FastAPI(
        title="RipWeaver Catalogue",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    application.add_middleware(
        TrustedHostMiddleware, allowed_hosts=selected_settings.allowed_hosts
    )

    @application.get("/health/live")
    def health_live() -> dict[str, str]:
        return {"status": "live"}

    @application.get("/health/ready")
    def health_ready(session: SessionDependency) -> dict[str, str]:
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database is unavailable",
            ) from exc

        # Path-safe scanner health verification
        if selected_settings.clamav_enabled and selected_clamav is not None:
            scanner_status = selected_clamav.check_health()
            if scanner_status in (ScannerHealth.UNAVAILABLE, ScannerHealth.FAILED):
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Malware scanner is unavailable",
                )

        return {"status": "ready"}

    @application.get("/v1/schema", response_model=SchemaCapabilities)
    def schema_capabilities() -> SchemaCapabilities:
        return SchemaCapabilities(
            service_version=__version__,
            support_checkout=selected_settings.stripe_is_ready,
            attachments_accepted=selected_settings.clamav_enabled,
        )

    @application.post(
        "/v1/installations/register",
        response_model=InstallationReceipt,
        status_code=status.HTTP_201_CREATED,
    )
    def create_installation(session: SessionDependency) -> InstallationReceipt:
        return register_installation(session)

    @application.get("/v1/support/policy", response_model=SupportPolicy)
    def support_policy() -> SupportPolicy:
        return build_support_policy(selected_settings)

    @application.get("/v1/account/usage", response_model=UsageSummary)
    def account_usage(
        session: SessionDependency,
        installation: Annotated[Installation, Depends(require_installation)],
    ) -> UsageSummary:
        return usage_summary(
            session, installation.installation_id, settings=selected_settings
        )

    @application.post("/v1/lookups/discs/{content_hash}", response_model=LookupResponse)
    def lookup_disc(
        content_hash: str,
        lookup_request: LookupRequest,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=16, max_length=200)
        ],
        session: SessionDependency,
        installation: Annotated[Installation, Depends(require_installation)],
    ) -> LookupResponse:
        if re.fullmatch(r"[0-9A-Fa-f]{32}", content_hash) is None:
            raise HTTPException(status_code=422, detail="Content hash is invalid")
        try:
            result = serve_lookup(
                session,
                installation,
                content_hash,
                lookup_request,
                idempotency_key=idempotency_key,
                settings=selected_settings,
            )
        except SupportRequiredError as exc:
            prompt = SupportRequired(
                message=(
                    "Automatic lookup credits are exhausted. Support RipWeaver, "
                    "or continue this lookup manually."
                ),
                usage=exc.usage,
                policy=build_support_policy(selected_settings),
            )
            raise HTTPException(status_code=402, detail=prompt.model_dump()) from exc
        except CatalogueConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="Disc is not catalogued")
        return result

    @application.get("/v1/help/discs/{content_hash}", response_model=DiscHelpRecord)
    def help_with_disc(
        content_hash: str,
        session: SessionDependency,
        _installation: Annotated[Installation, Depends(require_installation)],
    ) -> DiscHelpRecord:
        if re.fullmatch(r"[0-9A-Fa-f]{32}", content_hash) is None:
            raise HTTPException(status_code=422, detail="Content hash is invalid")
        result = get_consensus_help(session, content_hash)
        if result is None:
            raise HTTPException(status_code=404, detail="No candidate evidence exists")
        return result

    @application.post("/v1/support/checkout", response_model=SupportCheckoutReceipt)
    def create_support_checkout(
        payload: SupportCheckoutInput,
        idempotency_key: Annotated[
            str, Header(alias="Idempotency-Key", min_length=16, max_length=200)
        ],
        session: SessionDependency,
        installation: Annotated[Installation, Depends(require_installation)],
    ) -> SupportCheckoutReceipt:
        if selected_checkout_provider is None or not selected_settings.stripe_is_ready:
            raise HTTPException(
                status_code=503,
                detail="Support payments are not configured yet",
            )
        try:
            order = prepare_support_order(
                session,
                installation,
                payload,
                idempotency_key=idempotency_key,
                settings=selected_settings,
            )
            if order.checkout_url is None:
                checkout = selected_checkout_provider.create_checkout(
                    order_id=order.order_id,
                    installation_id=installation.installation_id,
                    amount_cents=order.amount_cents,
                    credit_count=order.credit_count,
                    support_rate_cents=order.support_rate_cents,
                    terms_version=order.terms_version,
                    success_url=selected_settings.stripe_success_url,
                    cancel_url=selected_settings.stripe_cancel_url,
                    idempotency_key=f"support-order-{order.order_id}",
                )
                order = attach_checkout(session, order, checkout)
            return checkout_receipt(order)
        except CatalogueConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SupportCheckoutError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except PaymentProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @application.post(
        "/v1/payments/stripe/webhook", response_model=PaymentWebhookReceipt
    )
    async def stripe_webhook(
        request: Request,
        session: SessionDependency,
        stripe_signature: Annotated[
            str | None, Header(alias="Stripe-Signature")
        ] = None,
    ) -> PaymentWebhookReceipt:
        if selected_checkout_provider is None or not selected_settings.stripe_is_ready:
            raise HTTPException(status_code=503, detail="Payments are not configured")
        try:
            event = selected_checkout_provider.verify_webhook(
                await request.body(), stripe_signature
            )
            fulfill_support_order(session, event)
        except PaymentProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SupportCheckoutError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return PaymentWebhookReceipt()

    @application.post(
        "/v1/submissions",
        response_model=QuarantineReceipt,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def create_submission(
        request: Request,
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=16,
                max_length=200,
                pattern=r"^[A-Za-z0-9._:-]+$",
            ),
        ],
        client_version: Annotated[
            str,
            Header(
                alias="X-RipWeaver-Version",
                min_length=1,
                max_length=64,
                pattern=r"^[A-Za-z0-9._+-]+$",
            ),
        ],
        session: SessionDependency,
        installation: Annotated[Installation, Depends(require_installation)],
    ) -> QuarantineReceipt:
        try:
            payload = await parse_submission_request(request)
            return quarantine_submission(
                session,
                payload,
                installation_id=installation.installation_id,
                idempotency_key=idempotency_key,
                client_version=client_version,
            )
        except SubmissionEnvelopeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except QuarantineConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.post(
        "/v1/attachments",
        response_model=AttachmentQuarantineReceipt,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def create_attachment(
        request: Request,
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=16,
                max_length=200,
                pattern=r"^[A-Za-z0-9._:-]+$",
            ),
        ],
        session: SessionDependency,
        installation: Annotated[Installation, Depends(require_installation)],
        ticket_id: Annotated[
            str | None,
            Header(
                alias="X-RipWeaver-Ticket-ID",
                min_length=1,
                max_length=64,
                pattern=r"^[A-Za-z0-9._:-]+$",
            ),
        ] = None,
        filename: Annotated[
            str | None,
            Header(alias="X-Attachment-Filename", max_length=255),
        ] = None,
    ) -> AttachmentQuarantineReceipt:
        """Scan an attachment via ClamAV and store clean bytes in pending quarantine."""
        if not selected_settings.clamav_enabled or selected_clamav is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Malware scanning service is not enabled",
            )

        # Fail closed if scanner is not healthy
        scanner_health = selected_clamav.check_health()
        if scanner_health in (ScannerHealth.UNAVAILABLE, ScannerHealth.FAILED):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Malware scanning service is unavailable",
            )
        if scanner_health == ScannerHealth.STARTING:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Malware scanning service is initializing",
            )

        content_type = (
            request.headers.get("content-type", "application/octet-stream")
            .partition(";")[0]
            .strip()
        )

        # Stream attachment bytes with size bounds
        body_chunks: list[bytes] = []
        total_size = 0
        async for chunk in request.stream():
            total_size += len(chunk)
            if total_size > selected_settings.max_attachment_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=(
                        "Attachment size exceeds maximum limit of "
                        f"{selected_settings.max_attachment_bytes} bytes"
                    ),
                )
            body_chunks.append(chunk)

        file_bytes = b"".join(body_chunks)
        if not file_bytes:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Attachment payload cannot be empty",
            )

        # Pre-scan inspection: validate headers and zip structure
        try:
            validate_content_stream_header(file_bytes[:256])
            if file_bytes.startswith(b"PK\x03\x04"):
                validate_zip_archive(file_bytes)
        except ContentSecurityError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

        # Scan with ClamAV INSTREAM protocol
        scan_res = selected_clamav.scan_stream(
            io.BytesIO(file_bytes),
            max_bytes=selected_settings.max_attachment_bytes,
        )

        if scan_res.status == ScanStatus.INFECTED:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Attachment rejected: malware signature detected",
            )
        if scan_res.status == ScanStatus.SIZE_LIMIT_EXCEEDED:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Attachment exceeded scanner size limit",
            )
        if scan_res.status == ScanStatus.CONTENT_REJECTED:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=scan_res.error_message or "Content security policy violation",
            )
        if not scan_res.is_clean:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Malware scan failed to complete safely",
            )

        # Store clean file in pending quarantine storage
        try:
            return quarantine_attachment(
                session,
                installation_id=installation.installation_id,
                idempotency_key=idempotency_key,
                file_bytes=file_bytes,
                original_filename=filename,
                file_sha256=scan_res.sha256 or "",
                detected_mime_type=content_type,
                scan_status=scan_res.status.value,
                scanner_version=scan_res.scanner_version,
                ticket_id=ticket_id,
                storage_dir=selected_settings.quarantine_attachment_dir,
            )
        except QuarantineConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.post(
        "/v1/family-plans/submissions",
        response_model=FamilyPlanQuarantineReceipt,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def create_family_plan_submission(
        request: Request,
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=16,
                max_length=200,
                pattern=r"^[A-Za-z0-9._:-]+$",
            ),
        ],
        client_version: Annotated[
            str,
            Header(
                alias="X-RipWeaver-Version",
                min_length=1,
                max_length=64,
                pattern=r"^[A-Za-z0-9._+-]+$",
            ),
        ],
        session: SessionDependency,
        installation: Annotated[Installation, Depends(require_installation)],
    ) -> FamilyPlanQuarantineReceipt:
        try:
            payload = await parse_family_plan_request(request)
            return quarantine_family_plan(
                session,
                payload,
                installation_id=installation.installation_id,
                idempotency_key=idempotency_key,
                client_version=client_version,
            )
        except FamilyPlanEnvelopeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except FamilyPlanConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get(
        "/v1/family-plans/by-fingerprint/{disc_fingerprint}",
        response_model=FamilyPlanLookupResponse,
    )
    def get_family_plans_by_fingerprint(
        disc_fingerprint: str,
        session: SessionDependency,
        _installation: Annotated[Installation, Depends(require_installation)],
        content_hash: Annotated[str | None, Query(max_length=32)] = None,
        title_index: Annotated[int | None, Query(ge=0, le=9999)] = None,
        duration_ms: Annotated[int | None, Query(ge=1, le=43_200_000)] = None,
    ) -> FamilyPlanLookupResponse:
        if re.fullmatch(r"[0-9a-fA-F]{16}", disc_fingerprint) is None:
            raise HTTPException(status_code=422, detail="Disc fingerprint is invalid")
        if (
            content_hash is not None
            and re.fullmatch(r"[0-9A-Fa-f]{32}", content_hash) is None
        ):
            raise HTTPException(status_code=422, detail="Content hash is invalid")
        result = lookup_published_family_plans(
            session,
            disc_fingerprint,
            content_hash=content_hash,
            title_index=title_index,
            duration_ms=duration_ms,
        )
        if result is None:
            raise HTTPException(
                status_code=404, detail="No family plans published for this disc"
            )
        return result

    @application.get(
        "/v1/admin/family-plans/quarantine",
        response_model=tuple[FamilyPlanQuarantineSummary, ...],
        dependencies=[Depends(require_admin)],
    )
    def quarantined_family_plans(
        session: SessionDependency,
        submission_status: Annotated[
            Literal["pending", "rejected"], Query(alias="status")
        ] = "pending",
        disc_fingerprint: Annotated[str | None, Query(max_length=16)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> tuple[FamilyPlanQuarantineSummary, ...]:
        if (
            disc_fingerprint is not None
            and re.fullmatch(r"[0-9a-fA-F]{16}", disc_fingerprint) is None
        ):
            raise HTTPException(status_code=422, detail="Disc fingerprint is invalid")
        return list_quarantined_family_plans(
            session,
            status=submission_status,
            disc_fingerprint=disc_fingerprint,
            limit=limit,
        )

    @application.post(
        "/v1/admin/family-plans/quarantine/{submission_id}/reject",
        response_model=FamilyPlanQuarantineReceipt,
        dependencies=[Depends(require_admin)],
    )
    def reject_family_plan_quarantine(
        submission_id: str,
        rejection: RejectionRequest,
        session: SessionDependency,
    ) -> FamilyPlanQuarantineReceipt:
        try:
            return reject_quarantined_family_plan(
                session, submission_id, reason_code=rejection.reason_code
            )
        except FamilyPlanNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FamilyPlanConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get(
        "/v1/admin/quarantine",
        response_model=tuple[QuarantineSummary, ...],
        dependencies=[Depends(require_admin)],
    )
    def quarantined_submissions(
        session: SessionDependency,
        submission_status: Annotated[
            Literal["pending", "rejected"], Query(alias="status")
        ] = "pending",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> tuple[QuarantineSummary, ...]:
        return list_quarantine(session, status=submission_status, limit=limit)

    @application.get(
        "/v1/admin/quarantine/attachments",
        response_model=tuple[AttachmentQuarantineSummary, ...],
        dependencies=[Depends(require_admin)],
    )
    def quarantined_attachments(
        session: SessionDependency,
        attachment_status: Annotated[
            Literal["pending", "rejected"], Query(alias="status")
        ] = "pending",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> tuple[AttachmentQuarantineSummary, ...]:
        return list_attachment_quarantine(
            session, status=attachment_status, limit=limit
        )

    @application.post(
        "/v1/admin/quarantine/attachments/{attachment_id}/reject",
        response_model=AttachmentQuarantineReceipt,
        dependencies=[Depends(require_admin)],
    )
    def reject_attachment(
        attachment_id: str,
        rejection: RejectionRequest,
        session: SessionDependency,
    ) -> AttachmentQuarantineReceipt:
        try:
            return reject_quarantined_attachment(
                session,
                attachment_id,
                reason_code=rejection.reason_code,
                storage_dir=selected_settings.quarantine_attachment_dir,
            )
        except QuarantineNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuarantineConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.post(
        "/v1/admin/quarantine/{submission_id}/reject",
        response_model=QuarantineReceipt,
        dependencies=[Depends(require_admin)],
    )
    def reject_quarantine(
        submission_id: str,
        rejection: RejectionRequest,
        session: SessionDependency,
    ) -> QuarantineReceipt:
        try:
            return reject_quarantined_submission(
                session, submission_id, reason_code=rejection.reason_code
            )
        except QuarantineNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except QuarantineConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get(
        "/v1/admin/submissions",
        response_model=tuple[SubmissionSummary, ...],
        dependencies=[Depends(require_admin)],
    )
    def pending_submissions(
        session: SessionDependency,
        submission_status: Annotated[
            Literal["pending", "accepted", "approved", "rejected"],
            Query(alias="status"),
        ] = "pending",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> tuple[SubmissionSummary, ...]:
        return list_submissions(session, status=submission_status, limit=limit)

    @application.post(
        "/v1/admin/submissions/{submission_id}/approve",
        response_model=DiscRecord,
        dependencies=[Depends(require_admin)],
    )
    def approve(submission_id: str, session: SessionDependency) -> DiscRecord:
        try:
            return approve_submission(session, submission_id)
        except CatalogueNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CatalogueConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.post(
        "/v1/admin/submissions/{submission_id}/reject",
        response_model=SubmissionReceipt,
        dependencies=[Depends(require_admin)],
    )
    def reject(
        submission_id: str,
        request: RejectionRequest,
        session: SessionDependency,
    ) -> SubmissionReceipt:
        try:
            return reject_submission(
                session, submission_id, reason_code=request.reason_code
            )
        except CatalogueNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CatalogueConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return application


app = create_app()
