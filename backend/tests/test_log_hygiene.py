"""Log hygiene: PR-supplied build output reaching operator logs.

compose stderr is embedded in DockerServiceError messages that get
logged at ERROR level; it must be stripped of ANSI/control characters
(terminal injection via hostile builds) and truncated to a tail.
"""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from app.services.docker import (
    DockerService,
    DockerServiceError,
    _sanitize_process_output,
)


def _raise_called_process_error(stderr: bytes):
    def _run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=["docker", "compose"],
            stderr=stderr,
        )

    return _run


class TestSanitizeProcessOutput:
    def test_strips_ansi_escape_sequences(self) -> None:
        cleaned = _sanitize_process_output(b"\x1b[31mERR\x1b[0m broke")
        assert "\x1b" not in cleaned
        assert "ERR" in cleaned and "broke" in cleaned

    def test_strips_control_characters(self) -> None:
        cleaned = _sanitize_process_output(b"a\x07b\x1b]0;t\x07c\r\nd\ne")
        assert "\x07" not in cleaned
        assert "\r" not in cleaned
        assert "\n" in cleaned  # newlines stay readable

    def test_long_output_truncated_to_tail(self) -> None:
        cleaned = _sanitize_process_output(b"x" * 50_000, limit=2000)
        assert len(cleaned) <= 2100
        assert cleaned.endswith("x")

    def test_empty_stderr_is_empty_string(self) -> None:
        assert _sanitize_process_output(None) == ""
        assert _sanitize_process_output(b"") == ""


class TestComposeErrorsAreSanitized:
    @pytest.mark.asyncio
    async def test_compose_build_error_has_no_hostile_bytes(self) -> None:
        """The message stays short; raw output only feeds the sanitized
        PR log tail."""
        from app.services.docker import sanitize_log_tail

        service = DockerService()
        hostile = b"\x1b[31m" + b"MUST NOT LEAK " * 500 + b"\x1b[0m"
        with patch(
            "app.services.docker.subprocess.run",
            side_effect=_raise_called_process_error(hostile),
        ):
            with pytest.raises(DockerServiceError) as excinfo:
                service._compose_build_sync("proj", [], MagicMock(), None)
        message = str(excinfo.value)
        assert "\x1b" not in message
        assert len(message) < 3000
        tail = sanitize_log_tail(excinfo.value.output)
        assert "\x1b" not in tail and len(tail.encode()) <= 8192

    @pytest.mark.asyncio
    async def test_compose_down_error_is_sanitized(self) -> None:
        service = DockerService()
        service._client = MagicMock()  # Traefik detach (C2)
        hostile = b"\x1b]0;pwned\x07boom"
        with patch(
            "app.services.docker.subprocess.run",
            side_effect=_raise_called_process_error(hostile),
        ):
            with pytest.raises(DockerServiceError) as excinfo:
                service.compose_down("proj")
        assert "\x1b" not in str(excinfo.value)
