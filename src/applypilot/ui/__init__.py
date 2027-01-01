"""The ApplyPilot window: a page in the person's browser, served from their own computer.

Only this computer can reach it. Every request must name localhost as its host and carry
a token that only the page has, so other websites open in the browser can't use it.
"""

import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unicodedata
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

from applypilot import config, database, learning
from applypilot.apply import launcher  # imported here because it sets signal handlers, which needs the main thread
from applypilot.apply.bridge import PREFIX
from applypilot.apply.documents import ApplicationDocuments, read_text

logger = logging.getLogger(__name__)

MAX_BODY = 15 * 1024 * 1024
BOARDS = ("indeed", "linkedin", "zip_recruiter", "glassdoor", "google")
PERSONAL = (
    "full_name", "preferred_name", "email", "phone", "address", "city", "province_state",
    "postal_code", "country", "linkedin_url", "portfolio_url",
)


class Problem(Exception):
    """Something the person can fix. The message is shown to them."""


# ── Setup ────────────────────────────────────────────────────────────────

def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _read_searches() -> dict:
    path = config.SEARCH_CONFIG_PATH
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


def _yes_no(value) -> str:
    if value in (None, ""):
        return ""
    return "Yes" if value is True or str(value).strip().lower() in ("yes", "true") else "No"


def get_setup() -> dict:
    """Everything on the Setup screen. Keys and passwords are never included."""
    profile = _read_json(config.PROFILE_PATH)
    searches = _read_searches()
    personal, work = profile.get("personal", {}), profile.get("work_authorization", {})
    pay, experience = profile.get("compensation", {}), profile.get("experience", {})
    facts = profile.get("resume_facts", {})
    places = [loc.get("location", "") for loc in searches.get("locations", [])]
    return {
        **{key: personal.get(key, "") for key in PERSONAL},
        "authorized": _yes_no(work.get("legally_authorized_to_work")),
        "sponsorship": _yes_no(work.get("require_sponsorship")),
        "permit": work.get("work_permit_type", ""),
        "salary": pay.get("salary_expectation", ""),
        "currency": pay.get("salary_currency", "USD"),
        "salary_min": pay.get("salary_range_min", ""),
        "salary_max": pay.get("salary_range_max", ""),
        "years": experience.get("years_of_experience_total", ""),
        "education": experience.get("education_level", ""),
        "current_title": experience.get("current_title") or experience.get("current_job_title", ""),
        "start_date": profile.get("availability", {}).get("earliest_start_date", "Immediately"),
        "skills": ", ".join(
            s for group in profile.get("skills_boundary", {}).values() if isinstance(group, list) for s in group
        ),
        "companies": ", ".join(facts.get("preserved_companies", [])),
        "school": facts.get("preserved_school", ""),
        "titles": ", ".join(q.get("query", "") for q in searches.get("queries", [])),
        "locations": "\n".join(p for p in places if p.lower() != "remote"),
        "remote": any(p.lower() == "remote" for p in places) if searches else True,
        "boards": searches.get("sites") or searches.get("boards") or ["indeed", "linkedin", "zip_recruiter"],
        "results": searches.get("defaults", {}).get("results_per_site", 25),
        "job_country": searches.get("defaults", {}).get("country_indeed", "usa"),
        "resume": config.RESUME_PATH.read_text(encoding="utf-8") if config.RESUME_PATH.exists() else "",
        "has_key": _has_key(),
        "phone_topic": bool(os.environ.get("NTFY_TOPIC")),
    }


def _items(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[,\n]", text) if s.strip()]


def _write_private(path: Path, text: str) -> None:
    """Replace a file in one step, readable only by this user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.new")
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    temp.replace(path)


def save_setup(data: dict) -> None:
    """Save the Setup screen. Settings that aren't on it are kept as they are."""
    form = {k: v.strip() if isinstance(v, str) else v for k, v in data.items()}
    required = {
        "full_name": "your full name", "email": "your email", "city": "your city", "country": "your country",
        "authorized": "whether you're allowed to work there", "sponsorship": "whether you need sponsorship",
        "salary": "your expected salary", "titles": "at least one job title", "resume": "your resume",
    }
    missing = [label for key, label in required.items() if not form.get(key)]
    if missing:
        raise Problem(f"Please add {', '.join(missing)}.")
    numbers = {}
    for key in ("salary", "salary_min", "salary_max"):
        numbers[key] = re.sub(r"[,\s$]", "", str(form.get(key) or ""))
        if numbers[key] and not numbers[key].isdigit():
            raise Problem("Salary must be a whole number per year, such as 55000.")
    places = [p.strip() for p in str(form.get("locations", "")).splitlines() if p.strip()]
    if not places and not form.get("remote"):
        raise Problem("Please add a location, or tick Remote jobs.")
    boards = [b for b in form.get("boards", []) if b in BOARDS]
    if not boards:
        raise Problem("Please choose at least one job board.")

    profile = _read_json(config.PROFILE_PATH)
    before = get_setup()
    profile.setdefault("personal", {}).update({key: form.get(key, "") for key in PERSONAL})
    profile.setdefault("work_authorization", {}).update(
        legally_authorized_to_work=form["authorized"], require_sponsorship=form["sponsorship"],
        work_permit_type=form.get("permit", ""),
    )
    profile.setdefault("compensation", {}).update(
        salary_expectation=numbers["salary"], salary_currency=form.get("currency") or "USD",
        salary_range_min=numbers["salary_min"] or numbers["salary"],
        salary_range_max=numbers["salary_max"] or numbers["salary"],
    )
    titles = _items(form["titles"])
    profile.setdefault("experience", {}).update(
        years_of_experience_total=form.get("years", ""), education_level=form.get("education", ""),
        current_title=form.get("current_title", ""), target_role=titles[0],
    )
    profile.setdefault("availability", {})["earliest_start_date"] = form.get("start_date") or "Immediately"
    if form.get("skills", "") != before["skills"] or "skills_boundary" not in profile:
        profile["skills_boundary"] = {"skills": _items(form.get("skills", ""))}
    profile.setdefault("resume_facts", {}).update(
        preserved_companies=_items(form.get("companies", "")), preserved_school=form.get("school", ""),
    )
    profile.setdefault("eeo_voluntary", dict.fromkeys(
        ("gender", "race_ethnicity", "veteran_status", "disability_status"), "Decline to self-identify",
    ))

    searches = _read_searches()
    tiers = {q.get("query"): q.get("tier", 1) for q in searches.get("queries", [])}
    searches["queries"] = [{"query": t, "tier": tiers.get(t, min(i + 1, 3))} for i, t in enumerate(titles)]
    searches["locations"] = [{"location": p, "remote": False} for p in places]
    if form.get("remote"):
        searches["locations"].append({"location": "Remote", "remote": True})
    searches.pop("boards", None)
    searches["sites"] = boards
    try:
        results = min(max(int(form.get("results") or 25), 5), 100)
    except ValueError:
        raise Problem("Jobs per search must be a number.") from None
    searches.setdefault("defaults", {}).update(
        results_per_site=results, country_indeed=(form.get("job_country") or "usa").lower(),
    )
    searches["defaults"].setdefault("hours_old", 72)

    _write_private(config.PROFILE_PATH, json.dumps(profile, indent=2, ensure_ascii=False))
    _write_private(config.SEARCH_CONFIG_PATH, yaml.safe_dump(searches, sort_keys=False, allow_unicode=True))
    if form["resume"] != before["resume"].strip():
        _write_private(config.RESUME_PATH, form["resume"] + "\n")


def read_resume(name: str, body: bytes) -> str:
    """Text of an uploaded resume."""
    kind = Path(name).suffix.lower()
    try:
        if kind == ".docx":
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "resume.docx"
                path.write_bytes(body)
                text = read_text(path)
        elif kind == ".pdf":
            from pypdf import PdfReader
            text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(body)).pages)
        elif kind == ".txt":
            text = body.decode("utf-8-sig", errors="replace")
        else:
            raise Problem("Please choose a Word (.docx), PDF or text file.")
    except Problem:
        raise
    except Exception:
        logger.debug("Unreadable resume", exc_info=True)
        raise Problem("That file couldn't be read. Try saving it as a Word (.docx) file.") from None
    if len(text.strip()) < 40:
        raise Problem("No text found in that file. It may be a scan. Try the Word version, or paste the text below.")
    return unicodedata.normalize("NFKC", text).strip()  # PDFs often join letters, as in "ﬁ"


def _has_key() -> bool:
    return any(os.environ.get(k) for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL"))


def save_env(name: str, value: str) -> None:
    """Set one value in .env, and in this process so that new tasks use it."""
    value = value.strip()
    if not re.fullmatch(r"[\w.\-]*", value):
        raise Problem("That doesn't look right. Copy it again, without spaces.")
    path = config.ENV_PATH
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else ["# ApplyPilot configuration"]
    lines = [line for line in lines if not line.startswith(f"{name}=")]
    if value:
        lines.append(f"{name}={value}")
        os.environ[name] = value
    else:
        os.environ.pop(name, None)
    _write_private(path, "\n".join(lines) + "\n")


def save_key(key: str) -> None:
    """Check a Gemini key with a tiny request, then save it."""
    import httpx

    from applypilot.llm import LLMClient

    key = key.strip()
    if not re.fullmatch(r"[\w.\-]{20,}", key):
        raise Problem("That doesn't look like a key. Copy it again from Google AI Studio.")
    model = os.environ.get("LLM_MODEL") if os.environ.get("GEMINI_API_KEY") else None
    client = LLMClient("https://generativelanguage.googleapis.com/v1beta/openai", model or "gemini-3.6-flash", key)
    try:
        client._chat_compat([{"role": "user", "content": "Say OK"}], 0.0, 16)
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 429:  # over the limit means that the key works
            raise Problem(f"Google didn't accept that key (error {e.response.status_code}). Copy it again.") from None
    except httpx.HTTPError:
        raise Problem("Couldn't reach Google to check the key. Check your internet connection.") from None
    except Exception:
        logger.debug("Key check failed", exc_info=True)
        raise Problem("Google didn't accept that key. Copy it again from Google AI Studio.") from None
    finally:
        client.close()
    save_env("GEMINI_API_KEY", key)


def tools() -> list[dict]:
    """Programs that ApplyPilot needs on this computer."""
    try:
        chrome = bool(config.get_chrome_path())
    except FileNotFoundError:
        chrome = False
    try:
        import jobspy  # noqa: F401
        search = True
    except ImportError:
        search = False
    return [
        {"name": "Google Chrome", "ok": chrome, "link": "https://www.google.com/chrome/"},
        {"name": "Claude Code", "ok": bool(shutil.which("claude")), "link": "https://claude.com/claude-code"},
        {"name": "Node.js", "ok": bool(shutil.which("npx")), "link": "https://nodejs.org/"},
        {"name": "Job search add-on", "ok": search,
         "link": "https://github.com/kallospeaksfornow/ApplyPilot#start-it-without-a-terminal"},
    ]


# ── Jobs ─────────────────────────────────────────────────────────────────

def _status(job: sqlite3.Row) -> str:
    if job["apply_status"] == "applied":
        return "applied"
    if job["apply_status"] == "in_progress":
        return "in_progress"
    if job["apply_error"] == "skipped by you":
        return "skipped"
    if job["apply_status"] in ("failed", "manual"):
        return "problem"
    if job["tailored_resume_path"]:
        return "ready"
    return "found"


def list_jobs() -> list[dict]:
    rows = database.get_connection().execute(
        "SELECT url, title, site, location, salary, fit_score, tailored_resume_path, apply_status, apply_error, "
        "applied_at, discovered_at FROM jobs ORDER BY fit_score IS NULL, fit_score DESC, discovered_at DESC LIMIT 1000"
    ).fetchall()
    return [
        {
            **{key: row[key] for key in ("url", "title", "site", "location", "salary", "applied_at")},
            "score": row["fit_score"], "status": _status(row),
            "problem": row["apply_error"] if _status(row) == "problem" else None,
        }
        for row in rows
    ]


def _job(url: str) -> dict:
    row = database.get_connection().execute("SELECT * FROM jobs WHERE url = ?", (url,)).fetchone()
    if not row:
        raise Problem("That job isn't in the list any more.")
    return dict(row)


def job_details(url: str) -> dict:
    job = _job(url)
    return {
        "description": job["full_description"] or job["description"] or "",
        "reason": job["score_reasoning"] or "",
        "link": job["application_url"] or job["url"],
    }


def change_job(url: str, action: str) -> None:
    job = _job(url)
    if action == "documents":
        if not job["tailored_resume_path"]:
            raise Problem("The resume for this job hasn't been written yet.")
        name = config.load_profile()["personal"]["full_name"]
        try:
            ApplicationDocuments(job, name, config.APPLY_WORKER_DIR / "unused").open()
        except FileNotFoundError:
            raise Problem(f"Couldn't open the documents. Look in {config.DOCUMENTS_DIR}") from None
    elif TASK.url_in_use(url):
        raise Problem("This application is open right now. Finish or stop it first.")
    elif action == "applied":
        launcher.mark_job(url, "applied")
    elif action == "skip":
        launcher.mark_job(url, "failed", reason="skipped by you")
    elif action == "reset":
        conn = database.get_connection()
        conn.execute(
            "UPDATE jobs SET apply_status = NULL, apply_error = NULL, apply_attempts = 0, applied_at = NULL, "
            "agent_id = NULL WHERE url = ?", (url,),
        )
        conn.commit()
    else:
        raise Problem("Unknown action.")


# ── Tasks ────────────────────────────────────────────────────────────────

class Task:
    """The one thing ApplyPilot is doing: finding jobs, writing documents or filling in forms."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self.kind = ""
        self.url: str | None = None
        self.log: deque[str] = deque(maxlen=200)
        self.review: dict | None = None
        self.confirm: dict | None = None
        self.result = ""

    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def url_in_use(self, url: str) -> bool:
        return self.running() and self.kind == "apply" and url in (self.url, (self.review or {}).get("url"))

    def start(self, kind: str, url: str | None = None, limit: int = 1) -> None:
        commands = {
            "find": ["run", "discover", "enrich", "score"],
            "write": ["run", "tailor", "cover"],
            "apply": ["apply", "--window", *(["--url", url] if url else ["--limit", str(limit)])],
        }
        if kind not in commands:
            raise Problem("Unknown task.")
        if not config.PROFILE_PATH.exists() or not config.RESUME_PATH.exists():
            raise Problem("Finish Setup first.")
        if not _has_key():
            raise Problem("Add your Google AI key in Setup first.")
        if kind == "apply":
            absent = [tool["name"] for tool in tools()[:3] if not tool["ok"]]
            if absent:
                raise Problem(f"Install {' and '.join(absent)} first. The links are in Setup.")
        with self._lock:
            if self.running():
                raise Problem("ApplyPilot is still busy. Wait for it to finish, or stop it.")
            self.kind, self.url, self.review, self.confirm, self.result = kind, url, None, None, ""
            self.log.clear()
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "applypilot", *commands[kind]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "NO_COLOR": "1", "COLUMNS": "100"},
            )
            threading.Thread(target=self._read, args=(self._proc,), daemon=True).start()

    def _read(self, proc: subprocess.Popen) -> None:
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            if line.startswith(PREFIX):
                try:
                    self._message(json.loads(line[len(PREFIX):]))
                    continue
                except json.JSONDecodeError:
                    pass
            self.log.append(line)
        code = proc.wait()
        self.review = self.confirm = None
        if not self.result:
            self.result = "done" if code == 0 else "failed"

    def _message(self, message: dict) -> None:
        kind = message.pop("kind", "")
        if kind == "review":
            self.review, self.confirm = message, None
        elif kind == "review_done":
            self.review = self.confirm = None
        elif kind == "confirm":
            self.confirm = message
        elif kind in ("event", "notice"):
            self.log.append(message.get("text", ""))
            if kind == "notice" and self.review:
                self.review["notice"] = message.get("text", "")

    def _send(self, message: dict) -> None:
        try:
            self._proc.stdin.write(json.dumps(message) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError, AttributeError):
            raise Problem("That application isn't open any more.") from None

    def answer(self, choice: str, confirmed: bool) -> None:
        if not self.running() or not self.review:
            raise Problem("Nothing is waiting for you right now.")
        self.confirm = None
        if choice == "cancel":
            return
        self._send({"choice": choice, "confirmed": confirmed})

    def stop(self) -> None:
        if not self.running():
            return
        self.result = "stopped"
        if self.kind == "apply":
            self._send({"choice": "stop"})  # lets it close Chrome and put the job back
        else:
            self._proc.terminate()

    def close(self) -> None:
        """Stop and wait, when ApplyPilot itself closes."""
        try:
            self.stop()
            if self._proc:
                self._proc.wait(timeout=20)
        except (Problem, subprocess.TimeoutExpired):
            self._proc.kill()

    def state(self) -> dict:
        return {
            "kind": self.kind, "running": self.running(), "result": self.result, "review": self.review,
            "confirm": self.confirm, "log": list(self.log)[-60:],
        }


TASK = Task()


def get_state() -> dict:
    counts: dict[str, int] = {}
    for job in list_jobs():
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    return {
        "setup_done": config.PROFILE_PATH.exists() and config.RESUME_PATH.exists() and config.SEARCH_CONFIG_PATH.exists(),
        "has_key": _has_key(), "tools": tools(), "counts": counts, "task": TASK.state(),
    }


# ── Web server ───────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "ApplyPilot"
    sys_version = ""
    token = ""

    def log_message(self, *args) -> None:
        pass

    def _reply(self, status: int, body: bytes, kind: str, **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._reply(status, json.dumps(data).encode(), "application/json")

    def _handle(self, method: str) -> None:
        # Both checks matter: the host check stops other sites that point a name at this
        # computer, and the token stops requests that didn't come from this page.
        if self.headers.get("Host") not in {f"{h}:{self.server.server_port}" for h in ("127.0.0.1", "localhost")}:
            return self._json({"error": "Not allowed"}, 403)
        url = urlsplit(self.path)
        if method == "GET" and url.path == "/":
            return self._page()
        if not secrets.compare_digest(self.headers.get("X-ApplyPilot", "").encode(), self.token.encode()):
            return self._json({"error": "ApplyPilot was restarted. Reload this page."}, 403)
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= MAX_BODY:
                raise Problem("That file is too large.")
            body = self.rfile.read(size)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            self._json(self._route(method, url.path, query, body))
        except Problem as e:
            self._json({"error": str(e)}, 400)
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            logger.debug("Bad request", exc_info=True)
            self._json({"error": "ApplyPilot didn't understand that. Reload the page and try again."}, 400)
        except Exception:
            logger.exception("Request failed: %s", url.path)
            self._json({"error": "Something went wrong. The ApplyPilot terminal window has the details."}, 500)
        finally:
            database.close_connection()

    def _route(self, method: str, path: str, query: dict, body: bytes):
        if method == "GET":
            routes = {
                "/api/state": get_state, "/api/jobs": list_jobs, "/api/setup": get_setup,
                "/api/job": lambda: job_details(query["url"]),
                "/api/learned": lambda: learning.learned(database.get_connection()),
            }
            if path not in routes:
                raise Problem("Not found.")
            return routes[path]()
        if path == "/api/resume":
            return {"text": read_resume(query["name"], body)}
        data = json.loads(body or b"{}")
        routes = {
            "/api/setup": lambda: save_setup(data),
            "/api/key": lambda: save_key(data["key"]),
            "/api/phone": lambda: save_env("NTFY_TOPIC", data["topic"]),
            "/api/task": lambda: TASK.start(data["kind"], data.get("url"), min(max(int(data.get("limit", 1)), 1), 50)),
            "/api/stop": TASK.stop,
            "/api/review": lambda: TASK.answer(data["choice"], bool(data.get("confirmed"))),
            "/api/job": lambda: change_job(data["url"], data["action"]),
            "/api/forget": lambda: learning.forget(database.get_connection(), data["url"]),
        }
        if path not in routes:
            raise Problem("Not found.")
        routes[path]()
        return {"ok": True}

    def _page(self) -> None:
        nonce = secrets.token_urlsafe(16)
        page = Path(__file__).with_name("page.html").read_text(encoding="utf-8")
        page = page.replace("__NONCE__", nonce).replace("__TOKEN__", self.token)
        self._reply(
            200, page.encode(), "text/html; charset=utf-8",
            Content_Security_Policy=(
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                "img-src data:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
            ),
            Referrer_Policy="no-referrer",
        )

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


def make_server(port: int) -> ThreadingHTTPServer:
    handler = type("Handler", (Handler,), {"token": secrets.token_urlsafe(24)})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    return server


def serve(port: int, open_browser: bool = True) -> None:
    """Run the window until the person presses Ctrl+C or closes the terminal."""
    address = f"http://127.0.0.1:{port}/"
    try:
        server = make_server(port)
    except OSError:
        print(f"ApplyPilot is probably already open: {address}\nIf it isn't, try: applypilot ui --port {port + 1}")
        if open_browser:
            webbrowser.open(address)
        return
    print(f"ApplyPilot is open at {address}\nKeep this window open while you use it. Press Ctrl+C to close ApplyPilot.")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, [address]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nClosing...")
    finally:
        TASK.close()
        server.server_close()
