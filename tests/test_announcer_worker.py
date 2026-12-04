"""The announcer render worker: job handling without a GPU or the Pi.

Qwen3Backend is replaced before it can import mlx or torch. requests is
replaced anywhere a PiClient method would open a socket.
"""
from __future__ import annotations

import pytest
import requests

import announcer_worker as worker


class FakeBackend:
    def __init__(self):
        self.calls = []

    def synthesize(self, text, instruct):
        self.calls.append((text, instruct))
        return b"RIFF-fake-wav"


class BoomBackend(FakeBackend):
    def synthesize(self, text, instruct):
        raise RuntimeError("gpu fell over")


class FakePi:
    def __init__(self, jobs=None, fail_processing=None):
        self.jobs = list(jobs or [])
        self.fail_processing = fail_processing
        self.statuses = []
        self.uploads = []
        self.beats = 0
        self.worker_id = "test-worker"
        self.base = "https://pi.example"

    def heartbeat(self):
        self.beats += 1

    def pending_jobs(self):
        return list(self.jobs)

    def set_status(self, job_id, status, error=""):
        if status == "PROCESSING" and self.fail_processing is not None:
            raise self.fail_processing
        self.statuses.append((job_id, status, error))

    def upload(self, job_id, wav):
        self.uploads.append((job_id, wav))


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    err = requests.HTTPError(f"http {status}")
    err.response = response
    return err


def test_a_job_without_a_script_is_failed_and_the_tts_is_not_called():
    pi = FakePi()
    backend = FakeBackend()
    worker.run_job(pi, backend, {"id": "legacy", "text": "   "})
    assert backend.calls == []
    assert pi.uploads == []
    assert pi.statuses == [(
        "legacy", "FAILED", "legacy job without a script — re-render from the Announcer",
    )]


def test_a_job_is_marked_processing_then_uploaded():
    pi = FakePi()
    backend = FakeBackend()
    worker.run_job(pi, backend, {"id": "j1", "text": "Now batting, number twelve", "kind": "player"})
    assert backend.calls == [("Now batting, number twelve", worker.DEFAULT_INSTRUCT)]
    assert pi.statuses == [("j1", "PROCESSING", "")]
    assert pi.uploads == [("j1", b"RIFF-fake-wav")]


def test_a_job_instruct_is_passed_to_the_backend():
    pi = FakePi()
    backend = FakeBackend()
    worker.run_job(pi, backend, {"id": "j2", "text": "Home run", "instruct": "whisper it"})
    assert backend.calls == [("Home run", "whisper it")]


def test_a_409_means_another_worker_took_the_job():
    pi = FakePi(fail_processing=_http_error(409))
    backend = FakeBackend()
    worker.run_job(pi, backend, {"id": "j3", "text": "Now batting"})
    assert backend.calls == []
    assert pi.uploads == []
    assert pi.statuses == []


def test_any_other_status_error_is_raised():
    pi = FakePi(fail_processing=_http_error(500))
    with pytest.raises(requests.HTTPError):
        worker.run_job(pi, FakeBackend(), {"id": "j4", "text": "Now batting"})


def test_a_synthesis_error_fails_the_job():
    pi = FakePi()
    worker.run_job(pi, BoomBackend(), {"id": "j5", "text": "Now batting"})
    assert pi.statuses[-1][0:2] == ("j5", "FAILED")
    assert "gpu fell over" in pi.statuses[-1][2]
    assert pi.uploads == []


def test_an_upload_error_fails_the_job():
    class UploadFails(FakePi):
        def upload(self, job_id, wav):
            raise RuntimeError("pi refused the wav")

    pi = UploadFails()
    worker.run_job(pi, FakeBackend(), {"id": "j6", "text": "Now batting"})
    assert ("j6", "PROCESSING", "") in pi.statuses
    assert pi.statuses[-1][0:2] == ("j6", "FAILED")
    assert "pi refused the wav" in pi.statuses[-1][2]


def test_pi_client_uses_the_token_and_does_not_open_a_real_socket(monkeypatch):
    seen = {}

    class Ok:
        def raise_for_status(self):
            return None

        def json(self):
            return {"jobs": [{"id": "queued"}]}

    def post(url, headers=None, json=None, files=None, timeout=None):
        seen.setdefault("posts", []).append({
            "url": url, "headers": headers, "json": json, "files": files, "timeout": timeout,
        })
        return Ok()

    def get(url, headers=None, timeout=None):
        seen["get"] = {"url": url, "headers": headers}
        return Ok()

    monkeypatch.setattr(worker.requests, "post", post)
    monkeypatch.setattr(worker.requests, "get", get)
    monkeypatch.setattr(worker.requests, "patch", post)
    pi = worker.PiClient("https://pi.example/", "secret-token", "https://pi.example/", "mac-1")
    pi.heartbeat()
    assert pi.pending_jobs() == [{"id": "queued"}]
    pi.set_status("j7", "FAILED", "x" * 400)
    pi.upload("j7", b"wav")

    beat = seen["posts"][0]
    assert beat["url"] == "https://pi.example/api/announcer/heartbeat"
    assert beat["headers"] == {"Origin": "https://pi.example/", "X-Dugout-Token": "secret-token"}
    assert pi.base == "https://pi.example"
    assert beat["json"] == {"worker_id": "mac-1", "version": worker.WORKER_VERSION}
    assert seen["get"]["url"] == "https://pi.example/api/announcer/render-queue"
    failed = seen["posts"][1]
    assert failed["url"].endswith("/api/announcer/render-queue/j7")
    assert failed["json"]["error"] == "x" * 300
    assert failed["json"]["status"] == "FAILED"
    uploaded = seen["posts"][2]
    assert uploaded["url"].endswith("/api/announcer/render-complete/j7")
    assert uploaded["files"]["audio"][0] == "render.wav"
    assert uploaded["files"]["audio"][1] == b"wav"


def test_serve_runs_one_poll_then_sleeps(monkeypatch):
    pi = FakePi(jobs=[{"id": "j8", "text": "Now batting, number twelve"}])
    backend = FakeBackend()
    monkeypatch.setattr(worker.time, "time", lambda: 1_000.0)

    def stop(seconds):
        assert seconds == worker.POLL_INTERVAL_SECONDS
        raise RuntimeError("stop-loop")

    monkeypatch.setattr(worker.time, "sleep", stop)
    with pytest.raises(RuntimeError, match="stop-loop"):
        worker.serve(pi, backend)
    assert pi.beats == 2
    assert backend.calls == [("Now batting, number twelve", worker.DEFAULT_INSTRUCT)]
    assert pi.uploads == [("j8", b"RIFF-fake-wav")]


def test_serve_logs_a_poll_error_and_still_waits(monkeypatch):
    class Down(FakePi):
        def pending_jobs(self):
            raise ConnectionError("pi down")

    pi = Down()
    monkeypatch.setattr(worker.time, "time", lambda: 1_000.0)
    def stop(_seconds):
        raise RuntimeError("stop-loop")

    monkeypatch.setattr(worker.time, "sleep", stop)
    with pytest.raises(RuntimeError, match="stop-loop"):
        worker.serve(pi, FakeBackend())
    assert pi.beats == 1


def test_main_refuses_to_poll_without_the_pi_env(monkeypatch, capsys):
    monkeypatch.setattr(worker, "Qwen3Backend", FakeBackend)
    monkeypatch.setattr(worker.sys, "argv", ["announcer_worker.py"])
    monkeypatch.delenv("PI_API_URL", raising=False)
    monkeypatch.delenv("DUGOUT_WRITE_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        worker.main()
    assert "PI_API_URL" in str(exc.value)


def test_main_once_writes_the_wav_from_the_fake_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "Qwen3Backend", FakeBackend)
    out = tmp_path / "out.wav"
    monkeypatch.setattr(worker.sys, "argv", ["announcer_worker.py", "--once", "Play ball", "--out", str(out)])
    worker.main()
    assert out.read_bytes() == b"RIFF-fake-wav"
