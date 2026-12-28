"""Integration tests for trouble-ticket attachment quarantine and ClamAV scanning."""

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ripweaver_catalogue.clamav import (
    ClamAVAdapter,
    ScannerHealth,
    ScanResult,
    ScanStatus,
)
from ripweaver_catalogue.config import Settings
from ripweaver_catalogue.main import create_app
from ripweaver_catalogue.models import Base, QuarantinedAttachment

ADMIN_TOKEN = "admin-token-that-is-distinct-and-at-least-32-characters"


class MockClamAVAdapter(ClamAVAdapter):
    """Configurable mock adapter for testing API routes without TCP sockets."""

    def __init__(
        self,
        health: ScannerHealth = ScannerHealth.HEALTHY,
        scan_status: ScanStatus = ScanStatus.CLEAN,
        virus_name: str | None = None,
        scanner_version: str = "ClamAV 1.4.2 (Mock)",
    ) -> None:
        super().__init__(host="mock-clamav", port=3310)
        self.mock_health = health
        self.mock_scan_status = scan_status
        self.mock_virus_name = virus_name
        self.mock_scanner_version = scanner_version
        self.scanned_payloads: list[bytes] = []

    def check_health(self) -> ScannerHealth:
        return self.mock_health

    def get_version(self) -> str | None:
        return self.mock_scanner_version

    def scan_stream(self, stream, *, max_bytes: int = 10 * 1024 * 1024) -> ScanResult:
        data = stream.read()
        self.scanned_payloads.append(data)
        import hashlib

        digest = hashlib.sha256(data).hexdigest()
        if len(data) > max_bytes:
            return ScanResult(
                status=ScanStatus.SIZE_LIMIT_EXCEEDED,
                sha256=digest,
                size_bytes=len(data),
            )
        return ScanResult(
            status=self.mock_scan_status,
            virus_name=self.mock_virus_name,
            sha256=digest,
            size_bytes=len(data),
            scanner_version=self.mock_scanner_version,
        )


@pytest.fixture
def temp_quarantine_dir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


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
def mock_clamav() -> MockClamAVAdapter:
    return MockClamAVAdapter()


@pytest.fixture
def client(
    engine: Engine, temp_quarantine_dir: Path, mock_clamav: MockClamAVAdapter
) -> Iterator[TestClient]:
    settings = Settings(
        admin_token=SecretStr(ADMIN_TOKEN),
        clamav_enabled=True,
        quarantine_attachment_dir=str(temp_quarantine_dir),
    )
    app = create_app(settings=settings, engine=engine, clamav_adapter=mock_clamav)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def auth_headers(client: TestClient) -> dict[str, str]:
    reg = client.post("/v1/installations/register")
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_attachment_upload_clean(
    client: TestClient,
    auth_headers: dict[str, str],
    temp_quarantine_dir: Path,
    engine: Engine,
):
    payload = b"Log file with disc identification debug output"
    headers = {
        **auth_headers,
        "Idempotency-Key": "idemp-attachment-001-unique-key",
        "X-RipWeaver-Ticket-ID": "TICKET-12345",
        "X-Attachment-Filename": "debug_log.txt",
        "Content-Type": "text/plain",
    }

    response = client.post("/v1/attachments", content=payload, headers=headers)
    assert response.status_code == 202
    data = response.json()
    assert data["status"] == "pending"
    assert data["sanitized_filename"] == "debug_log.txt"
    assert data["ticket_id"] == "TICKET-12345"
    assert data["publication_eligible"] is False

    # Check file exists on disk with opaque name
    attachment_id = data["attachment_id"]
    stored_path = temp_quarantine_dir / f"{attachment_id}.dat"
    assert stored_path.exists()
    assert stored_path.read_bytes() == payload

    # Check DB record
    with Session(engine) as session:
        row = session.scalar(
            select(QuarantinedAttachment).where(
                QuarantinedAttachment.attachment_id == attachment_id
            )
        )
        assert row is not None
        assert row.status == "pending"
        assert row.size_bytes == len(payload)


def test_attachment_upload_infected_rejected(
    engine: Engine,
    temp_quarantine_dir: Path,
    auth_headers: dict[str, str],
):
    mock_clamav = MockClamAVAdapter(
        scan_status=ScanStatus.INFECTED, virus_name="Win.Test.EICAR_HDB-1"
    )
    settings = Settings(
        admin_token=SecretStr(ADMIN_TOKEN),
        clamav_enabled=True,
        quarantine_attachment_dir=str(temp_quarantine_dir),
    )
    app = create_app(settings=settings, engine=engine, clamav_adapter=mock_clamav)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/attachments",
            content=b"malicious payload",
            headers={
                **auth_headers,
                "Idempotency-Key": "idemp-attachment-infected-001",
            },
        )
        assert response.status_code == 422
        assert "malware" in response.json()["detail"]

    # Verify no files were stored in quarantine
    assert list(temp_quarantine_dir.iterdir()) == []

    # Verify no DB records were created
    with Session(engine) as session:
        count = len(session.scalars(select(QuarantinedAttachment)).all())
        assert count == 0


def test_attachment_upload_scanner_unavailable(
    engine: Engine,
    temp_quarantine_dir: Path,
    auth_headers: dict[str, str],
):
    mock_clamav = MockClamAVAdapter(health=ScannerHealth.UNAVAILABLE)
    settings = Settings(
        admin_token=SecretStr(ADMIN_TOKEN),
        clamav_enabled=True,
        quarantine_attachment_dir=str(temp_quarantine_dir),
    )
    app = create_app(settings=settings, engine=engine, clamav_adapter=mock_clamav)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/attachments",
            content=b"clean payload",
            headers={
                **auth_headers,
                "Idempotency-Key": "idemp-scanner-unavail-001",
            },
        )
        assert response.status_code == 503
        assert "unavailable" in response.json()["detail"]


def test_attachment_upload_executable_rejected(
    client: TestClient, auth_headers: dict[str, str], temp_quarantine_dir: Path
):
    pe_payload = b"MZ\x90\x00" + b"\x00" * 100
    headers = {
        **auth_headers,
        "Idempotency-Key": "idemp-executable-pe-001",
    }
    response = client.post("/v1/attachments", content=pe_payload, headers=headers)
    assert response.status_code == 422
    assert "Executable" in response.json()["detail"]
    assert list(temp_quarantine_dir.iterdir()) == []


def test_attachment_upload_idempotency(
    client: TestClient, auth_headers: dict[str, str]
):
    payload = b"idempotent file payload"
    headers = {
        **auth_headers,
        "Idempotency-Key": "idemp-attachment-repeat-key-01",
    }

    resp1 = client.post("/v1/attachments", content=payload, headers=headers)
    assert resp1.status_code == 202
    data1 = resp1.json()

    # Replay identical upload
    resp2 = client.post("/v1/attachments", content=payload, headers=headers)
    assert resp2.status_code == 202
    data2 = resp2.json()
    assert data1["attachment_id"] == data2["attachment_id"]

    # Conflict with different payload
    resp3 = client.post(
        "/v1/attachments", content=b"different payload", headers=headers
    )
    assert resp3.status_code == 409


def test_attachment_upload_unauthenticated(client: TestClient):
    response = client.post(
        "/v1/attachments",
        content=b"unauthenticated data",
        headers={"Idempotency-Key": "idemp-unauthenticated-001"},
    )
    assert response.status_code == 401


def test_admin_list_and_reject_attachment(
    client: TestClient,
    auth_headers: dict[str, str],
    temp_quarantine_dir: Path,
    engine: Engine,
):
    # Upload clean attachment
    payload = b"Trouble ticket log to reject"
    headers = {
        **auth_headers,
        "Idempotency-Key": "idemp-attachment-to-reject-01",
        "X-Attachment-Filename": "sample.log",
    }
    upload_resp = client.post("/v1/attachments", content=payload, headers=headers)
    assert upload_resp.status_code == 202
    att_id = upload_resp.json()["attachment_id"]

    admin_headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    # Admin list
    list_resp = client.get("/v1/admin/quarantine/attachments", headers=admin_headers)
    assert list_resp.status_code == 200
    items = list_resp.json()
    assert len(items) == 1
    assert items[0]["attachment_id"] == att_id

    # Admin reject
    rej_resp = client.post(
        f"/v1/admin/quarantine/attachments/{att_id}/reject",
        json={"reason_code": "unneeded_attachment"},
        headers=admin_headers,
    )
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"] == "rejected"

    # Verify file is deleted on disk
    stored_path = temp_quarantine_dir / f"{att_id}.dat"
    assert not stored_path.exists()


def test_health_ready_with_malware_scanner(engine: Engine, temp_quarantine_dir: Path):
    # Healthy scanner
    mock_clamav = MockClamAVAdapter(health=ScannerHealth.HEALTHY)
    settings = Settings(
        clamav_enabled=True, quarantine_attachment_dir=str(temp_quarantine_dir)
    )
    app = create_app(settings=settings, engine=engine, clamav_adapter=mock_clamav)

    with TestClient(app) as test_client:
        resp = test_client.get("/health/ready")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ready"}

    # Unhealthy scanner
    mock_clamav_down = MockClamAVAdapter(health=ScannerHealth.UNAVAILABLE)
    app_down = create_app(
        settings=settings, engine=engine, clamav_adapter=mock_clamav_down
    )

    with TestClient(app_down) as test_client:
        resp_down = test_client.get("/health/ready")
        assert resp_down.status_code == 503
        assert "unavailable" in resp_down.json()["detail"]


def test_schema_advertises_both_attachments_and_family_plans(
    client: TestClient,
) -> None:
    schema = client.get("/v1/schema").json()
    assert schema["attachments_accepted"] is True
    assert schema["family_plans_supported"] is True
    assert schema["family_plan_schema_version"] == 1
    assert schema["family_plan_submissions_quarantined"] is True
    assert schema["submissions_quarantined"] is True
    assert schema["quarantine_publication_enabled"] is False


def test_alembic_migration_0006_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import IntegrityError

    from ripweaver_catalogue.config import get_settings

    repo_root = Path(__file__).resolve().parent.parent
    db_path = tmp_path / "migration_test.db"
    db_url = f"sqlite+pysqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("CATALOGUE_DATABASE_URL", db_url)
    get_settings.cache_clear()
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    # Historical migration 0002 uses PostgreSQL ALTER CONSTRAINT syntax; seed
    # the 0005 schema from ORM metadata (excluding attachment_quarantine) and
    # verify the real 0005 <-> 0006 Alembic upgrade/downgrade cycle on SQLite.
    seed_engine = create_engine(db_url)
    try:
        tables_0005 = [
            table
            for name, table in Base.metadata.tables.items()
            if name != "attachment_quarantine"
        ]
        Base.metadata.create_all(seed_engine, tables=tables_0005)
    finally:
        seed_engine.dispose()

    try:
        command.stamp(alembic_cfg, "0005")
        command.upgrade(alembic_cfg, "head")
        test_engine = create_engine(db_url)
        try:
            with test_engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
                assert rev == "0006"
                tables = set(inspect(conn).get_table_names())
                assert "family_plan_quarantine" in tables
                assert "family_plans" in tables
                assert "attachment_quarantine" in tables

                # Verify status CHECK constraint rejects 'approved'
                conn.execute(
                    text(
                        "INSERT INTO installations "
                        "(installation_id, token_sha256, created_at, last_seen_at) "
                        "VALUES ('inst-1', 'abc', '2026-12-27T00:00:00+00:00', "
                        "'2026-12-27T00:00:00+00:00')"
                    )
                )
                with pytest.raises(IntegrityError):
                    conn.execute(
                        text(
                            "INSERT INTO attachment_quarantine "
                            "(attachment_id, installation_id, stored_filename, "
                            "sanitized_filename, file_sha256, size_bytes, "
                            "detected_mime_type, scan_status, idempotency_key_sha256, "
                            "status, created_at) "
                            "VALUES ('att-1', 'inst-1', 'att-1.dat', 'a.log', "
                            "'deadbeef', 10, 'text/plain', 'clean', 'keyhash', "
                            "'approved', '2026-12-27T00:00:00+00:00')"
                        )
                    )
        finally:
            test_engine.dispose()

        command.downgrade(alembic_cfg, "0005")
        test_engine = create_engine(db_url)
        try:
            with test_engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
                assert rev == "0005"
                tables = set(inspect(conn).get_table_names())
                assert "attachment_quarantine" not in tables
                assert "family_plans" in tables
        finally:
            test_engine.dispose()

        command.upgrade(alembic_cfg, "head")
        test_engine = create_engine(db_url)
        try:
            with test_engine.connect() as conn:
                rev = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
                assert rev == "0006"
        finally:
            test_engine.dispose()
    finally:
        get_settings.cache_clear()


def test_compose_yaml_security_and_freshclam_layout() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    compose_text = (repo_root / "compose.yaml").read_text(encoding="utf-8")

    # API healthcheck keeps valid Python string quoting
    assert "urlopen('http://127.0.0.1:8080/health/ready', timeout=3)" in compose_text
    assert "urlopen(http://" not in compose_text

    # Separate updater and read-only private scanner
    assert "clamav-updater:" in compose_text
    assert 'CLAMAV_NO_CLAMD: "true"' in compose_text
    assert 'CLAMAV_NO_FRESHCLAMD: "true"' in compose_text
    assert "clamav-db:/var/lib/clamav:ro" in compose_text
    assert "clamav-egress" in compose_text

    # Scanner and database networks stay internal-only
    assert "database:\n    internal: true" in compose_text
    assert "scanner:\n    internal: true" in compose_text

    # cloudflared stays enabled by default with required token
    cloudflared_block = compose_text.split("  cloudflared:", 1)[1].split(
        "  backup:", 1
    )[0]
    assert "profiles:" not in cloudflared_block
    assert "${CLOUDFLARE_TUNNEL_TOKEN:?set CLOUDFLARE_TUNNEL_TOKEN in .env}" in (
        cloudflared_block
    )
