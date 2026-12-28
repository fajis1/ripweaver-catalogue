"""Unit tests for ClamAV INSTREAM protocol adapter and content security validator."""

import io
import socket
import struct
import threading
import zipfile

import pytest

from ripweaver_catalogue.clamav import (
    ClamAVAdapter,
    ContentSecurityError,
    ScannerHealth,
    ScanStatus,
    validate_content_stream_header,
    validate_zip_archive,
)
from ripweaver_catalogue.quarantine import sanitize_filename


class FakeClamDServer:
    """Mock in-memory TCP server implementing the clamd INSTREAM protocol."""

    def __init__(self, response: bytes = b"stream: OK\0", delay: float = 0.0) -> None:
        self.response = response
        self.delay = delay
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received_chunks: list[bytes] = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            conn, _ = self.sock.accept()
            with conn:
                cmd = b""
                while not cmd.endswith(b"\0") and len(cmd) < 32:
                    ch = conn.recv(1)
                    if not ch:
                        break
                    cmd += ch
                if b"PING" in cmd:
                    conn.sendall(b"PONG\0")
                    return
                if b"VERSION" in cmd:
                    conn.sendall(b"ClamAV 1.4.2/27380/Tue Sep  1 09:00:00 2026\0")
                    return

                # Read INSTREAM chunks
                while True:
                    len_bytes = conn.recv(4)
                    if not len_bytes or len(len_bytes) < 4:
                        break
                    (chunk_len,) = struct.unpack(">I", len_bytes)
                    if chunk_len == 0:
                        break
                    data = b""
                    while len(data) < chunk_len:
                        part = conn.recv(chunk_len - len(data))
                        if not part:
                            break
                        data += part
                    self.received_chunks.append(data)

                if self.delay > 0:
                    import time

                    time.sleep(self.delay)

                conn.sendall(self.response)
        except Exception:
            pass
        finally:
            self.sock.close()


def test_ping_healthy():
    server = FakeClamDServer(response=b"PONG\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)
    assert adapter.check_health() == ScannerHealth.HEALTHY


def test_ping_unavailable():
    # Pick a closed port (Windows may time out before returning WSAECONNREFUSED)
    adapter = ClamAVAdapter(host="127.0.0.1", port=59999, connect_timeout=0.2)
    assert adapter.check_health() in (
        ScannerHealth.UNAVAILABLE,
        ScannerHealth.STARTING,
    )


def test_get_version():
    server = FakeClamDServer(response=b"ClamAV 1.4.2\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)
    version = adapter.get_version()
    assert version is not None
    assert "ClamAV" in version


def test_scan_clean():
    payload = b"This is a clean trouble ticket log attachment."
    server = FakeClamDServer(response=b"stream: OK\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)

    result = adapter.scan_bytes(payload)
    assert result.is_clean is True
    assert result.status == ScanStatus.CLEAN
    assert result.virus_name is None
    assert result.size_bytes == len(payload)
    assert len(result.sha256) == 64


def test_scan_infected():
    payload = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    server = FakeClamDServer(response=b"stream: Win.Test.EICAR_HDB-1 FOUND\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)

    result = adapter.scan_bytes(payload)
    assert result.is_clean is False
    assert result.status == ScanStatus.INFECTED
    assert result.virus_name == "Win.Test.EICAR_HDB-1"


def test_scan_size_limit_error():
    payload = b"large payload"
    server = FakeClamDServer(response=b"INSTREAM size limit exceeded. ERROR\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)

    result = adapter.scan_bytes(payload)
    assert result.is_clean is False
    assert result.status == ScanStatus.SIZE_LIMIT_EXCEEDED


def test_scan_generic_error():
    payload = b"error payload"
    server = FakeClamDServer(response=b"stream: Scan error occurred ERROR\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)

    result = adapter.scan_bytes(payload)
    assert result.is_clean is False
    assert result.status == ScanStatus.SCAN_ERROR


def test_scan_malformed_response():
    payload = b"data"
    server = FakeClamDServer(response=b"something unexpected\0")
    adapter = ClamAVAdapter(host="127.0.0.1", port=server.port)

    result = adapter.scan_bytes(payload)
    assert result.is_clean is False
    assert result.status == ScanStatus.MALFORMED_RESPONSE


def test_scan_application_size_limit():
    payload = b"1234567890" * 10
    adapter = ClamAVAdapter(host="127.0.0.1", port=59999)

    result = adapter.scan_bytes(payload, max_bytes=50)
    assert result.is_clean is False
    assert result.status == ScanStatus.SIZE_LIMIT_EXCEEDED


def test_scan_timeout():
    payload = b"timeout payload"
    server = FakeClamDServer(response=b"stream: OK\0", delay=1.0)
    adapter = ClamAVAdapter(
        host="127.0.0.1", port=server.port, read_timeout=0.2, total_scan_timeout=0.3
    )

    result = adapter.scan_bytes(payload)
    assert result.is_clean is False
    assert result.status == ScanStatus.TIMEOUT


def test_validate_content_stream_header_executables():
    with pytest.raises(ContentSecurityError, match="Windows executable"):
        validate_content_stream_header(b"MZ\x90\x00\x03\x00\x00\x00")

    with pytest.raises(ContentSecurityError, match="Linux executable"):
        validate_content_stream_header(b"\x7fELF\x02\x01\x01\x00")

    with pytest.raises(ContentSecurityError, match="Mach-O"):
        validate_content_stream_header(b"\xfe\xed\xfa\xce\x00\x00\x00\x00")

    with pytest.raises(ContentSecurityError, match="Shell script"):
        validate_content_stream_header(b"#!/bin/bash\nrm -rf /")

    with pytest.raises(ContentSecurityError, match="Script or executable"):
        validate_content_stream_header(b"@echo off\ndir")


def test_validate_zip_archive_encrypted():
    # stdlib zipfile cannot write encrypted entries; set general-purpose bit 0
    # in both the local file header and central directory entry.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("test.txt", b"secret data")
    raw = bytearray(buf.getvalue())
    lfh = raw.index(b"PK\x03\x04")
    raw[lfh + 6] |= 0x01
    cdh = raw.index(b"PK\x01\x02")
    raw[cdh + 8] |= 0x01

    with pytest.raises(ContentSecurityError, match="encrypted"):
        validate_zip_archive(bytes(raw))


def test_validate_zip_archive_traversal():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../../etc/passwd", b"root:x:0:0")

    with pytest.raises(ContentSecurityError, match="path traversal"):
        validate_zip_archive(buf.getvalue())


def test_validate_zip_archive_clean():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("log.txt", b"sample log data")
        zf.writestr("metadata.json", b'{"key": "value"}')

    validate_zip_archive(buf.getvalue())


def test_sanitize_filename():
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename(r"C:\temp\debug log.txt") == "debug_log.txt"
    assert sanitize_filename("") == "attachment.dat"
    assert sanitize_filename("...") == "attachment.dat"
