"""Apply orchestration: acquire jobs, spawn Claude Code sessions, hand over to the person.

This is the main entry point for the apply pipeline. It pulls jobs from
the database, launches Chrome + Claude Code to fill in each application,
then notifies the person, who reviews and submits it. ApplyPilot never submits. Supports parallel workers via --workers.
"""

import atexit
import io
import json
import logging
import os
import platform
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.live import Live

from applypilot import config, learning
from applypilot.notify import notify
from applypilot.database import get_connection
from applypilot.apply import dashboard, guard, prompt as prompt_mod, review
from applypilot.apply.bridge import Bridge
from applypilot.apply.documents import COVER_LETTER, RESUME, ApplicationDocuments, has_edits
from applypilot.apply.chrome import (
    launch_chrome, cleanup_worker, kill_all_chrome,
    reset_worker_dir, cleanup_on_exit, _kill_process_tree,
    BASE_CDP_PORT,
)
from applypilot.apply.dashboard import (
    init_worker, update_state, add_event, get_state,
    render_full, get_totals,
)

logger = logging.getLogger(__name__)

# Blocked sites loaded from config/sites.yaml
def _load_blocked():
    from applypilot.config import load_blocked_sites
    return load_blocked_sites()

# How often to poll the DB when the queue is empty (seconds)
POLL_INTERVAL = config.DEFAULTS["poll_interval"]

# Thread-safe shutdown coordination
_stop_event = threading.Event()

# Track active Claude Code processes for skip (Ctrl+C) handling
_claude_procs: dict[int, subprocess.Popen] = {}
_claude_lock = threading.Lock()

# One review at a time. The live dashboard pauses while a person is typing.
_review_lock = threading.Lock()
_reviewing = threading.Event()
_live: Live | None = None
_bridge: Bridge | None = None  # set when the ApplyPilot window runs this

# Statuses that only last for one run, so the job isn't picked again straight away
PARKED = ("dry_run", "later")

# Results where the person takes over in the open Chrome window
HANDOVER = {
    "ready_to_submit": ("Ready to submit", "Everything is filled in. Review it, then click Submit in Chrome."),
    "captcha": ("CAPTCHA needed", "Solve the CAPTCHA in Chrome, then carry on."),
    "login_issue": ("Sign-in needed", "Sign in or create the account in Chrome, then carry on."),
    "applied": ("Check this application", "The assistant reports this as already submitted. Check in Chrome."),
}

# Register cleanup on exit
atexit.register(cleanup_on_exit)
if platform.system() != "Windows":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))  # terminal window closed


# ---------------------------------------------------------------------------
# MCP config
# ---------------------------------------------------------------------------

def _make_mcp_config(cdp_port: int) -> dict:
    """Build MCP config dict for a specific CDP port."""
    return {
        "mcpServers": {
            "playwright": {
                "command": "npx",
                "args": [
                    "@playwright/mcp@latest",
                    f"--cdp-endpoint=http://localhost:{cdp_port}",
                    f"--viewport-size={config.DEFAULTS['viewport']}",
                    f"--init-script={guard.GUARD_SCRIPT}",
                ],
            },
            "gmail": {
                "command": "npx",
                "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
            },
        }
    }


# The agent only gets the browser and read-only email. Without these it can't run code
# in the page (which could get around the submit guard), send email or touch files.
DISALLOWED_TOOLS = ",".join([
    "Bash", "PowerShell", "Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep",
    "WebFetch", "WebSearch", "Agent", "Task", "Skill",
    "mcp__playwright__browser_evaluate",
    "mcp__playwright__browser_run_code",
    "mcp__playwright__browser_run_code_unsafe",
    *(f"mcp__gmail__{name}" for name in (
        "send_email", "draft_email", "modify_email", "delete_email", "download_attachment",
        "batch_modify_emails", "batch_delete_emails", "create_label", "update_label",
        "delete_label", "get_or_create_label", "list_email_labels", "create_filter",
        "create_filter_from_template", "list_filters", "get_filter", "delete_filter",
    )),
])


def _claude_command(model: str, mcp_config_path: Path) -> list[str]:
    """Claude Code command for one agent run. The prompt goes in on stdin."""
    return [
        "claude",
        "--model", model,
        "-p",
        "--mcp-config", str(mcp_config_path),
        "--strict-mcp-config",
        "--permission-mode", "bypassPermissions",
        "--no-session-persistence",
        "--disallowedTools", DISALLOWED_TOOLS,
        "--output-format", "stream-json",
        "--verbose", "-",
    ]


# ---------------------------------------------------------------------------
# Database operations
# ---------------------------------------------------------------------------

def acquire_job(target_url: str | None = None, min_score: int = 7,
                worker_id: int = 0) -> dict | None:
    """Atomically acquire the next job to apply to.

    Args:
        target_url: Apply to a specific URL instead of picking from queue.
        min_score: Minimum fit_score threshold.
        worker_id: Worker claiming this job (for tracking).

    Returns:
        Job dict or None if the queue is empty.
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")

        if target_url:
            like = f"%{target_url.split('?')[0].rstrip('/')}%"
            row = conn.execute("""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path,
                       tailored_at, cover_letter_at
                FROM jobs
                WHERE (url = ? OR application_url = ? OR application_url LIKE ? OR url LIKE ?)
                  AND tailored_resume_path IS NOT NULL
                  AND (apply_status IS NULL OR apply_status NOT IN ('in_progress', 'applied'))
                LIMIT 1
            """, (target_url, target_url, like, like)).fetchone()
        else:
            blocked_sites, blocked_patterns = _load_blocked()
            # Build parameterized filters to avoid SQL injection
            params: list = [min_score]
            site_clause = ""
            if blocked_sites:
                placeholders = ",".join("?" * len(blocked_sites))
                site_clause = f"AND site NOT IN ({placeholders})"
                params.extend(blocked_sites)
            url_clauses = ""
            if blocked_patterns:
                url_clauses = " ".join(f"AND url NOT LIKE ?" for _ in blocked_patterns)
                params.extend(blocked_patterns)
            row = conn.execute(f"""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path,
                       tailored_at, cover_letter_at
                FROM jobs
                WHERE tailored_resume_path IS NOT NULL
                  AND (apply_status IS NULL OR apply_status = 'failed')
                  AND (apply_attempts IS NULL OR apply_attempts < ?)
                  AND fit_score >= ?
                  {site_clause}
                  {url_clauses}
                ORDER BY fit_score DESC, url
                LIMIT 1
            """, [config.DEFAULTS["max_apply_attempts"]] + params).fetchone()

        if not row:
            conn.rollback()
            return None

        # Skip manual ATS sites (unsolvable CAPTCHAs)
        from applypilot.config import is_manual_ats
        apply_url = row["application_url"] or row["url"]
        if is_manual_ats(apply_url):
            conn.execute(
                "UPDATE jobs SET apply_status = 'manual', apply_error = 'manual ATS' WHERE url = ?",
                (row["url"],),
            )
            conn.commit()
            logger.info("Skipping manual ATS: %s", row["url"][:80])
            return None

        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""
            UPDATE jobs SET apply_status = 'in_progress',
                           agent_id = ?,
                           last_attempted_at = ?
            WHERE url = ?
        """, (f"worker-{worker_id}", now, row["url"]))
        conn.commit()

        return dict(row)
    except Exception:
        conn.rollback()
        raise


def mark_result(url: str, status: str, error: str | None = None,
                permanent: bool = False, duration_ms: int | None = None,
                task_id: str | None = None) -> None:
    """Update a job's apply status in the database."""
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?
            WHERE url = ?
        """, (now, duration_ms, task_id, url))
    else:
        attempts = 99 if permanent else "COALESCE(apply_attempts, 0) + 1"
        conn.execute(f"""
            UPDATE jobs SET apply_status = ?, apply_error = ?,
                           apply_attempts = {attempts}, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?
            WHERE url = ?
        """, (status, error or "unknown", duration_ms, task_id, url))
    conn.commit()


def release_lock(url: str) -> None:
    """Release the in_progress lock without changing status."""
    conn = get_connection()
    conn.execute(
        "UPDATE jobs SET apply_status = NULL, agent_id = NULL WHERE url = ? AND apply_status = 'in_progress'",
        (url,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Utility modes (--gen, --mark-applied, --mark-failed, --reset-failed)
# ---------------------------------------------------------------------------

def gen_prompt(target_url: str, min_score: int = 7,
               model: str = "sonnet", worker_id: int = 0) -> tuple[Path, str] | None:
    """Generate a prompt file and the Claude CLI command for manual debugging.

    Returns:
        (path to the prompt file, command to run it), or None if no job found.
    """
    job = acquire_job(target_url=target_url, min_score=min_score, worker_id=worker_id)
    if not job:
        return None
    try:
        config.ensure_dirs()
        prompt = prompt_mod.build_prompt(job, _prepare_documents(job, worker_id))
    finally:
        # Release the lock so the job stays available
        release_lock(job["url"])

    # Write prompt file
    site_slug = (job.get("site") or "unknown")[:20].replace(" ", "_")
    title_slug = re.sub(r"[^\w-]+", "_", job["title"][:30])
    prompt_file = config.LOG_DIR / f"prompt_{site_slug}_{title_slug}.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    # Write MCP config for reference
    mcp_path = config.APP_DIR / f".mcp-apply-{worker_id}.json"
    mcp_path.write_text(json.dumps(_make_mcp_config(BASE_CDP_PORT + worker_id)), encoding="utf-8")

    command = f"{shlex.join(_claude_command(model, mcp_path))} < {shlex.quote(str(prompt_file))}"
    return prompt_file, command


def mark_job(url: str, status: str, reason: str | None = None) -> None:
    """Manually mark a job's apply status in the database.

    Args:
        url: Job URL to mark.
        status: Either 'applied' or 'failed'.
        reason: Failure reason (only for status='failed').
    """
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL
            WHERE url = ?
        """, (now, url))
    else:
        conn.execute("""
            UPDATE jobs SET apply_status = 'failed', apply_error = ?,
                           apply_attempts = 99, agent_id = NULL
            WHERE url = ?
        """, (reason or "manual", url))
    conn.commit()


def reset_parked() -> None:
    """Put dry-run and "do this later" jobs back in the queue."""
    conn = get_connection()
    conn.execute("UPDATE jobs SET apply_status = NULL WHERE apply_status IN (?, ?)", PARKED)
    conn.commit()


def park(url: str, status: str) -> None:
    """Set a job aside for the rest of this run without counting it as applied."""
    conn = get_connection()
    conn.execute("UPDATE jobs SET apply_status = ?, agent_id = NULL WHERE url = ?", (status, url))
    conn.commit()


def reset_failed() -> int:
    """Reset all failed jobs so they can be retried.

    Returns:
        Number of jobs reset.
    """
    conn = get_connection()
    cursor = conn.execute("""
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                       apply_attempts = 0, agent_id = NULL
        WHERE apply_status = 'failed'
          OR (apply_status IS NOT NULL AND apply_status != 'applied'
              AND apply_status != 'in_progress')
    """)
    conn.commit()
    return cursor.rowcount


# ---------------------------------------------------------------------------
# Per-job execution
# ---------------------------------------------------------------------------

_LEARNING_KINDS = {RESUME: learning.RESUME, COVER_LETTER: learning.COVER_LETTER}


def learn_from(job: dict, docs: ApplicationDocuments, submitted: bool) -> None:
    """Remember the person's version of each document for later applications.

    An edited document is remembered as soon as it is uploaded, an unedited one only
    when it is submitted. Problems here never affect the application itself.
    """
    from applypilot.apply.documents import read_text
    try:
        for kind, path in docs.files.items():
            final = read_text(path)
            if submitted or learning.find_changes(docs.drafts[kind], final):
                learning.remember(get_connection(), job, _LEARNING_KINDS[kind], docs.drafts[kind], final)
    except Exception:
        logger.warning("Could not learn from the documents for %s", job["title"][:40], exc_info=True)


def refresh_documents(job: dict) -> None:
    """Rewrite documents that were made before the person's latest edits on other jobs.

    Documents are usually written in one batch, so without this the edits on the first
    application wouldn't reach the rest. Documents the person already changed are left
    alone, and if rewriting fails the existing document is used.
    """
    from applypilot.scoring.cover_letter import generate_cover_letter
    from applypilot.scoring.tailor import tailor_resume

    conn = get_connection()
    profile = config.load_profile()
    full_name = profile["personal"]["full_name"]
    for kind, path_column, time_column in (
        (RESUME, "tailored_resume_path", "tailored_at"),
        (COVER_LETTER, "cover_letter_path", "cover_letter_at"),
    ):
        lesson = _LEARNING_KINDS[kind]
        if not job.get(path_column) or not learning.has_newer_edits(conn, job, lesson, job.get(time_column)):
            continue
        draft = Path(job[path_column]).with_suffix(".txt")
        if not draft.exists() or has_edits(job, full_name, kind, draft):
            continue
        try:
            resume_text = config.RESUME_PATH.read_text(encoding="utf-8")
            learned = learning.guidance(conn, job, lesson)
            if kind == RESUME:
                text, report = tailor_resume(resume_text, job, profile, learned=learned)
                if not report["status"].startswith("approved"):
                    raise ValueError(report["status"])
            else:
                text = generate_cover_letter(resume_text, job, profile, learned=learned)
                if not text.strip():
                    raise ValueError("empty letter")
        except Exception as e:
            logger.warning("Could not update the %s with your latest edits: %s", lesson.replace("_", " "), e)
            continue
        draft.write_text(text, encoding="utf-8")
        draft.with_suffix(".pdf").unlink(missing_ok=True)  # made from the old text
        conn.execute(
            f"UPDATE jobs SET {time_column} = ? WHERE url = ?",
            (datetime.now(timezone.utc).isoformat(), job["url"]),
        )
        conn.commit()


def _prepare_documents(job: dict, worker_id: int) -> ApplicationDocuments:
    """Create the job's Word files and the copies to upload.

    The copies sit in the agent's working folder, because the Playwright MCP server
    only uploads files from there.
    """
    worker_dir = reset_worker_dir(worker_id)
    full_name = config.load_profile()["personal"]["full_name"]
    docs = ApplicationDocuments(job, full_name, worker_dir / "upload")
    docs.prepare_uploads()
    return docs


def parse_checks(output: str) -> list[str]:
    """Answers the agent wants the person to double-check."""
    checks = [m.strip() for m in re.findall(r"^[\s*`-]*CHECK:\s*(.+)$", output, re.MULTILINE)]
    return list(dict.fromkeys(checks))[:30]


def run_job(job: dict, port: int, agent_prompt: str, worker_id: int = 0,
            model: str = "sonnet") -> tuple[str, int, list[str]]:
    """Run one Claude Code session on an application.

    Returns:
        Tuple of (status_string, duration_ms, answers_to_check). Status is one of:
        'ready_to_submit', 'captcha', 'login_issue', 'needs_human:reason', 'applied',
        'expired', 'failed:reason', or 'skipped'.
    """
    # Write per-worker MCP config
    mcp_config_path = config.APP_DIR / f".mcp-apply-{worker_id}.json"
    mcp_config_path.write_text(json.dumps(_make_mcp_config(port)), encoding="utf-8")

    cmd = _claude_command(model, mcp_config_path)

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)

    worker_dir = config.APPLY_WORKER_DIR / f"worker-{worker_id}"

    update_state(worker_id, status="applying", job_title=job["title"],
                 company=job.get("site", ""), score=job.get("fit_score", 0),
                 start_time=time.time(), actions=0, last_action="starting")
    add_event(f"[W{worker_id}] Starting: {job['title'][:40]} @ {job.get('site', '')}")

    worker_log = config.LOG_DIR / f"worker-{worker_id}.log"
    ts_header = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_header = (
        f"\n{'=' * 60}\n"
        f"[{ts_header}] {job['title']} @ {job.get('site', '')}\n"
        f"URL: {job.get('application_url') or job['url']}\n"
        f"Score: {job.get('fit_score', 'N/A')}/10\n"
        f"{'=' * 60}\n"
    )

    start = time.time()
    stats: dict = {}
    proc = None

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(worker_dir),
        )
        with _claude_lock:
            _claude_procs[worker_id] = proc

        proc.stdin.write(agent_prompt)
        proc.stdin.close()

        text_parts: list[str] = []
        with open(worker_log, "a", encoding="utf-8") as lf:
            lf.write(log_header)

            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    msg_type = msg.get("type")
                    if msg_type == "assistant":
                        for block in msg.get("message", {}).get("content", []):
                            bt = block.get("type")
                            if bt == "text":
                                text_parts.append(block["text"])
                                lf.write(block["text"] + "\n")
                            elif bt == "tool_use":
                                name = (
                                    block.get("name", "")
                                    .replace("mcp__playwright__", "")
                                    .replace("mcp__gmail__", "gmail:")
                                )
                                inp = block.get("input", {})
                                if "url" in inp:
                                    desc = f"{name} {inp['url'][:60]}"
                                elif "ref" in inp:
                                    desc = f"{name} {inp.get('element', inp.get('text', ''))}"[:50]
                                elif "fields" in inp:
                                    desc = f"{name} ({len(inp['fields'])} fields)"
                                elif "paths" in inp:
                                    desc = f"{name} upload"
                                else:
                                    desc = name

                                lf.write(f"  >> {desc}\n")
                                ws = get_state(worker_id)
                                cur_actions = ws.actions if ws else 0
                                update_state(worker_id,
                                             actions=cur_actions + 1,
                                             last_action=desc[:35])
                    elif msg_type == "result":
                        stats = {
                            "input_tokens": msg.get("usage", {}).get("input_tokens", 0),
                            "output_tokens": msg.get("usage", {}).get("output_tokens", 0),
                            "cache_read": msg.get("usage", {}).get("cache_read_input_tokens", 0),
                            "cache_create": msg.get("usage", {}).get("cache_creation_input_tokens", 0),
                            "cost_usd": msg.get("total_cost_usd", 0),
                            "turns": msg.get("num_turns", 0),
                        }
                        text_parts.append(msg.get("result", ""))
                except json.JSONDecodeError:
                    text_parts.append(line)
                    lf.write(line + "\n")

        proc.wait(timeout=300)
        returncode = proc.returncode
        proc = None

        if returncode and returncode < 0:
            return "skipped", int((time.time() - start) * 1000), []

        output = "\n".join(text_parts)
        elapsed = int(time.time() - start)
        duration_ms = int((time.time() - start) * 1000)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_log = config.LOG_DIR / f"claude_{ts}_w{worker_id}_{job.get('site', 'unknown')[:20]}.txt"
        job_log.write_text(output, encoding="utf-8")

        if stats:
            cost = stats.get("cost_usd", 0)
            ws = get_state(worker_id)
            prev_cost = ws.total_cost if ws else 0.0
            update_state(worker_id, total_cost=prev_cost + cost)

        def _clean_reason(s: str) -> str:
            return re.sub(r'[*`"]+$', '', s).strip()

        checks = parse_checks(output)

        for result_status in ["READY_TO_SUBMIT", "NEEDS_HUMAN"]:
            match = re.search(rf"RESULT:{result_status}(?::([^\n]*))?", output)
            if match:
                result = result_status.lower()
                if result == "needs_human":
                    result += f":{_clean_reason(match.group(1) or '') or 'something needs your attention'}"
                add_event(f"[W{worker_id}] {result_status} ({elapsed}s): {job['title'][:30]}")
                update_state(worker_id, status="waiting", last_action="waiting for you")
                return result, duration_ms, checks

        for result_status in ["APPLIED", "EXPIRED", "CAPTCHA", "LOGIN_ISSUE"]:
            if f"RESULT:{result_status}" in output:
                add_event(f"[W{worker_id}] {result_status} ({elapsed}s): {job['title'][:30]}")
                update_state(worker_id, status=result_status.lower(),
                             last_action=f"{result_status} ({elapsed}s)")
                return result_status.lower(), duration_ms, checks

        if "RESULT:FAILED" in output:
            for out_line in output.split("\n"):
                if "RESULT:FAILED" in out_line:
                    reason = (
                        out_line.split("RESULT:FAILED:")[-1].strip()
                        if ":" in out_line[out_line.index("FAILED") + 6:]
                        else "unknown"
                    )
                    reason = _clean_reason(reason)
                    PROMOTE_TO_STATUS = {"captcha", "expired", "login_issue"}
                    if reason in PROMOTE_TO_STATUS:
                        add_event(f"[W{worker_id}] {reason.upper()} ({elapsed}s): {job['title'][:30]}")
                        update_state(worker_id, status=reason,
                                     last_action=f"{reason.upper()} ({elapsed}s)")
                        return reason, duration_ms, checks
                    add_event(f"[W{worker_id}] FAILED ({elapsed}s): {reason[:30]}")
                    update_state(worker_id, status="failed",
                                 last_action=f"FAILED: {reason[:25]}")
                    return f"failed:{reason}", duration_ms, checks
            return "failed:unknown", duration_ms, checks

        add_event(f"[W{worker_id}] NO RESULT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"no result ({elapsed}s)")
        return "failed:no_result_line", duration_ms, checks

    except subprocess.TimeoutExpired:
        duration_ms = int((time.time() - start) * 1000)
        elapsed = int(time.time() - start)
        add_event(f"[W{worker_id}] TIMEOUT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"TIMEOUT ({elapsed}s)")
        return "failed:timeout", duration_ms, []
    except Exception as e:
        duration_ms = int((time.time() - start) * 1000)
        add_event(f"[W{worker_id}] ERROR: {str(e)[:40]}")
        update_state(worker_id, status="failed", last_action=f"ERROR: {str(e)[:25]}")
        return f"failed:{str(e)[:100]}", duration_ms, []
    finally:
        with _claude_lock:
            _claude_procs.pop(worker_id, None)
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc.pid)


# ---------------------------------------------------------------------------
# Permanent failure classification
# ---------------------------------------------------------------------------

PERMANENT_FAILURES: set[str] = {
    "expired", "captcha", "login_issue",
    "not_eligible_location", "not_eligible_salary",
    "already_applied", "account_required",
    "not_a_job_application", "unsafe_permissions",
    "unsafe_verification", "sso_required",
    "site_blocked", "cloudflare_blocked", "blocked_by_cloudflare",
}

PERMANENT_PREFIXES: tuple[str, ...] = ("site_blocked", "cloudflare", "blocked_by")


def _is_permanent_failure(result: str) -> bool:
    """Determine if a failure should never be retried."""
    reason = result.split(":", 1)[-1] if ":" in result else result
    return (
        result in PERMANENT_FAILURES
        or reason in PERMANENT_FAILURES
        or any(reason.startswith(p) for p in PERMANENT_PREFIXES)
    )


# ---------------------------------------------------------------------------
# Hand-over to the person
# ---------------------------------------------------------------------------

def _handover_text(result: str) -> tuple[str, str] | None:
    """(headline, instructions) if this result needs the person, otherwise None."""
    if result.startswith("needs_human:"):
        return "Your help is needed", result.split(":", 1)[1]
    if result == "failed:stuck":
        return "Your help is needed", "The assistant got stuck on this page."
    return HANDOVER.get(result)


def _ask_person(job: dict, headline: str, detail: str, checks: list[str],
                docs: ApplicationDocuments, guard_off: bool) -> str:
    """Notify the person and wait for their choice."""
    notify(f"ApplyPilot: {headline}", f"{job['title']} ({job.get('site') or 'unknown site'})")
    with _review_lock:
        if _stop_event.is_set():
            return review.LATER
        if _bridge:
            return review.ask_in_window(_bridge, job, f"{headline}. {detail}", checks, docs, guard_off)
        _reviewing.set()
        if _live:
            _live.stop()
        try:
            return review.ask(Console(), job, f"{headline}. {detail}", checks, docs, guard_off)
        finally:
            _reviewing.clear()
            if _live and not _stop_event.is_set():
                _live.start()


def _stop_from_window() -> None:
    """Stop the run: the agent's process ends now, and the worker loop cleans up."""
    _stop_event.set()
    with _claude_lock:
        for proc in list(_claude_procs.values()):
            if proc.poll() is None:
                _kill_process_tree(proc.pid)


def finish_with_person(job: dict, result: str, checks: list[str], docs: ApplicationDocuments,
                       port: int, worker_id: int, model: str) -> str:
    """Let the person review, fix, re-upload and submit, for as long as they need.

    Returns:
        'submitted', 'later', 'skip', 'quit', or the agent's result if it doesn't need a person.
    """
    while True:
        handover = _handover_text(result)
        if handover is None:
            return result
        guard_off = guard.set_locked(port, False)
        update_state(worker_id, status="waiting", last_action="waiting for you")
        if _stop_event.is_set():
            return review.LATER
        choice = _ask_person(job, *handover, checks, docs, guard_off)
        if choice not in (review.CONTINUE, review.REUPLOAD):
            return choice

        # The agent must not get the window back while Submit still works
        if not guard.set_locked(port, True):
            result = "needs_human:ApplyPilot can't reach the Chrome window, so it can't carry on. Finish it yourself."
            continue
        try:
            # Carrying on also picks up edits the person saved in the meantime
            reupload = choice == review.REUPLOAD or bool(docs.changed())
            if reupload:
                docs.prepare_uploads()
            followup = prompt_mod.build_followup_prompt(
                job, docs, reupload=reupload, carry_on=choice == review.CONTINUE,
            )
        except Exception as e:
            logger.debug("Could not read the documents", exc_info=True)
            result = f"needs_human:Couldn't read your documents ({type(e).__name__}). Close them in Word and try again."
            continue
        result, _, new_checks = run_job(job, port, followup, worker_id=worker_id, model=model)
        checks = list(dict.fromkeys(checks + new_checks))
        if result == "ready_to_submit":
            docs.mark_handed_over()
            if reupload:
                learn_from(job, docs, submitted=False)
        elif _handover_text(result) is None and result != "expired":
            result = f"needs_human:That didn't work ({result.split(':', 1)[-1]}). Try again, or finish it yourself."


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------

def worker_loop(worker_id: int = 0, limit: int = 1,
                target_url: str | None = None,
                min_score: int = 7, headless: bool = False,
                model: str = "sonnet", dry_run: bool = False) -> tuple[int, int]:
    """Run jobs sequentially until limit is reached or queue is empty.

    Args:
        worker_id: Numeric worker identifier.
        limit: Max jobs to process (0 = continuous).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome headless.
        model: Claude model name.
        dry_run: Fill in forms, then move on without waiting for the person.

    Returns:
        Tuple of (applied_count, failed_count).
    """
    applied = 0
    failed = 0
    continuous = limit == 0
    jobs_done = 0
    empty_polls = 0
    port = BASE_CDP_PORT + worker_id

    while not _stop_event.is_set():
        if not continuous and jobs_done >= limit:
            break

        update_state(worker_id, status="idle", job_title="", company="",
                     last_action="waiting for job", actions=0)

        job = acquire_job(target_url=target_url, min_score=min_score,
                          worker_id=worker_id)
        if not job:
            if not continuous:
                add_event(f"[W{worker_id}] Queue empty")
                update_state(worker_id, status="done", last_action="queue empty")
                break
            empty_polls += 1
            update_state(worker_id, status="idle",
                         last_action=f"polling ({empty_polls})")
            if empty_polls == 1:
                add_event(f"[W{worker_id}] Queue empty, polling every {POLL_INTERVAL}s...")
            # Use Event.wait for interruptible sleep
            if _stop_event.wait(timeout=POLL_INTERVAL):
                break  # Stop was requested during wait
            continue

        empty_polls = 0

        chrome_proc = None
        try:
            add_event(f"[W{worker_id}] Launching Chrome...")
            chrome_proc = launch_chrome(worker_id, port=port, headless=headless)

            update_state(worker_id, status="applying", job_title=job["title"], company=job.get("site", ""),
                         score=job.get("fit_score", 0), last_action="preparing documents")
            refresh_documents(job)
            docs = _prepare_documents(job, worker_id)
            result, duration_ms, checks = run_job(
                job, port, prompt_mod.build_prompt(job, docs, dry_run=dry_run),
                worker_id=worker_id, model=model,
            )
            if not dry_run:
                docs.mark_handed_over()
                result = finish_with_person(job, result, checks, docs, port, worker_id, model)

            if _stop_event.is_set() and result not in (review.SUBMITTED, review.SKIP):
                break  # stopped from the window: the job goes back in the queue
            if result == "skipped":
                release_lock(job["url"])
                add_event(f"[W{worker_id}] Skipped: {job['title'][:30]}")
                continue
            elif dry_run:
                park(job["url"], "dry_run")
                add_event(f"[W{worker_id}] Dry run: {result} - {job['title'][:30]}")
            elif result in (review.LATER, review.QUIT):
                park(job["url"], "later")
                if result == review.QUIT:
                    _stop_event.set()
            elif result == review.SKIP:
                mark_result(job["url"], "failed", "skipped by you", permanent=True, duration_ms=duration_ms)
            elif result == review.SUBMITTED:
                mark_result(job["url"], "applied", duration_ms=duration_ms)
                applied += 1
                learn_from(job, docs, submitted=True)
                update_state(worker_id, jobs_applied=applied,
                             jobs_done=applied + failed)
            else:
                reason = result.split(":", 1)[-1] if ":" in result else result
                mark_result(job["url"], "failed", reason,
                            permanent=_is_permanent_failure(result),
                            duration_ms=duration_ms)
                failed += 1
                update_state(worker_id, jobs_failed=failed,
                             jobs_done=applied + failed)

        except KeyboardInterrupt:
            release_lock(job["url"])
            if _stop_event.is_set():
                break
            add_event(f"[W{worker_id}] Job skipped (Ctrl+C)")
            continue
        except Exception as e:
            logger.exception("Worker %d launcher error", worker_id)
            add_event(f"[W{worker_id}] Launcher error: {str(e)[:40]}")
            release_lock(job["url"])
            failed += 1
            update_state(worker_id, jobs_failed=failed)
        finally:
            if chrome_proc:
                cleanup_worker(worker_id, chrome_proc)
            release_lock(job["url"])  # only does something if the run was cut short

        jobs_done += 1
        if target_url:
            break

    update_state(worker_id, status="done", last_action="finished")
    return applied, failed


# ---------------------------------------------------------------------------
# Main entry point (called from cli.py)
# ---------------------------------------------------------------------------

def main(limit: int = 1, target_url: str | None = None,
         min_score: int = 7, headless: bool = False, model: str = "sonnet",
         dry_run: bool = False, continuous: bool = False,
         poll_interval: int = 60, workers: int = 1, window: bool = False) -> None:
    """Launch the apply pipeline.

    Args:
        limit: Max jobs to apply to (0 or with continuous=True means run forever).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome in headless mode.
        model: Claude model name.
        dry_run: Fill in forms, then move on without waiting for the person.
        continuous: Run forever, polling for new jobs.
        poll_interval: Seconds between DB polls when queue is empty.
        workers: Number of parallel workers (default 1).
        window: Talk to the ApplyPilot window instead of the terminal.
    """
    global POLL_INTERVAL, _live, _bridge
    POLL_INTERVAL = poll_interval
    _stop_event.clear()

    config.ensure_dirs()
    console = Console()

    if continuous:
        effective_limit = 0
        mode_label = "continuous"
    else:
        effective_limit = limit
        mode_label = f"{limit} jobs"

    # Initialize dashboard for all workers
    for i in range(workers):
        init_worker(i)

    worker_label = f"{workers} worker{'s' if workers > 1 else ''}"
    console.print(f"Launching apply pipeline ({mode_label}, {worker_label}, poll every {POLL_INTERVAL}s)...")
    console.print("[dim]Ctrl+C = skip current job(s) | Ctrl+C x2 = stop[/dim]")

    # Double Ctrl+C handler
    _ctrl_c_count = 0

    def _sigint_handler(sig, frame):
        nonlocal _ctrl_c_count
        if _reviewing.is_set() and _ctrl_c_count == 0:
            console.print("\n[yellow]Type a letter from the menu, or q to quit.[/yellow]")
            return
        _ctrl_c_count += 1
        if _ctrl_c_count == 1:
            console.print("\n[yellow]Skipping current job(s)... (Ctrl+C again to STOP)[/yellow]")
            # Kill all active Claude processes to skip current jobs
            with _claude_lock:
                for wid, cproc in list(_claude_procs.items()):
                    if cproc.poll() is None:
                        _kill_process_tree(cproc.pid)
        else:
            console.print("\n[red bold]STOPPING[/red bold]")
            _stop_event.set()
            with _claude_lock:
                for wid, cproc in list(_claude_procs.items()):
                    if cproc.poll() is None:
                        _kill_process_tree(cproc.pid)
            kill_all_chrome()
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sigint_handler)

    if window:
        _bridge = Bridge(_stop_from_window)
        dashboard.on_event = lambda text: _bridge.send("event", text=re.sub(r"^\[W\d+\] ", "", text))
        # Rich writes the live table to a hidden console, so only messages reach the window
        console = Console(file=io.StringIO())

    try:
        with Live(render_full(), console=console, refresh_per_second=2) as live:
            _live = live
            # Daemon thread for display refresh only (no business logic)
            _dashboard_running = True

            def _refresh():
                while _dashboard_running:
                    live.update(render_full())
                    time.sleep(0.5)

            refresh_thread = threading.Thread(target=_refresh, daemon=True)
            refresh_thread.start()

            if workers == 1:
                # Single worker — run directly in main thread
                total_applied, total_failed = worker_loop(
                    worker_id=0,
                    limit=effective_limit,
                    target_url=target_url,
                    min_score=min_score,
                    headless=headless,
                    model=model,
                    dry_run=dry_run,
                )
            else:
                # Multi-worker — distribute limit across workers
                if effective_limit:
                    base = effective_limit // workers
                    extra = effective_limit % workers
                    limits = [base + (1 if i < extra else 0)
                              for i in range(workers)]
                else:
                    limits = [0] * workers  # continuous mode

                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="apply-worker") as executor:
                    futures = {
                        executor.submit(
                            worker_loop,
                            worker_id=i,
                            limit=limits[i],
                            target_url=target_url,
                            min_score=min_score,
                            headless=headless,
                            model=model,
                            dry_run=dry_run,
                        ): i
                        for i in range(workers)
                    }

                    results: list[tuple[int, int]] = []
                    for future in as_completed(futures):
                        wid = futures[future]
                        try:
                            results.append(future.result())
                        except Exception:
                            logger.exception("Worker %d crashed", wid)
                            results.append((0, 0))

                total_applied = sum(r[0] for r in results)
                total_failed = sum(r[1] for r in results)

            _dashboard_running = False
            refresh_thread.join(timeout=2)
            live.update(render_full())

        totals = get_totals()
        console.print(
            f"\n[bold]Done: {total_applied} applied, {total_failed} failed "
            f"(${totals['cost']:.3f})[/bold]"
        )
        console.print(f"Logs: {config.LOG_DIR}")

    except KeyboardInterrupt:
        pass
    finally:
        _stop_event.set()
        kill_all_chrome()
        _live = None
        reset_parked()
