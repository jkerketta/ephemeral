"""Tests for installation-token cache correctness.

GitHub's installation-token response carries no ``expires_in`` field, so
expiry must be derived from issuance time; and a 401 from any GitHub API
call must evict the cached token once and retry with a fresh one.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.services.github import GitHubAPIError, GitHubService


@pytest.fixture
def settings(tmp_path: MagicMock) -> Settings:
    """Create a Settings instance for testing."""
    key_path = tmp_path / "test-key.pem"
    key_path.write_text("dummy-key")
    return Settings(
        github_app_id="12345",
        github_app_client_id="Iv1.test123",
        github_app_private_key_path=str(key_path),
        github_webhook_secret="test-secret",
        github_api_base_url="https://api.github.com",
    )


@pytest.fixture
def service(
    settings: Settings,
    rsa_key_pair: tuple[str, str],
    tmp_path: MagicMock,
) -> GitHubService:
    """A GitHubService backed by a real RSA key."""
    key_path = tmp_path / "real-key.pem"
    key_path.write_text(rsa_key_pair[0])
    settings.github_app_private_key_path = str(key_path)
    return GitHubService(settings)


def _mock_client_cls() -> MagicMock:
    mock_client = AsyncMock()
    client_cls = MagicMock(return_value=MagicMock())
    client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
    client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    return client_cls, mock_client


class TestTokenExpiryFromIssuance:
    """Expiry is computed as now + 55 minutes at issuance."""

    @pytest.mark.asyncio
    async def test_expiry_is_55_minutes_from_issuance(
        self, service: GitHubService
    ) -> None:
        """The response has no usable expires_in/expires_at: derive expiry
        from issuance (55 min) instead of trusting a response field."""
        client_cls, client = _mock_client_cls()
        response = MagicMock()
        response.status_code = 201
        # Deliberately no expires_in / expires_at fields at all.
        response.json.return_value = {"token": "ghs_tok"}
        client.post = AsyncMock(return_value=response)

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            await service.get_installation_token(42)

        cached = service._installation_tokens[42]
        # Direct check: within a small window of issuance+55min.
        assert abs(cached.expires_at - (time.time() + 55 * 60)) < 5

    @pytest.mark.asyncio
    async def test_cached_token_reused_until_expiry(
        self, service: GitHubService
    ) -> None:
        client_cls, client = _mock_client_cls()
        response = MagicMock()
        response.status_code = 201
        response.json.return_value = {"token": "ghs_tok"}
        client.post = AsyncMock(return_value=response)

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            first = await service.get_installation_token(42)
            second = await service.get_installation_token(42)

        assert first == second == "ghs_tok"
        assert client.post.call_count == 1

    @pytest.mark.asyncio
    async def test_expired_cache_entry_is_refreshed(
        self, service: GitHubService
    ) -> None:
        client_cls, client = _mock_client_cls()
        response = MagicMock()
        response.status_code = 201
        response.json.return_value = {"token": "ghs_fresh"}
        client.post = AsyncMock(return_value=response)

        from types import SimpleNamespace

        service._installation_tokens[42] = SimpleNamespace(
            token="ghs_stale", expires_at=time.time() - 1
        )

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            token = await service.get_installation_token(42)

        assert token == "ghs_fresh"


class TestEvictOn401:
    """A 401 during an API call drops the cache entry once and retries."""

    @pytest.mark.asyncio
    async def test_post_pr_comment_retries_with_fresh_token_after_401(
        self, service: GitHubService
    ) -> None:
        comment_data = {"id": 1, "body": "ok"}
        client_cls, client = _mock_client_cls()

        install_response = MagicMock()
        install_response.status_code = 200
        install_response.json.return_value = {"id": 77}

        stale_401 = MagicMock()
        stale_401.status_code = 401
        stale_401.text = "Bad credentials"

        success = MagicMock()
        success.status_code = 201
        success.json.return_value = comment_data

        token_response = MagicMock()
        token_response.status_code = 201
        token_response.json.return_value = {"token": "ghs_v2"}

        client.get = AsyncMock(return_value=install_response)
        # Call order: token mint (v1), comment POST -> 401, re-mint (v2),
        # retried comment POST -> success.
        client.post = AsyncMock(
            side_effect=[token_response, stale_401, token_response, success]
        )

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            result = await service.post_pr_comment("o", "r", 1, "hello")

        assert result == comment_data
        assert client.post.call_count == 4

    @pytest.mark.asyncio
    async def test_401_evicts_cached_entry_before_retry(
        self, service: GitHubService
    ) -> None:
        client_cls, client = _mock_client_cls()

        install_response = MagicMock()
        install_response.status_code = 200
        install_response.json.return_value = {"id": 77}

        stale_401 = MagicMock()
        stale_401.status_code = 401
        stale_401.text = "Bad credentials"

        token_response = MagicMock()
        token_response.status_code = 201
        token_response.json.return_value = {"token": "ghs_v2"}

        status_ok = MagicMock()
        status_ok.status_code = 201

        client.get = AsyncMock(return_value=install_response)
        client.post = AsyncMock(
            side_effect=[token_response, stale_401, token_response, status_ok]
        )

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            await service.create_commit_status("o", "r", "abc", "success", "d")
            # Cache must hold the refreshed entry afterwards.
            assert service._installation_tokens[77].token == "ghs_v2"

    @pytest.mark.asyncio
    async def test_second_consecutive_401_is_not_retried_again(
        self, service: GitHubService
    ) -> None:
        client_cls, client = _mock_client_cls()

        install_response = MagicMock()
        install_response.status_code = 200
        install_response.json.return_value = {"id": 77}

        unauthorized = MagicMock()
        unauthorized.status_code = 401
        unauthorized.text = "Bad credentials"

        token_response = MagicMock()
        token_response.status_code = 201
        token_response.json.return_value = {"token": "ghs_any"}

        client.get = AsyncMock(return_value=install_response)
        # token mint v1, comment POST 401, re-mint v2, retry still 401.
        client.post = AsyncMock(
            side_effect=[
                token_response,
                unauthorized,
                token_response,
                unauthorized,
            ]
        )

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            with pytest.raises(GitHubAPIError):
                await service.post_pr_comment("o", "r", 1, "hello")

        # Exactly one eviction+retry: four POSTs total, no loop.
        assert client.post.call_count == 4

    @pytest.mark.asyncio
    async def test_non_401_errors_do_not_trigger_retry(
        self, service: GitHubService
    ) -> None:
        client_cls, client = _mock_client_cls()

        install_response = MagicMock()
        install_response.status_code = 200
        install_response.json.return_value = {"id": 77}

        forbidden = MagicMock()
        forbidden.status_code = 403
        forbidden.text = "Forbidden"

        token_response = MagicMock()
        token_response.status_code = 201
        token_response.json.return_value = {"token": "ghs_any"}

        client.get = AsyncMock(return_value=install_response)
        client.post = AsyncMock(side_effect=[token_response, forbidden])

        with patch("app.services.github.httpx.AsyncClient", client_cls):
            with pytest.raises(GitHubAPIError, match="403"):
                await service.post_pr_comment("o", "r", 1, "hello")

        assert client.post.call_count == 2
