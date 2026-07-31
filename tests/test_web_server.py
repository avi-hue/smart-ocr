"""Security regression tests for web_server.py."""
import io
import time

import pytest

import web_server as ws


def _await_job(job_id: str, timeout: float = 30.0) -> None:
    """
    Block until a background job finishes.

    /api/process starts a daemon thread. Without this, the thread outlives the
    test and logs into streams pytest has already closed, which surfaces as a
    Loguru handler error during interpreter shutdown.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ws._jobs.get(job_id, {}).get("status") != "running":
            return
        time.sleep(0.02)


@pytest.fixture()
def client():
    ws.app.config.update(TESTING=True)
    return ws.app.test_client()


def test_job_id_validation_rejects_traversal():
    assert ws._job_dir_for("../etc") is None
    assert ws._job_dir_for("..\\..\\x") is None
    assert ws._job_dir_for("deadbeef") is not None
    assert ws._job_dir_for("a1b2c3d4").name == "a1b2c3d4"


def test_results_endpoint_rejects_bad_job_id(client):
    assert client.get("/api/results/..%2f..%2fetc").status_code == 404


def test_download_endpoint_rejects_bad_job_id(client):
    assert client.get("/api/download/not-hex-id!").status_code == 404


def test_settings_never_leaks_key_bytes(client):
    data = client.get("/api/settings").get_json()
    # Whether or not a key is configured, no real key bytes may be returned.
    val = data.get("gemini_api_key", "")
    assert val == "" or set(val) <= {"•"}   # empty or only bullet chars
    assert "has_api_key" in data


def test_upload_sanitizes_malicious_filename(client, tmp_path, monkeypatch):
    # Point the jobs dir at a temp location so the test doesn't touch the repo.
    monkeypatch.setattr(ws, "JOBS_DIR", tmp_path)
    # A tiny invalid image is fine — we only assert the *saved name* is safe and
    # that traversal is neutralized (processing will just skip a bad file).
    payload = {
        "files": (io.BytesIO(b"%PDF-1.4 minimal"), "../../../evil<script>.pdf"),
        "extractor_mode": "local",
    }
    resp = client.post("/api/process", data=payload, content_type="multipart/form-data")
    assert resp.status_code == 200
    job_id = resp.get_json()["job_id"]
    saved = ws._jobs[job_id]["files"]
    assert saved, "a file should have been saved"
    for name in saved:
        assert "/" not in name and "\\" not in name
        assert "<" not in name and ">" not in name
    _await_job(job_id)
