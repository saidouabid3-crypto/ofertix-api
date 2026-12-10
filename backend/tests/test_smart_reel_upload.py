"""Isolated multipart contract tests; never call Firebase or Cloudinary."""

from unittest.mock import AsyncMock, Mock

import pytest
from cloudinary.exceptions import Error as CloudinaryError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import require_active_user
from routes import smart_reels


@pytest.fixture
def mocked_endpoint(monkeypatch):
    app = FastAPI()
    app.include_router(smart_reels.router)
    app.dependency_overrides[require_active_user] = lambda: {"uid": "fixture-user"}
    monkeypatch.setattr(smart_reels, "_VIDEO_MAX_BYTES", 8)

    def upload(video):
        assert video.filename == "sample.mp4"
        assert video.file.read() == b"12345678"
        return {"secure_url": "https://res.cloudinary.com/fixture/video/upload/sample.mp4"}

    def create(payload, current_user, verified_admin_upload=False):
        assert current_user == {"uid": "fixture-user"}
        assert payload.title == "Phone offer"
        assert str(payload.video_url).endswith("/sample.mp4")
        return {
            "id": "test-submission",
            "title": payload.title,
            "store": payload.store,
            "current_price": payload.current_price,
            "video_mp4_url": str(payload.video_url),
            "thumbnail_url": "",
            "status": "approved" if verified_admin_upload else "pending",
            "created_at": "2026-12-10T00:00:00Z",
        }

    mock_upload = Mock(side_effect=upload)
    mock_create = Mock(side_effect=create)
    monkeypatch.setattr(smart_reels, "is_admin_user", AsyncMock(return_value=False))
    monkeypatch.setattr(smart_reels.cloudinary_upload_service, "upload_reel_video", mock_upload)
    monkeypatch.setattr(smart_reels.smart_reel_service, "create_reel", mock_create)
    return TestClient(app), mock_upload, mock_create


def submit(client, *, data=None, video=b"12345678"):
    return client.post(
        "/smart-reels/upload",
        files={"video": ("sample.mp4", video, "video/mp4")},
        data={
            "title": " Phone offer ",
            "store": "Store",
            "current_price": "123.45",
            **(data or {}),
        },
    )


def test_reel_limit_boundary_and_pending_receipt(mocked_endpoint):
    client, upload, create = mocked_endpoint
    result = submit(client)
    assert result.status_code == 200
    assert result.json()["id"] == "test-submission"
    assert result.json()["status"] == "pending"
    upload.assert_called_once()
    create.assert_called_once()


@pytest.mark.parametrize("data", [
    {"old_price": "40"},
    {"current_price": "inf"},
    {"title": "  A  "},
    {"description": "x" * 301},
    {"affiliate_url": "not-a-link"},
])
def test_bad_details_do_not_upload_media(mocked_endpoint, data):
    client, upload, create = mocked_endpoint
    assert submit(client, data=data).status_code == 422
    upload.assert_not_called()
    create.assert_not_called()


@pytest.mark.parametrize(("video", "code"), [(b"123456789", 413), (b"", 400)])
def test_bad_file_size_does_not_upload_media(mocked_endpoint, video, code):
    client, upload, create = mocked_endpoint
    assert submit(client, video=video).status_code == code
    upload.assert_not_called()
    create.assert_not_called()


def test_provider_failure_has_safe_error_and_does_not_create_reel(mocked_endpoint):
    client, upload, create = mocked_endpoint
    upload.side_effect = CloudinaryError("simulated private provider details")
    result = submit(client)
    assert result.status_code == 502
    assert result.json()["detail"] == "Video storage rejected the upload"
    assert "private" not in result.text
    create.assert_not_called()


def test_missing_provider_url_does_not_create_reel(mocked_endpoint):
    client, upload, create = mocked_endpoint
    upload.side_effect = None
    upload.return_value = {"secure_url": ""}
    result = submit(client)
    assert result.status_code == 502
    assert result.json()["detail"] == "Video storage returned no URL"
    create.assert_not_called()


def test_only_authenticated_admin_upload_enables_auto_publication(mocked_endpoint):
    client, upload, create = mocked_endpoint
    smart_reels.is_admin_user.return_value = True
    result = submit(client)
    assert result.status_code == 200 and result.json()["status"] == "approved"
    smart_reels.is_admin_user.assert_awaited_once_with({"uid": "fixture-user"})
    assert create.call_args.kwargs["verified_admin_upload"] is True

    # Direct URL submissions cannot request the server-only flag.
    create.reset_mock()
    smart_reels.is_admin_user.reset_mock()
    result = client.post("/smart-reels", json={
        "title": "Phone offer", "store": "Store", "current_price": 123.45,
        "video_url": "https://res.cloudinary.com/fixture/video/upload/sample.mp4",
        "verified_admin_upload": True, "status": "approved", "visibleToUsers": True,
    })
    assert result.status_code == 200 and result.json()["status"] == "pending"
    assert "verified_admin_upload" not in create.call_args.kwargs
    smart_reels.is_admin_user.assert_not_awaited()
