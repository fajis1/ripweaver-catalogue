from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ripweaver_catalogue.config import Settings
from ripweaver_catalogue.family_plan_cli import main as cli_main
from ripweaver_catalogue.family_plans import (
    MAX_FAMILY_PLAN_BYTES,
    promote_quarantined_family_plan,
)
from ripweaver_catalogue.main import create_app
from ripweaver_catalogue.models import (
    Base,
    CatalogueDisc,
    ConsensusAssertion,
    CreditLedgerEntry,
    PublishedFamilyPlan,
    QuarantinedFamilyPlan,
)

ADMIN_TOKEN = "admin-token-that-is-distinct-and-at-least-32-characters"
DISC_FP = "0123456789abcdef"
CONTENT_HASH = "ABCDEF0123456789ABCDEF0123456789"


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    settings = Settings(
        database_url=SecretStr("sqlite+pysqlite://"),
        admin_token=SecretStr(ADMIN_TOKEN),
        allowed_hosts=["testserver"],
    )
    with TestClient(create_app(settings=settings, engine=engine)) as test_client:
        yield test_client


def _family_plan_payload(
    *,
    disc_fingerprint: str = DISC_FP,
    content_hash: str | None = CONTENT_HASH,
    title_index: int | None = 4,
    duration_ms: int = 8_640_000,
    include_profanity: bool = True,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "mode": "ripweaver-family-plan",
        "disc_fingerprint": disc_fingerprint,
        "content_hash": content_hash,
        "title_index": title_index,
        "source_file": "00800.mpls",
        "segment_map": ["501", "502"],
        "media_type": "bluray",
        "media_title": "Synthetic Movie",
        "media_year": 2007,
        "duration_ms": duration_ms,
        "completed_categories": ["sexual_dialogue", "sexual_scene", "profanity"],
        "include_profanity": include_profanity,
        "revision_sha256": "a" * 64,
        "decisions": [
            {
                "finding_id": "dlg-0001",
                "category": "sexual_dialogue",
                "modality": "audio",
                "tier": "mild",
                "uncertain": False,
                "original_start_ms": 120_000,
                "original_end_ms": 123_500,
                "final_decision": "restore",
                "final_start_ms": None,
                "final_end_ms": None,
                "user_modified": True,
                "source": "ai_finding",
            },
            {
                "finding_id": "vis-0001",
                "category": "sexual_scene",
                "modality": "video",
                "tier": None,
                "uncertain": True,
                "original_start_ms": 2_400_000,
                "original_end_ms": 2_445_000,
                "final_decision": "skip",
                "final_start_ms": 2_398_000,
                "final_end_ms": 2_448_000,
                "user_modified": True,
                "source": "ai_finding",
            },
        ],
        "range_restores": [],
        "effective_edits": [
            {"start_ms": 2_398_000, "end_ms": 2_448_000, "action": "skip"}
        ],
    }


def _installation_headers(client: TestClient) -> dict[str, str]:
    registered = client.post("/v1/installations/register")
    assert registered.status_code == 201
    return {"Authorization": f"Bearer {registered.json()['access_token']}"}


def _submit_headers(
    auth: dict[str, str], *, key: str = "family-plan-key-0001"
) -> dict[str, str]:
    return {
        **auth,
        "Idempotency-Key": key,
        "X-RipWeaver-Version": "0.1.0-test",
    }


def _admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def _count(session: Session, model: type[object]) -> int:
    return int(session.scalar(select(func.count()).select_from(model)) or 0)


def test_schema_advertises_family_plans_backwards_compatibly(
    client: TestClient,
) -> None:
    schema = client.get("/v1/schema").json()
    assert schema["schema_version"] == 4
    assert schema["submissions_quarantined"] is True
    assert schema["quarantine_publication_enabled"] is False
    assert schema["family_plans_supported"] is True
    assert schema["family_plan_schema_version"] == 1
    assert schema["family_plan_submissions_quarantined"] is True


def test_family_plan_auth_and_quarantine_round_trip(
    client: TestClient, engine: Engine
) -> None:
    payload = _family_plan_payload()
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    expected_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # Unauthenticated submission & lookup rejected
    assert (
        client.post(
            "/v1/family-plans/submissions",
            json=payload,
            headers={
                "Idempotency-Key": "family-plan-unauth-0001",
                "X-RipWeaver-Version": "0.1.0-test",
            },
        ).status_code
        == 401
    )
    assert client.get(f"/v1/family-plans/by-fingerprint/{DISC_FP}").status_code == 401

    auth = _installation_headers(client)
    resp = client.post(
        "/v1/family-plans/submissions",
        json=payload,
        headers=_submit_headers(auth, key=f"family-plan-{expected_sha}"),
    )
    assert resp.status_code == 202
    receipt = resp.json()
    assert receipt["disc_fingerprint"] == DISC_FP
    assert receipt["payload_sha256"] == expected_sha
    assert receipt["status"] == "pending"
    assert receipt["validation_version"] == 1
    assert receipt["publication_eligible"] is False

    # Idempotent retry returns exact same receipt
    retry = client.post(
        "/v1/family-plans/submissions",
        json=payload,
        headers=_submit_headers(auth, key=f"family-plan-{expected_sha}"),
    )
    assert retry.status_code == 202
    assert retry.json() == receipt

    # Reusing idempotency key with different payload -> 409
    different = _family_plan_payload(include_profanity=False)
    conflict = client.post(
        "/v1/family-plans/submissions",
        json=different,
        headers=_submit_headers(auth, key=f"family-plan-{expected_sha}"),
    )
    assert conflict.status_code == 409

    # Quarantined plan is NOT visible in public lookup and creates no credits/consensus
    assert (
        client.get(
            f"/v1/family-plans/by-fingerprint/{DISC_FP}", headers=auth
        ).status_code
        == 404
    )
    with Session(engine) as session:
        assert _count(session, QuarantinedFamilyPlan) == 1
        assert _count(session, PublishedFamilyPlan) == 0
        assert _count(session, ConsensusAssertion) == 0
        assert _count(session, CatalogueDisc) == 0
        assert _count(session, CreditLedgerEntry) == 0

    # Admin quarantine listing returns summary without payload_json
    listed = client.get("/v1/admin/family-plans/quarantine", headers=_admin_headers())
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["submission_id"] == receipt["submission_id"]
    assert items[0]["promoted_plan_id"] is None
    assert "payload_json" not in items[0]


def test_family_plan_validation_rejects_unsafe_inputs(client: TestClient) -> None:
    auth = _installation_headers(client)

    # Extra key / transcript forbidden
    bad_extra = _family_plan_payload()
    bad_extra["transcript"] = "never allowed"
    assert (
        client.post(
            "/v1/family-plans/submissions",
            json=bad_extra,
            headers=_submit_headers(auth, key="family-plan-bad-extra-01"),
        ).status_code
        == 422
    )

    # Path separator in media_title forbidden
    bad_path = _family_plan_payload()
    bad_path["media_title"] = r"C:\Movies\Example"
    assert (
        client.post(
            "/v1/family-plans/submissions",
            json=bad_path,
            headers=_submit_headers(auth, key="family-plan-bad-path-001"),
        ).status_code
        == 422
    )

    # Duplicate JSON keys rejected
    dup_body = '{"a":1,"a":2}'
    assert (
        client.post(
            "/v1/family-plans/submissions",
            content=dup_body,
            headers={
                **_submit_headers(auth, key="family-plan-bad-dup-0001"),
                "Content-Type": "application/json",
            },
        ).status_code
        == 422
    )

    # Wrong content type rejected
    assert (
        client.post(
            "/v1/family-plans/submissions",
            content="{}",
            headers={
                **_submit_headers(auth, key="family-plan-bad-type-001"),
                "Content-Type": "text/plain",
            },
        ).status_code
        == 415
    )

    # Compressed body rejected
    assert (
        client.post(
            "/v1/family-plans/submissions",
            content="{}",
            headers={
                **_submit_headers(auth, key="family-plan-bad-enc-0001"),
                "Content-Type": "application/json",
                "Content-Encoding": "gzip",
            },
        ).status_code
        == 415
    )

    # Oversized body rejected
    assert (
        client.post(
            "/v1/family-plans/submissions",
            content=" " * (MAX_FAMILY_PLAN_BYTES + 1),
            headers={
                **_submit_headers(auth, key="family-plan-bad-size-001"),
                "Content-Type": "application/json",
            },
        ).status_code
        == 413
    )

    # Invalid fingerprint in lookup rejected
    assert (
        client.get(
            "/v1/family-plans/by-fingerprint/not-a-hex-fp", headers=auth
        ).status_code
        == 422
    )


def test_family_plan_quarantine_db_constraint_blocks_approved(
    client: TestClient, engine: Engine
) -> None:
    auth = _installation_headers(client)
    resp = client.post(
        "/v1/family-plans/submissions",
        json=_family_plan_payload(),
        headers=_submit_headers(auth, key="family-plan-ck-test-0001"),
    )
    assert resp.status_code == 202
    sub_id = resp.json()["submission_id"]

    with Session(engine) as session:
        row = session.get(QuarantinedFamilyPlan, sub_id)
        assert row is not None
        row.status = "approved"
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()


def test_promotion_lookup_filters_and_admin_reject(
    client: TestClient, engine: Engine
) -> None:
    auth = _installation_headers(client)
    resp = client.post(
        "/v1/family-plans/submissions",
        json=_family_plan_payload(duration_ms=8_640_000),
        headers=_submit_headers(auth, key="family-plan-promote-0001"),
    )
    assert resp.status_code == 202
    sub_id = resp.json()["submission_id"]

    with Session(engine) as session:
        published = promote_quarantined_family_plan(
            session, sub_id, state="confirmed", independent_support=2
        )
        plan_id = published.plan_id

    # Lookup succeeds with matching fingerprint and compatible duration (±2000 ms)
    found = client.get(
        f"/v1/family-plans/by-fingerprint/{DISC_FP}",
        params={
            "content_hash": CONTENT_HASH,
            "title_index": 4,
            "duration_ms": 8_641_500,
        },
        headers=auth,
    )
    assert found.status_code == 200
    body = found.json()
    assert body["disc_fingerprint"] == DISC_FP
    assert len(body["plans"]) == 1
    assert body["plans"][0]["plan_id"] == plan_id
    assert body["plans"][0]["state"] == "confirmed"
    assert body["plans"][0]["independent_support"] == 2
    assert body["plans"][0]["plan"]["mode"] == "ripweaver-family-plan"

    # Duration mismatch > 2000 ms returns 404
    mismatch = client.get(
        f"/v1/family-plans/by-fingerprint/{DISC_FP}",
        params={"duration_ms": 8_645_000},
        headers=auth,
    )
    assert mismatch.status_code == 404

    # Different title_index returns 404
    wrong_title = client.get(
        f"/v1/family-plans/by-fingerprint/{DISC_FP}",
        params={"title_index": 9},
        headers=auth,
    )
    assert wrong_title.status_code == 404

    # Second submission can be rejected via admin route
    resp2 = client.post(
        "/v1/family-plans/submissions",
        json=_family_plan_payload(title_index=7),
        headers=_submit_headers(auth, key="family-plan-reject-00001"),
    )
    sub_id_2 = resp2.json()["submission_id"]
    rej = client.post(
        f"/v1/admin/family-plans/quarantine/{sub_id_2}/reject",
        json={"reason_code": "invalid_timing"},
        headers=_admin_headers(),
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "rejected"


def test_operator_cli_end_to_end(tmp_path: Path, capsys) -> None:
    db_file = tmp_path / "cli-test.sqlite3"
    db_url = f"sqlite+pysqlite:///{db_file.as_posix()}"
    engine = create_engine(db_url)
    Base.metadata.create_all(engine)

    settings = Settings(
        database_url=SecretStr(db_url),
        admin_token=SecretStr(ADMIN_TOKEN),
        allowed_hosts=["testserver"],
    )
    with TestClient(create_app(settings=settings, engine=engine)) as client:
        auth = _installation_headers(client)
        r1 = client.post(
            "/v1/family-plans/submissions",
            json=_family_plan_payload(),
            headers=_submit_headers(auth, key="family-plan-cli-00000001"),
        )
        r2 = client.post(
            "/v1/family-plans/submissions",
            json=_family_plan_payload(title_index=5),
            headers=_submit_headers(auth, key="family-plan-cli-00000002"),
        )
        sub1 = r1.json()["submission_id"]
        sub2 = r2.json()["submission_id"]
    engine.dispose()

    assert cli_main(["--database-url", db_url, "list-quarantine"]) == 0
    q_out = json.loads(capsys.readouterr().out)
    assert len(q_out["items"]) == 2

    assert cli_main(["--database-url", db_url, "inspect", sub1]) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["disc_fingerprint"] == DISC_FP
    assert inspected["decision_count"] == 2

    assert (
        cli_main(
            [
                "--database-url",
                db_url,
                "promote",
                sub1,
                "--state",
                "confirmed",
                "--support",
                "2",
            ]
        )
        == 0
    )
    promoted = json.loads(capsys.readouterr().out)
    plan_id = promoted["plan_id"]
    assert promoted["active"] is True

    assert cli_main(["--database-url", db_url, "list-published"]) == 0
    pub_out = json.loads(capsys.readouterr().out)
    assert [p["plan_id"] for p in pub_out["items"]] == [plan_id]

    assert cli_main(["--database-url", db_url, "deactivate", plan_id]) == 0
    deact_out = json.loads(capsys.readouterr().out)
    assert deact_out["active"] is False

    assert (
        cli_main(
            [
                "--database-url",
                db_url,
                "reject",
                sub2,
                "--reason",
                "duplicate_test",
            ]
        )
        == 0
    )
    rej_out = json.loads(capsys.readouterr().out)
    assert rej_out["status"] == "rejected"
