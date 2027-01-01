"""The person, not the agent, submits. These tests cover the hand-over between them."""

import io
import json

import pytest
from docx import Document

from applypilot import config, notify
from applypilot.apply import documents, guard, launcher, review


@pytest.fixture
def apply(conn, monkeypatch):
    """Run the apply loop with scripted agent results and scripted choices."""
    log = {"prompts": [], "cmds": [], "notices": [], "locks": [], "uploads": []}

    def run(results, choices=(), before_choice=None, **kwargs):
        results, choices = iter(results), iter(choices)

        class FakeClaude:
            returncode = 0

            def __init__(self, cmd, **_):
                log["cmds"].append(cmd)
                self.stdin = io.StringIO()
                self.stdin.close = lambda: log["prompts"].append(self.stdin.getvalue())
                self.stdout = [json.dumps({"type": "result", "result": next(results)})]
                upload = config.APPLY_WORKER_DIR / "worker-0" / "upload" / "Sam_Sample_Resume.docx"
                log["uploads"].append(documents.read_text(upload))

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        def choose(console, job, headline, checks, docs, guard_off):
            log["checks"] = checks
            if before_choice:
                before_choice(docs)
            return next(choices)

        monkeypatch.setattr(launcher.subprocess, "Popen", FakeClaude)
        monkeypatch.setattr(launcher, "launch_chrome", lambda *a, **k: None)
        monkeypatch.setattr(launcher, "kill_all_chrome", lambda: None)
        monkeypatch.setattr(launcher, "notify", lambda title, msg: log["notices"].append(title))
        monkeypatch.setattr(guard, "set_locked", lambda port, on: log["locks"].append(on) or True)
        monkeypatch.setattr(review, "ask", choose)
        monkeypatch.setattr(documents, "_to_pdf", lambda *a: False)
        launcher.main(limit=1, **kwargs)
        log["status"] = conn.execute("SELECT apply_status FROM jobs").fetchone()[0]
        return log

    return run


def test_only_the_person_marks_it_submitted(apply):
    log = apply(["CHECK: Excel? -> Yes\nRESULT:READY_TO_SUBMIT"], [review.SUBMITTED])
    assert log["status"] == "applied"
    assert log["notices"] == ["ApplyPilot: Ready to submit"]
    assert log["checks"] == ["Excel? -> Yes"]


def test_agent_cannot_mark_it_applied(apply):
    assert apply(["RESULT:APPLIED"], [review.LATER])["status"] is None


def test_captcha_hands_over_and_carries_on(apply):
    log = apply(["RESULT:CAPTCHA", "RESULT:READY_TO_SUBMIT"], [review.CONTINUE, review.SUBMITTED])
    assert log["notices"] == ["ApplyPilot: CAPTCHA needed", "ApplyPilot: Ready to submit"]
    assert log["locks"] == [False, True, False]  # locked again while the agent works
    assert "ALREADY OPEN" in log["prompts"][1]
    assert "Replace the ones on the form" not in log["prompts"][1]


@pytest.mark.parametrize("choice", [review.REUPLOAD, review.CONTINUE])
def test_edited_document_is_uploaded(apply, choice):
    edits = iter([True, False])

    def edit(docs):
        if next(edits):
            path = docs.files[documents.RESUME]
            doc = Document(str(path))
            doc.add_paragraph("My own line")
            doc.save(str(path))
            assert docs.changed() == ["resume"]
        else:
            assert docs.changed() == []

    log = apply(["RESULT:READY_TO_SUBMIT"] * 2, [choice, review.SUBMITTED], before_choice=edit)
    assert "My own line" not in log["uploads"][0]
    assert "My own line" in log["uploads"][1]
    assert "Replace the ones on the form" in log["prompts"][1]


def test_agent_does_not_run_if_submit_cannot_be_locked(apply, monkeypatch):
    log = apply(["RESULT:CAPTCHA"], [review.LATER])
    monkeypatch.setattr(guard, "set_locked", lambda port, on: not on)
    choices = iter([review.CONTINUE, review.LATER])
    monkeypatch.setattr(review, "ask", lambda *a: next(choices))
    monkeypatch.setattr(launcher, "run_job", lambda *a, **k: pytest.fail("agent ran without the guard"))
    job = {"title": "Clerk", "url": "u"}
    assert launcher.finish_with_person(job, "captcha", [], None, 1, 0, "m") == review.LATER
    assert log["status"] is None


def test_dry_run_does_not_wait_or_record(apply):
    log = apply(["RESULT:READY_TO_SUBMIT"], dry_run=True)
    assert log["status"] is None
    assert log["notices"] == []


def test_agent_has_no_way_around_the_guard(apply):
    cmd = apply(["RESULT:EXPIRED"])["cmds"][0]
    banned = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert {"Bash", "mcp__gmail__send_email", "mcp__playwright__browser_evaluate"} <= set(banned)


def test_edits_survive_a_later_run(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "_to_pdf", lambda *a: False)
    job = dict(conn.execute("SELECT * FROM jobs").fetchone())
    path = documents.ApplicationDocuments(job, "Sam Sample", tmp_path / "up").files[documents.COVER_LETTER]
    doc = Document(str(path))
    doc.add_paragraph("Mine")
    doc.save(str(path))
    documents.ApplicationDocuments(job, "Sam Sample", tmp_path / "up")
    assert "Mine" in documents.read_text(path)


def test_notification_failure_is_harmless(monkeypatch):
    def broken(*_):
        raise OSError

    monkeypatch.setattr(notify, "_desktop", broken)
    monkeypatch.setattr(notify, "_phone", broken)
    notify.notify("a", "b")


@pytest.mark.parametrize(("html", "blocked"), [
    ("<form><input><button>Submit application</button></form>", True),
    ("<form><input><input type=submit value=Submit></form>", True),
    ("<form><input><input><button>Apply</button></form>", True),
    ("<div><button><span>Submit Application</span></button></div>", True),
    ("<form><input><button>Review and submit</button></form>", True),
    ("<form><input><button>Next</button></form>", False),
    ("<form><input><button>Save and continue</button></form>", False),
    ("<button>Apply now</button>", False),
    ("<form><input type=email><input type=password><button>Submit</button></form>", False),
])
def test_submit_guard(html, blocked):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(executable_path=config.get_chrome_path())
        except (FileNotFoundError, sync_api.Error):
            pytest.skip("no browser")
        page = browser.new_page()
        page.add_init_script(path=str(guard.GUARD_SCRIPT))
        page.goto("data:text/html," + html)
        page.evaluate("""() => { window.hits = 0;
            document.querySelector('button, input[type=submit]').addEventListener('click', e => { hits++; e.preventDefault(); }); }""")
        target = page.locator("button, input[type=submit]").first
        target.click()
        assert page.evaluate("hits") == (0 if blocked else 1)
        page.evaluate("window.__applypilotGuard.locked = false")
        target.click()
        assert page.evaluate("hits") == (1 if blocked else 2)
        browser.close()
