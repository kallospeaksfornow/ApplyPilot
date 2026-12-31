"""Regression tests for discovery filtering and the apply queue."""

import io
import json

import pytest

from applypilot import config, database
from applypilot.apply import launcher, prompt
from applypilot.discovery import jobspy, smartextract, workday

URL = "https://jobs.example/1"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    for name in ("APP_DIR", "LOG_DIR", "APPLY_WORKER_DIR"):
        monkeypatch.setattr(config, name, tmp_path / name)
        (tmp_path / name).mkdir()
    db = database.init_db(tmp_path / "test.db")
    monkeypatch.setattr(launcher, "get_connection", lambda: db)
    (tmp_path / "r.pdf").write_bytes(b"resume")
    (tmp_path / "r.txt").write_text("resume")
    db.execute(
        "INSERT INTO jobs (url, title, site, fit_score, tailored_resume_path) VALUES (?, 'Clerk', 'Co', 9, ?)",
        (URL, str(tmp_path / "r.txt")),
    )
    db.commit()
    profile = {
        "personal": {"full_name": "Sam Sample", "email": "sam@example.com", "phone": "555", "city": "Springfield"},
        "work_authorization": {},
        "compensation": {"salary_expectation": "50000"},
    }
    monkeypatch.setattr(config, "load_profile", lambda: profile)
    monkeypatch.setattr(config, "load_search_config", dict)
    return db


@pytest.mark.parametrize("mod", [jobspy, workday, smartextract])
def test_location_filter(mod):
    assert mod._location_ok("New York, NY", *config.load_location_filter({}))
    cfg = {"location": {"accept_patterns": ["New York"], "reject_patterns": ["London"]}}
    accept, reject = config.load_location_filter(cfg)
    assert mod._location_ok("New York, NY", accept, reject)
    assert not mod._location_ok("Boston, MA", accept, reject)
    assert not mod._location_ok("London, UK", [], reject)


def test_target_url(conn):
    assert launcher.acquire_job(target_url=URL)["url"] == URL
    launcher.mark_result(URL, "applied")
    assert launcher.acquire_job(target_url=URL) is None


def _run(monkeypatch, dry_run, result):
    seen = {}

    class FakeClaude:
        returncode = 0

        def __init__(self, cmd, **_):
            seen["cmd"] = cmd
            self.stdin = io.StringIO()
            self.stdin.close = lambda: seen.update(prompt=self.stdin.getvalue())
            self.stdout = [json.dumps({"type": "result", "result": result})]

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(launcher.subprocess, "Popen", FakeClaude)
    monkeypatch.setattr(launcher, "launch_chrome", lambda *a, **k: None)
    monkeypatch.setattr(launcher, "reset_worker_dir", lambda _: config.APP_DIR)
    monkeypatch.setattr(launcher, "kill_all_chrome", lambda: None)
    launcher.main(limit=3, dry_run=dry_run)
    return seen


@pytest.mark.parametrize("result", ["RESULT:DRY_RUN", "RESULT:APPLIED"])
def test_dry_run_is_not_recorded_or_emailed(conn, monkeypatch, result):
    seen = _run(monkeypatch, True, result)
    assert "mcp__gmail__send_email" in seen["cmd"][seen["cmd"].index("--disallowedTools") + 1]
    assert seen["prompt"].startswith("== DRY RUN")
    row = conn.execute("SELECT apply_status, applied_at FROM jobs").fetchone()
    assert tuple(row) == (None, None)


def test_real_run_is_recorded(conn, monkeypatch):
    seen = _run(monkeypatch, False, "RESULT:APPLIED")
    assert "send_email" not in seen["cmd"][seen["cmd"].index("--disallowedTools") + 1]
    assert "== DRY RUN" not in seen["prompt"]
    assert conn.execute("SELECT apply_status FROM jobs").fetchone()[0] == "applied"


def test_workers_do_not_share_upload_files(conn):
    job = dict(conn.execute("SELECT * FROM jobs").fetchone())
    for wid in (0, 1):
        prompt.build_prompt(job, "resume", worker_id=wid)
    assert len(list(config.APPLY_WORKER_DIR.glob("*/Sam_Sample_Resume.pdf"))) == 2
