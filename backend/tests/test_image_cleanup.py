"""Image sweep parsing and image removal on teardown (R6)."""

import time
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import APIError, ImageNotFound

from app.services.docker import (
    DockerService,
    DockerServiceError,
    _parse_image_created,
)


@pytest.mark.parametrize(
    "value,expected_none",
    [
        ("2026-09-16T18:29:05.159194429Z", False),
        ("2026-09-16T18:29:05Z", False),
        ("2026-09-16T18:29:05+00:00", False),
        ("2026-09-16T18:29:05", False),
        (1700000000, False),
        (1700000000.5, False),
        ("garbage", True),
        ("2026-13-45T99:99:99Z", True),
        ("", True),
        (None, True),
        (True, True),
        ([], True),
    ],
)
def test_parse_image_created(value, expected_none) -> None:
    assert (_parse_image_created(value) is None) is expected_none


def test_parse_image_created_value() -> None:
    assert _parse_image_created("2026-09-16T18:29:05.159194429Z") == pytest.approx(
        1789583345.159194, abs=2e5
    )
    assert _parse_image_created("1970-01-01T00:00:10.5Z") == pytest.approx(10.5)


@pytest.mark.asyncio
async def test_sweep_handles_iso_created_and_skips_unparseable() -> None:
    old = MagicMock(tags=["ephemeral-preview:old"])
    old.attrs = {"Created": "2020-01-01T00:00:00.123456789Z"}
    bad = MagicMock(tags=["ephemeral-preview:bad"])
    bad.attrs = {"Created": "nope"}
    fresh = MagicMock(tags=["ephemeral-preview:new"])
    fresh.attrs = {
        "Created": time.strftime("%Y-%m-%dT%H:%M:%S.000000001Z", time.gmtime())
    }
    client = MagicMock()
    client.images.list.return_value = [old, bad, fresh]
    service = DockerService()
    with patch.object(service, "_get_client", return_value=client):
        removed = await service.sweep_stale_images(max_age_days=3)
    assert removed == ["ephemeral-preview:old"]


def _container(labels, tags):
    c = MagicMock()
    c.labels = labels
    c.image.tags = tags
    return c


def test_stop_removes_preview_image() -> None:
    client = MagicMock()
    container = _container(
        {"ephemeral.preview": "true"}, ["ephemeral-preview:abc", "other:1"]
    )
    client.containers.get.return_value = container
    service = DockerService()
    with patch.object(service, "_get_client", return_value=client):
        service._stop_container_sync("cid123456789")
    container.remove.assert_called_once_with(force=True)
    client.images.remove.assert_called_once_with("ephemeral-preview:abc")


@pytest.mark.parametrize("exc", [ImageNotFound("x"), APIError("conflict")])
def test_stop_image_removal_failure_never_raises(exc) -> None:
    client = MagicMock()
    client.containers.get.return_value = _container(
        {"ephemeral.preview": "true"}, ["ephemeral-preview:abc"]
    )
    client.images.remove.side_effect = exc
    service = DockerService()
    with patch.object(service, "_get_client", return_value=client):
        service._stop_container_sync("cid123456789")


def test_stop_without_image_metadata_is_fine() -> None:
    client = MagicMock()
    container = MagicMock()
    container.labels = {"ephemeral.preview": "true"}
    type(container).image = property(
        lambda self: (_ for _ in ()).throw(RuntimeError("gone"))
    )
    client.containers.get.return_value = container
    service = DockerService()
    with patch.object(service, "_get_client", return_value=client):
        service._stop_container_sync("cid123456789")
    client.images.remove.assert_not_called()


@pytest.mark.parametrize("labels", [{}, {"ephemeral.preview": "false"}, None])
def test_stop_refuses_non_preview_container(labels) -> None:
    client = MagicMock()
    container = _container(labels, ["traefik:v3"])
    client.containers.get.return_value = container
    service = DockerService()
    with patch.object(service, "_get_client", return_value=client):
        with pytest.raises(DockerServiceError, match="non-preview"):
            service._stop_container_sync("traefikid1234")
    container.stop.assert_not_called()
    container.remove.assert_not_called()
