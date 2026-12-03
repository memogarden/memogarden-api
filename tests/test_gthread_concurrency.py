"""Pre-gthread concurrency hardening tests.

Covers:
1. api_keys.last_seen is committed inside a short BEGIN IMMEDIATE transaction
   (not held uncommitted until Core.__del__ GC rollback).
2. PermissionDenied during API-key capability checks does not leak an open
   SQLite write transaction across exception frames.
3. Concurrent multi-threaded X-API-Key GETs and Core write verbs succeed
   without SQLITE_BUSY / 'database is locked' errors.
"""

import threading

from system.core import get_core


def _create_key(client, auth_headers, name="gthread-key", capabilities=None):
    payload = {"name": name}
    if capabilities is not None:
        payload["capabilities"] = capabilities
    resp = client.post("/api-keys/", json=payload, headers=auth_headers)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def test_api_key_last_seen_persisted_and_no_write_lock_leaked(client, auth_headers):
    """Read-only X-API-Key GET must commit last_seen and release core.db immediately."""
    key = _create_key(client, auth_headers, name="last-seen-persist")
    assert key["last_seen"] is None

    resp = client.get("/auth/me", headers={"X-API-Key": key["key"]})
    assert resp.status_code == 200, resp.get_json()

    # Check on a fresh Core connection immediately (no gc.collect() needed):
    # last_seen must be committed and a fresh BEGIN IMMEDIATE must succeed.
    with get_core() as core:
        row = core._conn.execute(
            "SELECT last_seen FROM api_keys WHERE id = ?", (key["id"],)
        ).fetchone()
        assert row is not None and row["last_seen"] is not None
        with core.write_txn():
            # Would raise SQLITE_BUSY if auth leaked an uncommitted write txn
            core._conn.execute("SELECT 1").fetchone()


def test_capability_denied_does_not_leak_write_lock(client, auth_headers):
    """A 403 PermissionDenied on a restricted key must not hold a core.db write lock."""
    key = _create_key(
        client, auth_headers, name="restricted-key", capabilities=["provider_run"]
    )
    resp = client.post(
        "/mg",
        json={"op": "query", "target_type": "entity", "type": "Artifact"},
        headers={"X-API-Key": key["key"]},
    )
    assert resp.status_code == 403, resp.get_json()

    with get_core() as core:
        row = core._conn.execute(
            "SELECT last_seen FROM api_keys WHERE id = ?", (key["id"],)
        ).fetchone()
        assert row is not None and row["last_seen"] is not None
        with core.write_txn():
            core._conn.execute("SELECT 1").fetchone()


def test_concurrent_api_key_gets_and_core_writes_zero_locked(flask_app, client, auth_headers):
    """Concurrent X-API-Key GETs + Core create/edit verbs under multiple threads
    must produce zero database-is-locked errors and persist all writes."""
    key = _create_key(client, auth_headers, name="concurrent-gthread-key")
    api_headers = {"X-API-Key": key["key"]}

    reader_threads = 4
    writer_threads = 4
    reads_per_thread = 6
    writes_per_thread = 5
    barrier = threading.Barrier(reader_threads + writer_threads)
    errors: list[str] = []
    created_uuids: list[str] = []
    lock = threading.Lock()

    def reader_worker(idx: int) -> None:
        try:
            with flask_app.test_client() as tc:
                barrier.wait()
                for _ in range(reads_per_thread):
                    r = tc.get("/auth/me", headers=api_headers)
                    if r.status_code != 200:
                        with lock:
                            errors.append(f"reader-{idx}: status {r.status_code} {r.get_data(as_text=True)}")
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(f"reader-{idx}: {exc!r}")

    def writer_worker(idx: int) -> None:
        try:
            with flask_app.test_client() as tc:
                barrier.wait()
                for i in range(writes_per_thread):
                    cr = tc.post(
                        "/mg",
                        json={
                            "op": "create",
                            "type": "Artifact",
                            "data": {"label": f"w{idx}-{i}", "content": "v0"},
                        },
                        headers=api_headers,
                    )
                    if cr.status_code != 200:
                        with lock:
                            errors.append(f"writer-{idx}-create-{i}: {cr.status_code} {cr.get_data(as_text=True)}")
                        continue
                    ent_uuid = cr.get_json()["result"]["uuid"]
                    ed = tc.post(
                        "/mg",
                        json={
                            "op": "edit",
                            "target": ent_uuid,
                            "set": {"content": f"v1-{idx}-{i}"},
                        },
                        headers=api_headers,
                    )
                    if ed.status_code != 200:
                        with lock:
                            errors.append(f"writer-{idx}-edit-{i}: {ed.status_code} {ed.get_data(as_text=True)}")
                        continue
                    with lock:
                        created_uuids.append(ent_uuid)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(f"writer-{idx}: {exc!r}")

    threads = [
        threading.Thread(target=reader_worker, args=(i,)) for i in range(reader_threads)
    ] + [
        threading.Thread(target=writer_worker, args=(i,)) for i in range(writer_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(created_uuids) == writer_threads * writes_per_thread

    with get_core() as core:
        row = core._conn.execute(
            "SELECT last_seen FROM api_keys WHERE id = ?", (key["id"],)
        ).fetchone()
        assert row is not None and row["last_seen"] is not None
