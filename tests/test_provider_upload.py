"""artifact_write lane: push-provider file uploads.

POST /providers/{name}/files takes raw bytes, writes them into the shared
content-addressed AttachmentStore, and lands a File fact through the same
pipeline as every other attachment lane (sha256 within-scope dedupe,
SG-7 policy labeling, run bookkeeping). Synchronous — the response
carries the canonical file uuid and the dedupe verdict.
"""

import hashlib
import json

import pytest

from api.config import settings
from system.soil import get_soil
from tests.test_provider_push import _register_push_provider


@pytest.fixture()
def store_root(tmp_path, monkeypatch):
    root = tmp_path / "attachments"
    monkeypatch.setenv("MEMOGARDEN_ATTACHMENT_STORE", str(root))
    return root


def _upload(client, headers, name, data, filename="photo.jpg",
            mime_type="image/jpeg", **params):
    url = f"/api/v1/providers/{name}/files?filename={filename}"
    if mime_type:
        url += f"&mime_type={mime_type}"
    for key, value in params.items():
        if value:
            url += f"&{key}={value}"
    return client.post(url, data=data, headers={
        **headers, "Content-Type": "application/octet-stream",
    })


class TestUploadHappyPath:
    def test_upload_creates_file_fact_and_bytes(
        self, client, auth_headers, store_root
    ):
        _register_push_provider(client, auth_headers, name="camera-node")
        payload = b"\x89PNG-not-really" * 10
        response = _upload(client, auth_headers, "camera-node", payload)
        assert response.status_code == 200, response.get_json()
        body = response.get_json()

        assert body["deduped"] is False
        assert body["size"] == len(payload)
        assert body["sha256"] == hashlib.sha256(payload).hexdigest()
        assert body["status"] == "success"

        file_uuid = body["file_uuid"]
        assert file_uuid is not None

        with get_soil() as soil:
            conn = soil._get_connection()
            row = conn.execute(
                "SELECT _type, data, metadata FROM item WHERE uuid = ?",
                (file_uuid,),
            ).fetchone()
        assert row is not None
        assert row["_type"] == "File"
        fact_data = json.loads(row["data"])
        assert fact_data["filename"] == "photo.jpg"
        assert fact_data["mime_type"] == "image/jpeg"
        assert fact_data["size"] == len(payload)
        assert fact_data["sha256"] == body["sha256"]
        assert fact_data["title"] == "photo.jpg"
        on_disk = store_root / fact_data["content_path"]
        assert on_disk.read_bytes() == payload

    def test_upload_run_bookkeeping(self, client, auth_headers, store_root):
        _register_push_provider(client, auth_headers, name="camera-node")
        response = _upload(client, auth_headers, "camera-node", b"x")
        run = client.get(
            f"/api/v1/runs/{response.get_json()['run_id']}", headers=auth_headers
        ).get_json()
        assert run["status"] == "success"
        assert run["triggered_by"] == "external-app"


class TestUploadDedupe:
    def test_same_bytes_dedupe_within_scope(
        self, client, auth_headers, store_root
    ):
        _register_push_provider(client, auth_headers, name="camera-node")
        payload = b"identical-bytes"
        first = _upload(client, auth_headers, "camera-node", payload)
        second = _upload(client, auth_headers, "camera-node", payload,
                         filename="copy.jpg")
        assert second.status_code == 200
        body = second.get_json()
        assert body["deduped"] is True
        assert body["file_uuid"] == first.get_json()["file_uuid"]
        assert body["detail"]["facts_deduped"] == 1
        assert body["detail"]["facts_inserted"] == 0


class TestUploadParent:
    def test_parent_scope_inheritance_and_contained_by(
        self, client, auth_headers, store_root
    ):

        _register_push_provider(client, auth_headers, name="camera-node")
        # parent Message arrives via the push lane with decided labels
        parent_response = client.post(
            "/api/v1/providers/camera-node/push",
            json={"events": [{
                "type": "Message",
                "data": {"text": "saw this page"},
                "metadata": {"scopes": ["core_fake_scope"]},
            }]},
            headers=auth_headers,
        )
        assert parent_response.status_code == 200
        parent_uuid = parent_response.get_json()["facts"][0]["uuid"]

        response = _upload(client, auth_headers, "camera-node", b"child-bytes",
                           parent_uuid=parent_uuid)
        assert response.status_code == 200, response.get_json()
        file_uuid = response.get_json()["file_uuid"]
        with get_soil() as soil:
            conn = soil._get_connection()
            meta = json.loads(conn.execute(
                "SELECT metadata FROM item WHERE uuid = ?", (file_uuid,)
            ).fetchone()["metadata"])
            relation = conn.execute(
                "SELECT target FROM system_relation "
                "WHERE source = ? AND kind = 'contained_by'",
                (file_uuid,),
            ).fetchone()
        assert meta["scopes"] == ["core_fake_scope"]
        assert relation["target"] == parent_uuid


class TestUploadValidation:
    def test_missing_filename_400(self, client, auth_headers, store_root):
        _register_push_provider(client, auth_headers, name="camera-node")
        response = client.post("/api/v1/providers/camera-node/files",
                               data=b"x", headers=auth_headers)
        assert response.status_code == 400

    def test_empty_body_400(self, client, auth_headers, store_root):
        _register_push_provider(client, auth_headers, name="camera-node")
        response = _upload(client, auth_headers, "camera-node", b"")
        assert response.status_code == 400

    def test_unknown_provider_404(self, client, auth_headers, store_root):
        response = _upload(client, auth_headers, "ghost", b"x")
        assert response.status_code == 404

    def test_local_provider_rejected(self, client, auth_headers, store_root,
                                     tmp_path):
        from tests.test_provider_push import _register_local_provider

        _register_local_provider(client, auth_headers, tmp_path,
                                 name="upprov")
        response = _upload(client, auth_headers, "upprov", b"x")
        assert response.status_code == 400

    def test_over_upload_cap_413(self, client, auth_headers, store_root,
                                 monkeypatch):
        _register_push_provider(client, auth_headers, name="camera-node")
        monkeypatch.setattr(settings, "max_upload_bytes", 8)
        response = _upload(client, auth_headers, "camera-node", b"123456789")
        assert response.status_code == 413


class TestUploadCapabilityGating:
    def _mint_restricted(self, client, auth_headers, capabilities):
        response = client.post("/api-keys/", json={
            "name": "upload-lane", "capabilities": capabilities,
        }, headers=auth_headers)
        assert response.status_code == 201, response.get_json()
        return {"X-API-Key": response.get_json()["key"],
                "Content-Type": "application/octet-stream"}

    def test_artifact_write_key_can_upload_but_not_push(
        self, client, auth_headers, store_root
    ):
        _register_push_provider(client, auth_headers, name="camera-node")
        key = self._mint_restricted(client, auth_headers, ["artifact_write"])
        response = _upload(client, key, "camera-node", b"ok-bytes")
        assert response.status_code == 200
        push = client.post("/api/v1/providers/camera-node/push",
                           json={"events": [{"type": "Message",
                                             "data": {"text": "x"}}]},
                           headers={**key,
                                    "Content-Type": "application/json"})
        assert push.status_code == 403

    def test_push_only_key_cannot_upload(self, client, auth_headers,
                                         store_root):
        _register_push_provider(client, auth_headers, name="camera-node")
        key = self._mint_restricted(client, auth_headers, ["provider_push"])
        response = _upload(client, key, "camera-node", b"ok-bytes")
        assert response.status_code == 403
