"""Unit tests for Docker service."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.services.docker import (
    DockerService,
    DockerServiceError,
    NETWORK_NAME,
)


@pytest.fixture
def settings() -> Settings:
    """Create a Settings instance for testing."""
    return Settings(
        database_url="sqlite+aiosqlite:///test.db",
        github_app_id="12345",
        docker_host="unix:///var/run/docker.sock",
    )


class TestDockerServiceClient:
    """Tests for DockerService client management."""

    def test_get_client_returns_docker_client(self, settings: Settings) -> None:
        """Should return a Docker client instance."""
        with patch("app.services.docker.docker.DockerClient") as mock_client_cls:
            mock_client_cls.return_value = MagicMock()
            service = DockerService(settings=settings)
            client = service._get_client()
            assert client is not None
            mock_client_cls.assert_called_once_with(
                base_url="unix:///var/run/docker.sock"
            )

    def test_get_client_caches_instance(self, settings: Settings) -> None:
        """Should reuse the same client instance."""
        with patch("app.services.docker.docker.DockerClient") as mock_client_cls:
            mock_client_cls.return_value = MagicMock()
            service = DockerService(settings=settings)
            client1 = service._get_client()
            client2 = service._get_client()
            assert client1 is client2
            assert mock_client_cls.call_count == 1

    def test_get_client_raises_on_docker_exception(
        self, settings: Settings
    ) -> None:
        """Should wrap DockerException in DockerServiceError."""
        from docker.errors import DockerException

        with patch("app.services.docker.docker.DockerClient") as mock_client_cls:
            mock_client_cls.side_effect = DockerException("Cannot connect")
            service = DockerService(settings=settings)
            with pytest.raises(DockerServiceError, match="Failed to connect"):
                service._get_client()


class TestEnsureNetwork:
    """Tests for _ensure_network."""

    @pytest.mark.asyncio
    async def test_creates_network_if_not_exists(self, settings: Settings) -> None:
        """Should create the ephemeral network when it doesn't exist."""
        from docker.errors import NotFound

        mock_client = MagicMock()
        mock_client.networks.get.side_effect = NotFound("not found")
        mock_client.networks.create.return_value = MagicMock()

        service = DockerService(settings=settings)
        service._client = mock_client

        await service._ensure_network()

        mock_client.networks.get.assert_called_once_with(NETWORK_NAME)
        mock_client.networks.create.assert_called_once_with(
            NETWORK_NAME, driver="bridge"
        )

    @pytest.mark.asyncio
    async def test_skips_creation_if_network_exists(self, settings: Settings) -> None:
        """Should not create the network if it already exists."""
        mock_client = MagicMock()
        mock_client.networks.get.return_value = MagicMock()

        service = DockerService(settings=settings)
        service._client = mock_client

        await service._ensure_network()

        mock_client.networks.get.assert_called_once_with(NETWORK_NAME)
        mock_client.networks.create.assert_not_called()


class TestEnsureNetworkErrors:
    @pytest.mark.asyncio
    async def test_daemon_error_becomes_service_error(self, settings: Settings) -> None:
        from docker.errors import APIError

        service = DockerService(settings=settings)
        service._client = MagicMock()
        service._client.networks.get.side_effect = APIError("daemon broke")
        with pytest.raises(DockerServiceError, match="Cannot ensure network"):
            await service._ensure_network()


class TestStopContainer:
    """Tests for stop_container."""

    @pytest.mark.asyncio
    async def test_stop_container_success(self, settings: Settings) -> None:
        """Should stop and remove the container."""
        mock_client = MagicMock()
        mock_container = MagicMock()
        mock_container.labels = {"ephemeral.preview": "true"}
        mock_client.containers.get.return_value = mock_container

        service = DockerService(settings=settings)
        service._client = mock_client

        await service.stop_container("container-abc-123")

        mock_container.stop.assert_called_once_with(timeout=10)
        mock_container.remove.assert_called_once_with(force=True)

    @pytest.mark.asyncio
    async def test_stop_container_not_found(self, settings: Settings) -> None:
        """Should handle NotFound gracefully."""
        from docker.errors import NotFound

        mock_client = MagicMock()
        mock_client.containers.get.side_effect = NotFound("not found")

        service = DockerService(settings=settings)
        service._client = mock_client

        # Should not raise
        await service.stop_container("container-abc-123")


class TestDBMethods:
    """Tests for database state tracking methods."""

    @pytest.mark.asyncio
    async def test_create_preview_record(self, settings: Settings) -> None:
        """Should create a new preview record in the database."""
        mock_db = MagicMock()
        mock_db.add = MagicMock()
        mock_db.flush = AsyncMock()

        service = DockerService(settings=settings, db_session=mock_db)

        record = await service.create_preview_record(
            pr_number=42,
            repo="owner/repo",
            branch="feature/test",
            commit_sha="abc123",
            container_id="container-123",
            image_tag="ephemeral-preview:abc123",
            preview_url="https://pr-42.ephemeral.local",
        )

        assert record.pr_number == 42
        assert record.repository == "owner/repo"
        assert record.branch == "feature/test"
        assert record.commit_sha == "abc123"
        assert record.container_id == "container-123"
        assert record.url == "https://pr-42.ephemeral.local"
        assert record.status == "running"
        mock_db.add.assert_called_once()
        mock_db.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_preview_status(self, settings: Settings) -> None:
        """Should update the status of an existing preview record."""
        mock_record = MagicMock()
        mock_record.status = "running"

        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_record
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.flush = AsyncMock()

        service = DockerService(settings=settings, db_session=mock_db)

        result = await service.update_preview_status(42, "owner/repo", "failed")

        assert result == mock_record
        assert mock_record.status == "failed"
        mock_db.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_preview_status_not_found(self, settings: Settings) -> None:
        """Should return None when preview record not found."""
        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        service = DockerService(settings=settings, db_session=mock_db)

        result = await service.update_preview_status(99, "owner/repo", "failed")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_preview_by_pr(self, settings: Settings) -> None:
        """Should return the preview record matching PR and repo."""
        mock_record = MagicMock()
        mock_record.pr_number = 42

        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_record
        mock_db.execute = AsyncMock(return_value=mock_result)

        service = DockerService(settings=settings, db_session=mock_db)

        result = await service.get_preview_by_pr(42, "owner/repo")
        assert result == mock_record

    @pytest.mark.asyncio
    async def test_get_preview_by_pr_not_found(self, settings: Settings) -> None:
        """Should return None when no matching record exists."""
        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)

        service = DockerService(settings=settings, db_session=mock_db)

        result = await service.get_preview_by_pr(99, "owner/repo")
        assert result is None

    @pytest.mark.asyncio
    async def test_delete_preview_record(self, settings: Settings) -> None:
        """Should delete the preview record."""
        mock_record = MagicMock()

        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_record
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.delete = AsyncMock()
        mock_db.flush = AsyncMock()

        service = DockerService(settings=settings, db_session=mock_db)

        await service.delete_preview_record(42, "owner/repo")

        mock_db.delete.assert_called_once_with(mock_record)
        mock_db.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_preview_record_persists_image_tag(self, settings: Settings) -> None:
        """Should persist image_tag in the preview record."""
        mock_db = MagicMock()
        mock_db.add = MagicMock()
        mock_db.flush = AsyncMock()

        service = DockerService(settings=settings, db_session=mock_db)

        record = await service.create_preview_record(
            pr_number=42,
            repo="owner/repo",
            branch="feature/test",
            commit_sha="abc123",
            container_id="container-123",
            image_tag="ephemeral-preview:abc123",
            preview_url="https://pr-42.ephemeral.local",
        )

        assert record.image_tag == "ephemeral-preview:abc123"
        mock_db.add.assert_called_once()
        mock_db.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_preview_record_not_found(self, settings: Settings) -> None:
        """Should handle case where record doesn't exist."""
        mock_db = MagicMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute = AsyncMock(return_value=mock_result)
        mock_db.delete = AsyncMock()

        service = DockerService(settings=settings, db_session=mock_db)

        # Should not raise
        await service.delete_preview_record(99, "owner/repo")
        mock_db.delete.assert_not_called()
