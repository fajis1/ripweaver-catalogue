"""Server-side operator CLI for reviewing and promoting Family Plans."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence

from pydantic import SecretStr
from sqlalchemy.orm import Session

from .config import Settings, get_settings
from .database import build_engine, build_session_factory
from .family_plans import (
    FamilyPlanConflictError,
    FamilyPlanNotFoundError,
    deactivate_published_family_plan,
    list_published_family_plans,
    list_quarantined_family_plans,
    promote_quarantined_family_plan,
    reject_quarantined_family_plan,
)
from .models import QuarantinedFamilyPlan


def _open_engine(database_url: str | None):
    if database_url:
        settings = Settings(
            database_url=SecretStr(database_url),
            admin_token=SecretStr("cli-operator-placeholder-token-not-used-for-http"),
        )
    else:
        settings = get_settings()
    return build_engine(settings)


def _cmd_list_quarantine(session: Session, args: argparse.Namespace) -> dict:
    items = list_quarantined_family_plans(
        session,
        status=args.status,
        disc_fingerprint=args.fingerprint,
        limit=args.limit,
    )
    return {"items": [item.model_dump() for item in items]}


def _cmd_inspect(session: Session, args: argparse.Namespace) -> dict:
    row = session.get(QuarantinedFamilyPlan, args.submission_id)
    if row is None:
        raise FamilyPlanNotFoundError("Quarantined family plan does not exist")
    payload = json.loads(row.payload_json)
    return {
        "submission_id": row.submission_id,
        "status": row.status,
        "disc_fingerprint": row.disc_fingerprint,
        "content_hash": row.content_hash,
        "title_index": row.title_index,
        "duration_ms": row.duration_ms,
        "media_title": payload.get("media_title"),
        "media_year": payload.get("media_year"),
        "include_profanity": payload.get("include_profanity"),
        "completed_categories": payload.get("completed_categories"),
        "decision_count": len(payload.get("decisions", [])),
        "effective_edits": payload.get("effective_edits", []),
        "range_restores": payload.get("range_restores", []),
        "payload_sha256": row.payload_sha256,
        "client_version": row.client_version,
        "rejection_code": row.rejection_code,
        "created_at": row.created_at.isoformat(),
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }


def _cmd_promote(session: Session, args: argparse.Namespace) -> dict:
    published = promote_quarantined_family_plan(
        session,
        args.submission_id,
        state=args.state,
        independent_support=args.support,
    )
    return {
        "plan_id": published.plan_id,
        "disc_fingerprint": published.disc_fingerprint,
        "content_hash": published.content_hash,
        "title_index": published.title_index,
        "duration_ms": published.duration_ms,
        "state": published.state,
        "independent_support": published.independent_support,
        "payload_sha256": published.payload_sha256,
        "active": published.active,
        "source_submission_id": published.source_submission_id,
    }


def _cmd_reject(session: Session, args: argparse.Namespace) -> dict:
    receipt = reject_quarantined_family_plan(
        session, args.submission_id, reason_code=args.reason
    )
    return receipt.model_dump()


def _cmd_list_published(session: Session, args: argparse.Namespace) -> dict:
    rows = list_published_family_plans(
        session,
        disc_fingerprint=args.fingerprint,
        include_inactive=args.include_inactive,
        limit=args.limit,
    )
    return {
        "items": [
            {
                "plan_id": row.plan_id,
                "disc_fingerprint": row.disc_fingerprint,
                "content_hash": row.content_hash,
                "title_index": row.title_index,
                "duration_ms": row.duration_ms,
                "state": row.state,
                "independent_support": row.independent_support,
                "payload_sha256": row.payload_sha256,
                "active": row.active,
                "source_submission_id": row.source_submission_id,
                "published_at": row.published_at.isoformat(),
            }
            for row in rows
        ]
    }


def _cmd_deactivate(session: Session, args: argparse.Namespace) -> dict:
    row = deactivate_published_family_plan(session, args.plan_id)
    return {"plan_id": row.plan_id, "active": row.active}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ripweaver_catalogue.family_plan_cli",
        description="Operator moderation CLI for RipWeaver Family Plans.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Optional explicit SQLAlchemy URL (defaults to .env settings).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list_q = sub.add_parser("list-quarantine", help="List quarantined Family Plans.")
    p_list_q.add_argument(
        "--status", choices=("pending", "rejected"), default="pending"
    )
    p_list_q.add_argument("--fingerprint", default=None)
    p_list_q.add_argument("--limit", type=int, default=50)

    p_inspect = sub.add_parser("inspect", help="Inspect one quarantined Family Plan.")
    p_inspect.add_argument("submission_id")

    p_promote = sub.add_parser(
        "promote", help="Promote a pending quarantined Family Plan for lookup."
    )
    p_promote.add_argument("submission_id")
    p_promote.add_argument(
        "--state", choices=("confirmed", "provisional"), default="confirmed"
    )
    p_promote.add_argument("--support", type=int, default=1)

    p_reject = sub.add_parser("reject", help="Reject a quarantined Family Plan.")
    p_reject.add_argument("submission_id")
    p_reject.add_argument("--reason", required=True)

    p_list_p = sub.add_parser("list-published", help="List published Family Plans.")
    p_list_p.add_argument("--fingerprint", default=None)
    p_list_p.add_argument("--include-inactive", action="store_true")
    p_list_p.add_argument("--limit", type=int, default=50)

    p_deact = sub.add_parser(
        "deactivate", help="Deactivate a published Family Plan from lookup."
    )
    p_deact.add_argument("plan_id")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "list-quarantine": _cmd_list_quarantine,
        "inspect": _cmd_inspect,
        "promote": _cmd_promote,
        "reject": _cmd_reject,
        "list-published": _cmd_list_published,
        "deactivate": _cmd_deactivate,
    }
    engine = _open_engine(args.database_url)
    try:
        session_factory = build_session_factory(engine)
        with session_factory() as session:
            result = handlers[args.command](session, args)
        print(json.dumps(result, indent=2))
        return 0
    except (FamilyPlanNotFoundError, FamilyPlanConflictError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
