# SPDX-License-Identifier: Apache-2.0
"""`scripts/fetch_person_detect_model.py` checks what it downloads, and the
`vela-real-model` job in parity.yml really runs the proof with it
(tan-cli#1682). No network: the download is replaced."""

from __future__ import annotations

import hashlib
import importlib.util
import urllib.error
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "python" / "scripts" / "fetch_person_detect_model.py"
PARITY = REPO_ROOT / ".github" / "workflows" / "parity.yml"


@pytest.fixture
def fetcher():
    spec = importlib.util.spec_from_file_location("fetch_person_detect_model", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_wrong_sha256_writes_nothing(fetcher, monkeypatch, tmp_path):
    monkeypatch.setattr(fetcher, "download", lambda _url: b"not the model")
    dest = tmp_path / "model.tflite"
    with pytest.raises(SystemExit, match="sha256"):
        fetcher.fetch(dest)
    assert not dest.exists()


def test_the_expected_bytes_are_written(fetcher, monkeypatch, tmp_path):
    monkeypatch.setattr(fetcher, "download", lambda _url: b"model")
    monkeypatch.setattr(fetcher, "SHA256", hashlib.sha256(b"model").hexdigest())
    dest = tmp_path / "new" / "model.tflite"
    fetcher.fetch(dest)
    assert dest.read_bytes() == b"model"


def test_a_failed_download_is_retried_then_reported(fetcher, monkeypatch):
    calls = []

    def fail(url, timeout):
        calls.append(url)
        raise urllib.error.URLError("down")

    monkeypatch.setattr(fetcher.urllib.request, "urlopen", fail)
    monkeypatch.setattr(fetcher.time, "sleep", lambda _seconds: None)
    with pytest.raises(urllib.error.URLError):
        fetcher.download(fetcher.URL)
    assert calls == [fetcher.URL] * fetcher.ATTEMPTS


def test_the_ci_job_downloads_the_model_and_names_it_to_the_test():
    job = yaml.safe_load(PARITY.read_text(encoding="utf-8"))["jobs"]["vela-real-model"]
    # No `if:` and no soft step: the job runs on every event and can fail.
    assert "if" not in job
    assert not job.get("continue-on-error")
    assert [s for s in job["steps"] if "if" in s or s.get("continue-on-error")] == []
    install, download, prove = [s["run"] for s in job["steps"] if "run" in s]
    assert "[model-compile]" in install
    model = '"${RUNNER_TEMP}/person_detect_int8.tflite"'
    assert download == f"python python/scripts/fetch_person_detect_model.py {model}"
    assert f"TAN_REAL_INT8_MODEL={model}" in prove
    assert "tests/model/test_vela_yolo_internal.py" in prove
