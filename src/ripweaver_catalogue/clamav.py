"""ClamAV clamd INSTREAM protocol adapter and content security validator."""

from __future__ import annotations

import enum
import hashlib
import io
import re
import socket
import struct
import time
import zipfile
from dataclasses import dataclass
from typing import BinaryIO


class ScanStatus(enum.StrEnum):
    CLEAN = "clean"
    INFECTED = "infected"
    SCAN_ERROR = "scan_error"
    SIZE_LIMIT_EXCEEDED = "size_limit_exceeded"
    MALFORMED_RESPONSE = "malformed_response"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    CONTENT_REJECTED = "content_rejected"


class ScannerHealth(enum.StrEnum):
    HEALTHY = "healthy"
    STARTING = "starting"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


class ContentSecurityError(ValueError):
    """Raised when uploaded content violates security policies."""


@dataclass(frozen=True)
class ScanResult:
    status: ScanStatus
    virus_name: str | None = None
    sha256: str | None = None
    size_bytes: int = 0
    scanner_version: str | None = None
    raw_response: str | None = None
    error_message: str | None = None

    @property
    def is_clean(self) -> bool:
        return self.status == ScanStatus.CLEAN


# Signatures for executable binaries and scripts that must be rejected
_EXECUTABLE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"MZ", "Windows executable (PE/DOS)"),
    (b"\x7fELF", "Linux executable (ELF)"),
    (b"\xfe\xed\xfa\xce", "Mach-O binary (32-bit)"),
    (b"\xfe\xed\xfa\xcf", "Mach-O binary (64-bit)"),
    (b"\xce\xfa\xed\xfe", "Mach-O binary (reverse byte order)"),
    (b"\xcf\xfa\xed\xfe", "Mach-O binary (reverse byte order)"),
    (b"\xca\xfe\xba\xbe", "Mach-O universal binary or Java class"),
    (b"#!", "Shell script (shebang)"),
)

_MAX_ARCHIVE_ENTRIES = 100
_MAX_ARCHIVE_NESTING = 2
_MAX_UNCOMPRESSED_RATIO = 100  # Zip bomb expansion limit


def validate_content_stream_header(header: bytes) -> None:
    """Inspect initial bytes for executable headers and unsupported formats."""
    if not header:
        return

    # Check executable headers
    for prefix, desc in _EXECUTABLE_SIGNATURES:
        if header.startswith(prefix):
            raise ContentSecurityError(f"Executable content ({desc}) is forbidden")

    # Check script / batch keywords
    stripped = header.lstrip()
    lower_preview = stripped[:64].lower()
    if lower_preview.startswith((b"@echo off", b"rem ", b"<script", b"<?php")):
        raise ContentSecurityError("Script or executable content is forbidden")


def validate_zip_archive(data: bytes, depth: int = 0) -> None:
    """Recursively validate zip archive for encryption, nesting, and bomb limits."""
    if depth > _MAX_ARCHIVE_NESTING:
        raise ContentSecurityError("Archive exceeds maximum allowed nesting depth")

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infolist = zf.infolist()
            if len(infolist) > _MAX_ARCHIVE_ENTRIES:
                raise ContentSecurityError(
                    f"Archive contains too many entries (max {_MAX_ARCHIVE_ENTRIES})"
                )

            total_uncompressed = 0
            for info in infolist:
                # Flag bit 0: encrypted; flag bit 6: strong encryption
                if info.flag_bits & 0x1 or info.flag_bits & 0x40:
                    raise ContentSecurityError(
                        "Password-protected/encrypted archives are forbidden"
                    )

                # Sanitize entry filename (reject traversal)
                if ".." in info.filename or info.filename.startswith(("/", "\\")):
                    raise ContentSecurityError("Archive entry contains path traversal")

                total_uncompressed += info.file_size
                if (
                    info.compress_size > 0
                    and (info.file_size / info.compress_size) > _MAX_UNCOMPRESSED_RATIO
                ):
                    raise ContentSecurityError(
                        "Archive compression ratio exceeds safe limit (zip bomb)"
                    )

                # Check nested archives if present
                if info.filename.lower().endswith(".zip") and info.file_size > 0:
                    nested_data = zf.read(info.filename)
                    validate_zip_archive(nested_data, depth=depth + 1)

    except zipfile.BadZipFile:
        # Not a valid zip, or truncated; let clamd scan it
        pass


class ClamAVAdapter:
    """TCP INSTREAM client for the clamd malware scanner."""

    def __init__(
        self,
        host: str = "clamav",
        port: int = 3310,
        *,
        connect_timeout: float = 3.0,
        read_timeout: float = 10.0,
        total_scan_timeout: float = 30.0,
        chunk_size: int = 64 * 1024,
    ) -> None:
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.total_scan_timeout = total_scan_timeout
        self.chunk_size = chunk_size

    def check_health(self) -> ScannerHealth:
        """Probe scanner availability via PING command."""
        try:
            sock = socket.create_connection(
                (self.host, self.port), timeout=self.connect_timeout
            )
            with sock:
                sock.settimeout(self.read_timeout)
                sock.sendall(b"zPING\0")
                response = b""
                while True:
                    chunk = sock.recv(128)
                    if not chunk:
                        break
                    response += chunk
                    if b"PONG" in response or b"\0" in response or b"\n" in response:
                        break

                cleaned = response.strip(b"\0\r\n").decode("ascii", errors="replace")
                if "PONG" in cleaned:
                    return ScannerHealth.HEALTHY
                return ScannerHealth.FAILED
        except (ConnectionRefusedError, socket.gaierror):
            return ScannerHealth.UNAVAILABLE
        except TimeoutError:
            return ScannerHealth.STARTING
        except Exception:
            return ScannerHealth.UNAVAILABLE

    def get_version(self) -> str | None:
        """Retrieve scanner version string without leaking sensitive details."""
        try:
            sock = socket.create_connection(
                (self.host, self.port), timeout=self.connect_timeout
            )
            with sock:
                sock.settimeout(self.read_timeout)
                sock.sendall(b"zVERSION\0")
                response = b""
                while True:
                    chunk = sock.recv(256)
                    if not chunk:
                        break
                    response += chunk
                    if b"\0" in response or b"\n" in response:
                        break
                decoded = response.strip(b"\0\r\n").decode("ascii", errors="replace")
                return decoded if decoded else None
        except Exception:
            return None

    def scan_bytes(
        self, data: bytes, *, max_bytes: int = 10 * 1024 * 1024
    ) -> ScanResult:
        """Scan a byte payload using the clamd INSTREAM protocol."""
        if len(data) > max_bytes:
            return ScanResult(
                status=ScanStatus.SIZE_LIMIT_EXCEEDED,
                size_bytes=len(data),
                error_message=f"Payload size exceeded limit of {max_bytes} bytes",
            )
        return self.scan_stream(io.BytesIO(data), max_bytes=max_bytes)

    def scan_stream(
        self, stream: BinaryIO, *, max_bytes: int = 10 * 1024 * 1024
    ) -> ScanResult:
        """Stream bytes to clamd via INSTREAM with timeouts and size bounds."""
        start_time = time.monotonic()
        hasher = hashlib.sha256()
        total_bytes = 0
        header_validated = False

        # Open TCP connection to clamd
        try:
            sock = socket.create_connection(
                (self.host, self.port), timeout=self.connect_timeout
            )
        except (ConnectionRefusedError, socket.gaierror):
            return ScanResult(
                status=ScanStatus.UNAVAILABLE,
                error_message="Malware scanner connection refused or unreachable",
            )
        except TimeoutError:
            return ScanResult(
                status=ScanStatus.TIMEOUT,
                error_message="Malware scanner connection timed out",
            )
        except Exception:
            return ScanResult(
                status=ScanStatus.UNAVAILABLE,
                error_message="Failed to connect to malware scanner",
            )

        with sock:
            sock.settimeout(self.read_timeout)
            try:
                # Initiate INSTREAM session
                sock.sendall(b"zINSTREAM\0")

                # Stream chunks
                while True:
                    if (time.monotonic() - start_time) > self.total_scan_timeout:
                        return ScanResult(
                            status=ScanStatus.TIMEOUT,
                            error_message="Scan exceeded maximum allowed scan timeout",
                        )

                    chunk = stream.read(self.chunk_size)
                    if not chunk:
                        break

                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        return ScanResult(
                            status=ScanStatus.SIZE_LIMIT_EXCEEDED,
                            size_bytes=total_bytes,
                            error_message=(
                                f"Payload size exceeded limit of {max_bytes} bytes"
                            ),
                        )

                    if not header_validated:
                        validate_content_stream_header(chunk)
                        header_validated = True

                    hasher.update(chunk)

                    # Send chunk: 4-byte big-endian length + chunk bytes
                    length_header = struct.pack(">I", len(chunk))
                    sock.sendall(length_header + chunk)

                # End of stream marker: 4 zero bytes
                sock.sendall(struct.pack(">I", 0))

                # Read response from clamd
                response_buf = b""
                while True:
                    if (time.monotonic() - start_time) > self.total_scan_timeout:
                        return ScanResult(
                            status=ScanStatus.TIMEOUT,
                            error_message=(
                                "Scan read timed out while waiting for clamd response"
                            ),
                        )
                    recv_chunk = sock.recv(512)
                    if not recv_chunk:
                        break
                    response_buf += recv_chunk
                    if b"\0" in response_buf or b"\n" in response_buf:
                        break

            except ContentSecurityError as exc:
                return ScanResult(
                    status=ScanStatus.CONTENT_REJECTED,
                    error_message=str(exc),
                )
            except TimeoutError:
                return ScanResult(
                    status=ScanStatus.TIMEOUT,
                    error_message="Socket timeout during clamd communication",
                )
            except Exception:
                return ScanResult(
                    status=ScanStatus.SCAN_ERROR,
                    error_message="Socket error during clamd communication",
                )

        sha256_digest = hasher.hexdigest()
        raw_text = response_buf.strip(b"\0\r\n").decode("ascii", errors="replace")

        # Parse ClamAV responses strictly
        if raw_text == "stream: OK":
            return ScanResult(
                status=ScanStatus.CLEAN,
                sha256=sha256_digest,
                size_bytes=total_bytes,
                raw_response=raw_text,
            )

        if raw_text.endswith("FOUND"):
            # Format: stream: <virusname> FOUND
            match = re.match(r"^stream:\s*(.+)\s+FOUND$", raw_text)
            virus_name = match.group(1).strip() if match else "Unknown"
            return ScanResult(
                status=ScanStatus.INFECTED,
                virus_name=virus_name,
                sha256=sha256_digest,
                size_bytes=total_bytes,
                raw_response=raw_text,
            )

        if "size limit exceeded" in raw_text.lower() or "sizelimit" in raw_text.lower():
            return ScanResult(
                status=ScanStatus.SIZE_LIMIT_EXCEEDED,
                sha256=sha256_digest,
                size_bytes=total_bytes,
                raw_response=raw_text,
                error_message="ClamAV stream size limit exceeded",
            )

        if raw_text.endswith("ERROR"):
            return ScanResult(
                status=ScanStatus.SCAN_ERROR,
                sha256=sha256_digest,
                size_bytes=total_bytes,
                raw_response=raw_text,
                error_message="ClamAV reported a scan error",
            )

        return ScanResult(
            status=ScanStatus.MALFORMED_RESPONSE,
            sha256=sha256_digest,
            size_bytes=total_bytes,
            raw_response=raw_text,
            error_message="Unrecognized clamd response format",
        )
