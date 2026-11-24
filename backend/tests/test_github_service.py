"""Unit tests for GitHub service."""

from __future__ import annotations

import hashlib
import hmac
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.services.github import (
    GitHubAPIError,
    GitHubService,
    GitHubServiceError,
    WebhookVerificationError,
    _get_preview_lock,
)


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


class TestJWTGeneration:
    """Tests for JWT generation."""

    def test_generate_jwt_returns_token(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """JWT generation should return a valid encoded token."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)
        token = service.generate_jwt()

        assert token
        assert isinstance(token, str)
        assert len(token.split(".")) == 3  # JWT has 3 parts

    def test_generate_jwt_caches_token(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Subsequent calls should return cached token until near expiry."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)
        token1 = service.generate_jwt()
        token2 = service.generate_jwt()

        assert token1 == token2

    def test_generate_jwt_refreshes_after_expiry(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """JWT should be refreshed after it expires."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        # Generate first token at time T
        with patch("app.services.github.time") as mock_time:
            mock_time.time.return_value = 1000000.0
            token1 = service.generate_jwt()

        # Force expiry and generate second token at time T+1
        service._jwt_expires_at = 0.0
        service._jwt_token = None
        with patch("app.services.github.time") as mock_time:
            mock_time.time.return_value = 1000001.0
            token2 = service.generate_jwt()

        assert token1 != token2

    def test_generate_jwt_missing_key_raises(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """Should raise error when private key file doesn't exist."""
        settings.github_app_private_key_path = str(tmp_path / "nonexistent.pem")
        service = GitHubService(settings)

        with pytest.raises(GitHubServiceError, match="Private key not found"):
            service.generate_jwt()

    def test_jwt_iat_has_clock_skew_allowance(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """GitHub recommends iat 60s in the past to absorb clock drift."""
        import jwt as pyjwt

        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        before = int(time.time())
        service = GitHubService(settings)
        token = service.generate_jwt()
        after = int(time.time())

        claims = pyjwt.decode(
            token, options={"verify_signature": False}
        )

        # iat is 60 seconds behind the wall clock...
        assert before - 60 <= claims["iat"] <= after - 60
        # ...and exp stays exactly 10 minutes after iat (GitHub's max).
        assert claims["exp"] - claims["iat"] == 600


class TestWebhookVerification:
    """Tests for webhook signature verification."""

    def test_valid_signature_passes(self, settings: Settings) -> None:
        """A valid HMAC-SHA256 signature should pass verification."""
        service = GitHubService(settings)
        payload = b'{"action": "opened"}'
        expected = hmac.new(
            b"test-secret", payload, hashlib.sha256
        ).hexdigest()

        result = service.validate_webhook_signature(
            payload, f"sha256={expected}"
        )
        assert result is True

    def test_invalid_signature_raises(self, settings: Settings) -> None:
        """An invalid signature should raise WebhookVerificationError."""
        service = GitHubService(settings)
        payload = b'{"action": "opened"}'

        with pytest.raises(WebhookVerificationError, match="Invalid signature"):
            service.validate_webhook_signature(payload, "sha256=invalid123")

    def test_missing_signature_header_raises(self, settings: Settings) -> None:
        """An empty signature header should raise WebhookVerificationError."""
        service = GitHubService(settings)

        with pytest.raises(WebhookVerificationError, match="Missing signature"):
            service.validate_webhook_signature(b"payload", "")

    def test_invalid_format_raises(self, settings: Settings) -> None:
        """A signature without sha256= prefix should raise error."""
        service = GitHubService(settings)

        with pytest.raises(WebhookVerificationError, match="Invalid signature format"):
            service.validate_webhook_signature(b"payload", "not-a-signature")

    def test_non_ascii_signature_raises_verification_error(
        self, settings: Settings
    ) -> None:
        """A latin-1 decoded non-ASCII header must 401 cleanly, never
        raise TypeError from hmac.compare_digest (which became a 500)."""
        service = GitHubService(settings)
        payload = b'{"action": "opened"}'
        bad_sig = "sha256=" + "\xe9\xab" * 32

        with pytest.raises(WebhookVerificationError, match="Invalid signature"):
            service.validate_webhook_signature(payload, bad_sig)

    def test_uppercase_hex_signature_rejected(
        self, settings: Settings
    ) -> None:
        """Uppercase hex is well-formed but can never match our lowercase
        digest; reject it without hitting compare_digest."""
        service = GitHubService(settings)
        payload = b'{"action": "opened"}'

        with pytest.raises(WebhookVerificationError, match="Invalid signature"):
            service.validate_webhook_signature(
                payload, "sha256=" + ("A" * 64)
            )

    def test_wrong_length_hex_rejected(self, settings: Settings) -> None:
        service = GitHubService(settings)

        with pytest.raises(WebhookVerificationError, match="Invalid signature"):
            service.validate_webhook_signature(b"payload", "sha256=" + "0" * 63)

    def _blank_secret_service(
        self,
        secret: str,
        rsa_key_pair: tuple[str, str],
        tmp_path: MagicMock,
    ) -> GitHubService:
        key_path = tmp_path / "blank-key.pem"
        key_path.write_text(rsa_key_pair[0])
        return GitHubService(
            Settings(
                github_app_id="12345",
                github_app_private_key_path=str(key_path),
                github_webhook_secret=secret,
            )
        )

    def test_blank_configured_secret_always_rejects(
        self, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """CRITICAL-1 fail-closed: with no secret configured the HMAC key
        would be public knowledge (empty string), so even a correctly
        computed empty-key signature must be rejected."""
        service = self._blank_secret_service("", rsa_key_pair, tmp_path)
        payload = b'{"action": "opened"}'
        forged = hmac.new(b"", payload, hashlib.sha256).hexdigest()

        with pytest.raises(WebhookVerificationError) as excinfo:
            service.validate_webhook_signature(payload, f"sha256={forged}")
        assert "not configured" in str(excinfo.value)

    def test_whitespace_only_configured_secret_rejects(
        self, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """A whitespace-only configured secret is unconfigured."""
        service = self._blank_secret_service("   ", rsa_key_pair, tmp_path)
        payload = b'{"action": "opened"}'
        forged = hmac.new(b"   ", payload, hashlib.sha256).hexdigest()

        with pytest.raises(WebhookVerificationError, match="not configured"):
            service.validate_webhook_signature(payload, f"sha256={forged}")

    def test_blank_secret_rejects_before_signature_checks(
        self, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Even a well-formed signature cannot pass without a secret —
        rejection is unconditional, not comparison-based."""
        service = self._blank_secret_service("", rsa_key_pair, tmp_path)

        with pytest.raises(WebhookVerificationError, match="not configured"):
            service.validate_webhook_signature(b"payload", "")


class TestInstallationToken:
    """Tests for installation token exchange."""

    @pytest.mark.asyncio
    async def test_get_installation_token_success(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should exchange JWT for an installation token."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {
            "token": "ghs_test_token_123",
            "expires_in": 3600,
        }

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(return_value=mock_response)

            token = await service.get_installation_token(42)

            assert token == "ghs_test_token_123"

    @pytest.mark.asyncio
    async def test_get_installation_token_caches(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Token should be cached and reused until near expiry."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {
            "token": "ghs_cached_token",
            "expires_in": 3600,
        }

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(return_value=mock_response)

            token1 = await service.get_installation_token(42)
            token2 = await service.get_installation_token(42)

            assert token1 == token2
            # Only one POST call should have been made (cached)
            assert mock_client.post.call_count == 1

    @pytest.mark.asyncio
    async def test_get_installation_token_api_error(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should raise GitHubAPIError on non-201 response."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.text = "Forbidden"

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(return_value=mock_response)

            with pytest.raises(GitHubAPIError, match="Failed to get installation token"):
                await service.get_installation_token(42)


class TestPRComments:
    """Tests for PR comment operations."""

    @pytest.mark.asyncio
    async def test_post_pr_comment_success(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should post a comment on a PR."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        comment_data = {"id": 1, "body": "Preview ready", "html_url": "https://example.com"}
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = comment_data

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            # Mock the installation lookup
            install_response = MagicMock()
            install_response.status_code = 200
            install_response.json.return_value = {"id": 42}

            # Mock the token exchange
            token_response = MagicMock()
            token_response.status_code = 201
            token_response.json.return_value = {
                "token": "ghs_comment_token",
                "expires_in": 3600,
            }

            # First GET is /repos/.../installation, second POST is token, third POST is comment
            mock_client.get = AsyncMock(return_value=install_response)
            mock_client.post = AsyncMock(side_effect=[token_response, mock_response])

            result = await service.post_pr_comment(
                "owner", "repo", 1, "Preview ready at https://preview.example.com"
            )

            assert result == comment_data

    @pytest.mark.asyncio
    async def test_post_pr_comment_api_error(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should raise GitHubAPIError on comment post failure."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        mock_response = MagicMock()
        mock_response.status_code = 403
        mock_response.text = "Forbidden"

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            install_response = MagicMock()
            install_response.status_code = 200
            install_response.json.return_value = {"id": 42}

            token_response = MagicMock()
            token_response.status_code = 201
            token_response.json.return_value = {"token": "ghs_tok", "expires_in": 3600}

            mock_client.get = AsyncMock(return_value=install_response)
            mock_client.post = AsyncMock(side_effect=[token_response, mock_response])

            with pytest.raises(GitHubAPIError, match="Failed to post comment"):
                await service.post_pr_comment("owner", "repo", 1, "test")

    @pytest.mark.asyncio
    async def test_update_pr_comment_success(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should update an existing PR comment."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        comment_data = {"id": 123, "body": "Updated"}
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = comment_data

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            install_response = MagicMock()
            install_response.status_code = 200
            install_response.json.return_value = {"id": 42}

            token_response = MagicMock()
            token_response.status_code = 201
            token_response.json.return_value = {"token": "ghs_tok", "expires_in": 3600}

            mock_client.get = AsyncMock(return_value=install_response)
            mock_client.post = AsyncMock(return_value=token_response)
            mock_client.patch = AsyncMock(return_value=mock_response)

            result = await service.update_pr_comment("owner", "repo", 123, "Updated body")

            assert result == comment_data


class TestPreviewLifecycleStubs:
    """Tests for Phase 3 preview lifecycle methods."""

    @pytest.mark.asyncio
    async def test_create_preview_builds_and_starts_container(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """create_preview should build image, start container, and post comment."""
        service = GitHubService(settings)

        mock_docker = MagicMock()
        mock_docker._db = None
        mock_docker.clone_repo = AsyncMock(return_value=tmp_path / "repo")
        mock_docker.has_compose = MagicMock(return_value=False)
        mock_docker.get_compose_file = MagicMock(return_value=None)
        mock_docker.get_compose_file.__name__ = "get_compose_file"
        mock_docker.build_image = AsyncMock(return_value="ephemeral-preview:abc123")
        mock_docker._ensure_network = AsyncMock()
        mock_docker.start_container = AsyncMock(return_value="container-abc-123")

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            result = await service.create_preview(
                "owner",
                "repo",
                42,
                "feature/test",
                "abc123",
                docker_service=mock_docker,
            )

            assert result["status"] == "created"
            assert "preview_url" in result
            assert result["container_id"] == "container-abc-123"
            mock_docker.build_image.assert_called_once()
            mock_docker.start_container.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_preview_handles_build_failure(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """create_preview should handle Docker build errors gracefully."""
        from app.services.docker import DockerServiceError

        service = GitHubService(settings)

        mock_docker = MagicMock()
        mock_docker._db = None
        mock_docker.clone_repo = AsyncMock(return_value=tmp_path / "repo")
        mock_docker.has_compose = MagicMock(return_value=False)
        mock_docker.get_compose_file = MagicMock(return_value=None)
        mock_docker.get_compose_file.__name__ = "get_compose_file"
        mock_docker.build_image = AsyncMock(
            side_effect=DockerServiceError("Build failed")
        )

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            result = await service.create_preview(
                "owner", "repo", 42, "main", "abc123", docker_service=mock_docker
            )

            assert result["status"] == "failed"

    @pytest.mark.asyncio
    async def test_teardown_preview_stops_container(
        self, settings: Settings
    ) -> None:
        """teardown_preview should stop container and delete DB record."""
        service = GitHubService(settings)

        mock_record = MagicMock()
        mock_record.container_id = "container-abc-123"
        mock_record.stack = False

        mock_docker = MagicMock()
        mock_docker._db = MagicMock()
        mock_docker.get_preview_by_pr = AsyncMock(return_value=mock_record)
        mock_docker.stop_container = AsyncMock()
        mock_docker.delete_preview_record = AsyncMock()

        result = await service.teardown_preview(
            "owner", "repo", 42, docker_service=mock_docker
        )

        assert result["status"] == "torn_down"
        mock_docker.stop_container.assert_called_once_with("container-abc-123")
        mock_docker.delete_preview_record.assert_called_once_with(42, "owner/repo")

    @pytest.mark.asyncio
    async def test_teardown_preview_no_record(self, settings: Settings) -> None:
        """teardown_preview should handle missing record gracefully."""
        service = GitHubService(settings)

        mock_docker = MagicMock()
        mock_docker._db = MagicMock()
        mock_docker.get_preview_by_pr = AsyncMock(return_value=None)
        mock_docker.delete_preview_record = AsyncMock()

        result = await service.teardown_preview(
            "owner", "repo", 99, docker_service=mock_docker
        )

        assert result["status"] == "torn_down"
        mock_docker.stop_container.assert_not_called()

    @pytest.mark.asyncio
    async def test_traefik_labels_are_per_pr(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """Traefik labels must be namespaced per PR to allow concurrent previews."""
        service = GitHubService(settings)

        mock_docker = MagicMock()
        mock_docker._db = None
        mock_docker.clone_repo = AsyncMock(return_value=tmp_path / "repo")
        mock_docker.has_compose = MagicMock(return_value=False)
        mock_docker.get_compose_file = MagicMock(return_value=None)
        mock_docker.get_compose_file.__name__ = "get_compose_file"
        mock_docker.build_image = AsyncMock(return_value="ephemeral-preview:abc123")
        mock_docker._ensure_network = AsyncMock()
        mock_docker.start_container = AsyncMock(return_value="container-abc-123")

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            await service.create_preview(
                "owner", "repo", 10, "feature/a", "sha10",
                docker_service=mock_docker,
            )
            labels_pr10 = mock_docker.start_container.call_args[0][2]

            mock_docker.start_container.reset_mock()

            await service.create_preview(
                "owner", "repo", 20, "feature/b", "sha20",
                docker_service=mock_docker,
            )
            labels_pr20 = mock_docker.start_container.call_args[0][2]

        assert "traefik.http.routers.preview-owner-repo-b0a937-10.rule" in labels_pr10
        assert (
            "traefik.http.services.preview-owner-repo-b0a937-10.loadbalancer.server.port"
            in labels_pr10
        )
        assert "traefik.http.routers.preview-owner-repo-b0a937-20.rule" in labels_pr20
        assert (
            "traefik.http.services.preview-owner-repo-b0a937-20.loadbalancer.server.port"
            in labels_pr20
        )
        assert "traefik.http.routers.preview.rule" not in labels_pr10
        assert "traefik.http.routers.preview.rule" not in labels_pr20

    @pytest.mark.asyncio
    async def test_same_pr_number_across_repos_gets_unique_routers(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """PR numbers are per-repo: two repos' PR #7 must not share Traefik
        routers/Host rules (they would otherwise overwrite each other)."""
        service = GitHubService(settings)

        seen_labels: list[dict] = []

        async def fake_start(image, name, labels, pr_number=0):
            seen_labels.append(labels)
            return f"container-{len(seen_labels)}"

        def make_mock():
            mock_docker = MagicMock()
            mock_docker._db = None
            mock_docker.clone_repo = AsyncMock(return_value=tmp_path / "repo")
            mock_docker.has_compose = MagicMock(return_value=False)
            mock_docker.get_compose_file = MagicMock(return_value=None)
            mock_docker.get_compose_file.__name__ = "get_compose_file"
            mock_docker.build_image = AsyncMock(
                return_value="ephemeral-preview:abc123"
            )
            mock_docker._ensure_network = AsyncMock()
            mock_docker.start_container = AsyncMock(side_effect=fake_start)
            return mock_docker

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            await service.create_preview(
                "owner", "repo-a", 7, "main", "sha1",
                docker_service=make_mock(),
            )
            await service.create_preview(
                "owner", "repo-b", 7, "main", "sha2",
                docker_service=make_mock(),
            )

        rules = {
            key.removeprefix("traefik.http.routers.").removesuffix(".rule")
            for labels in seen_labels
            for key in labels
            if key.endswith(".rule")
        }
        hosts = {
            value
            for labels in seen_labels
            for key, value in labels.items()
            if key.endswith(".rule")
        }

        assert rules == {"preview-owner-repo-a-412897-7", "preview-owner-repo-b-eb530a-7"}
        assert hosts == {
            "Host(`pr-7-owner-repo-a-412897.ephemeral.local`)",
            "Host(`pr-7-owner-repo-b-eb530a.ephemeral.local`)",
        }


class TestConcurrencyGuard:
    """Tests for the per-PR asyncio lock idempotency guard."""

    @pytest.mark.asyncio
    async def test_concurrent_create_preview_serialized(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """Two concurrent create_preview calls for the same PR with a DB should
        produce exactly one container and one DB record."""
        import asyncio

        service = GitHubService(settings)

        state = {"record_exists": False}

        # Every mocked I/O boundary yields to the event loop (simulating real
        # DB/Docker round-trips) so the second coroutine actually runs its
        # pre-check while the first is mid-create. Without these yields, each
        # coroutine runs start-to-finish before the other starts, and the test
        # passes even when the per-PR lock is broken.
        async def fake_get_preview_by_pr(pr_number, repo):
            await asyncio.sleep(0)
            if state["record_exists"]:
                mock = MagicMock()
                mock.status = "running"
                return mock
            return None

        async def fake_upsert_preview_record(*args, **kwargs):
            await asyncio.sleep(0)
            if kwargs.get("status") == "running":
                state["record_exists"] = True

        async def fake_build_image(*args, **kwargs):
            await asyncio.sleep(0)
            return "ephemeral-preview:abc123"

        async def fake_ensure_network():
            await asyncio.sleep(0)

        async def fake_start_container(*args, **kwargs):
            await asyncio.sleep(0)
            return "container-abc-123"

        mock_docker = MagicMock()
        mock_docker._db = MagicMock()  # truthy — activates idempotency path
        mock_docker._db.commit = AsyncMock()
        mock_docker.clone_repo = AsyncMock(return_value=tmp_path / "repo")
        mock_docker.has_compose = MagicMock(return_value=False)
        mock_docker.get_compose_file = MagicMock(return_value=None)
        mock_docker.get_compose_file.__name__ = "get_compose_file"
        mock_docker.get_preview_by_pr = AsyncMock(side_effect=fake_get_preview_by_pr)
        mock_docker.upsert_preview_record = AsyncMock(side_effect=fake_upsert_preview_record)
        mock_docker.build_image = AsyncMock(side_effect=fake_build_image)
        mock_docker._ensure_network = AsyncMock(side_effect=fake_ensure_network)
        mock_docker.start_container = AsyncMock(side_effect=fake_start_container)

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            await asyncio.gather(
                service.create_preview("owner", "repo", 42, "main", "sha1", docker_service=mock_docker),
                service.create_preview("owner", "repo", 42, "main", "sha2", docker_service=mock_docker),
            )

        assert mock_docker.start_container.call_count == 1, (
            f"Expected 1 container start, got {mock_docker.start_container.call_count}"
        )
        running_writes = [
            c for c in mock_docker.upsert_preview_record.call_args_list
            if c.kwargs.get("status") == "running"
        ]
        assert len(running_writes) == 1, (
            f"Expected 1 running DB record, got {len(running_writes)}"
        )

    @pytest.mark.asyncio
    async def test_different_prs_get_different_locks(
        self, settings: Settings, tmp_path: MagicMock
    ) -> None:
        """Different PRs should use different locks and can run concurrently."""
        import asyncio

        service = GitHubService(settings)

        call_order: list[str] = []

        async def fake_build(*args, **kwargs):
            await asyncio.sleep(0)
            call_order.append("build")
            return "ephemeral-preview:abc123"

        async def fake_start(*args, **kwargs):
            await asyncio.sleep(0)
            call_order.append("start")
            return "container-abc-123"

        mock_docker = MagicMock()
        mock_docker._db = None
        mock_docker.clone_repo = AsyncMock(return_value=tmp_path / "repo")
        mock_docker.has_compose = MagicMock(return_value=False)
        mock_docker.get_compose_file = MagicMock(return_value=None)
        mock_docker.get_compose_file.__name__ = "get_compose_file"
        mock_docker.build_image = AsyncMock(side_effect=fake_build)
        mock_docker._ensure_network = AsyncMock()
        mock_docker.start_container = AsyncMock(side_effect=fake_start)

        with (
            patch.object(service, "post_pr_comment", new_callable=AsyncMock),
            patch.object(service, "create_commit_status", new_callable=AsyncMock),
        ):
            await asyncio.gather(
                service.create_preview("owner", "repo", 10, "main", "sha1", docker_service=mock_docker),
                service.create_preview("owner", "repo", 20, "main", "sha2", docker_service=mock_docker),
            )

        assert len(call_order) == 4

    @pytest.mark.asyncio
    async def test_teardown_acquires_per_pr_lock(self, settings: Settings) -> None:
        """teardown must serialize against create via the same per-(repo, pr)
        lock, so synchronize events cannot teardown mid-create."""
        from unittest.mock import patch as mock_patch

        service = GitHubService(settings)

        mock_docker = MagicMock()
        mock_docker._db = MagicMock()
        mock_docker.get_preview_by_pr = AsyncMock(return_value=None)
        mock_docker.delete_preview_record = AsyncMock()

        with mock_patch(
            "app.services.github._get_preview_lock",
            new_callable=AsyncMock,
            side_effect=_get_preview_lock,
        ) as lock_mock:
            await service.teardown_preview(
                "owner", "repo", 42, docker_service=mock_docker
            )

        lock_mock.assert_awaited_once_with("owner/repo", 42)

    @pytest.mark.asyncio
    async def test_get_preview_lock_returns_same_lock_for_same_pr(self) -> None:
        """Same repo+pr should return the same lock object."""
        lock1 = await _get_preview_lock("owner/repo", 42)
        lock2 = await _get_preview_lock("owner/repo", 42)
        assert lock1 is lock2

    @pytest.mark.asyncio
    async def test_get_preview_lock_returns_different_lock_for_different_pr(self) -> None:
        """Different PRs should return different lock objects."""
        lock1 = await _get_preview_lock("owner/repo", 10)
        lock2 = await _get_preview_lock("owner/repo", 20)
        assert lock1 is not lock2


class TestPRDetails:
    """Tests for PR details and commit status."""

    @pytest.mark.asyncio
    async def test_get_pr_details_success(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should fetch PR details from GitHub API."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        pr_data = {"number": 42, "title": "Test PR", "state": "open"}

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            install_response = MagicMock()
            install_response.status_code = 200
            install_response.json.return_value = {"id": 42}

            token_response = MagicMock()
            token_response.status_code = 201
            token_response.json.return_value = {"token": "ghs_tok", "expires_in": 3600}

            pr_response = MagicMock()
            pr_response.status_code = 200
            pr_response.json.return_value = pr_data

            mock_client.get = AsyncMock(
                side_effect=[install_response, pr_response]
            )
            mock_client.post = AsyncMock(return_value=token_response)

            result = await service.get_pr_details("owner", "repo", 42)
            assert result == pr_data

    @pytest.mark.asyncio
    async def test_create_commit_status_success(
        self, settings: Settings, rsa_key_pair: tuple[str, str], tmp_path: MagicMock
    ) -> None:
        """Should create a commit status on GitHub."""
        key_path = tmp_path / "real-key.pem"
        key_path.write_text(rsa_key_pair[0])
        settings.github_app_private_key_path = str(key_path)

        service = GitHubService(settings)

        with patch("app.services.github.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(
                return_value=mock_client
            )
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            install_response = MagicMock()
            install_response.status_code = 200
            install_count = [0]
            def mock_get_install(*args, **kwargs):
                install_count[0] += 1
                if install_count[0] == 1:
                    return install_response
                return pr_response

            token_response = MagicMock()
            token_response.status_code = 201
            token_response.json.return_value = {"token": "ghs_tok", "expires_in": 3600}

            status_response = MagicMock()
            status_response.status_code = 201

            mock_client.get = AsyncMock(return_value=install_response)
            mock_client.post = AsyncMock(side_effect=[token_response, status_response])

            # Should not raise
            await service.create_commit_status(
                "owner", "repo", "abc123", "success", "Preview ready"
            )
