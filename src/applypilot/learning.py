"""Learn from the documents the person edits and submits.

When a document is uploaded after an edit, or an application is submitted, its final
text is saved together with what the person changed in the AI's draft. New resumes and
cover letters then start from the approved versions for similar jobs, and follow the
preferences behind earlier changes. Everything stays in the local database, but like the
rest of the resume it is sent to the AI provider when a document is written.
"""

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from difflib import SequenceMatcher
from math import log1p, sqrt

from applypilot import config
from applypilot.scoring.sections import split_sections
from applypilot.scoring.validator import sanitize_text

RESUME = "resume"
COVER_LETTER = "cover_letter"

SIMILAR = 0.2  # score from which an earlier job counts as a similar role
MAX_SIMILAR = 2
MAX_CHANGED = 5
MAX_DOCUMENT_CHARS = 5000
MAX_CHANGE_CHARS = 1500

# Words that say nothing about what a job is
_TITLE_NOISE = {
    "senior", "sr", "junior", "jr", "lead", "staff", "principal", "i", "ii", "iii", "iv", "remote", "hybrid",
    "onsite", "full", "part", "time", "contract", "temporary", "the", "of", "and", "for", "a", "to", "in",
}
_COMMON = {
    "the", "and", "for", "with", "you", "your", "our", "are", "will", "this", "that", "from", "have", "has",
    "not", "but", "all", "any", "can", "who", "their", "they", "was", "were", "been", "its", "into", "out",
    "about", "more", "other", "than", "also", "may", "must", "such", "each", "per", "via", "use", "using",
    "able", "we", "us", "job", "role", "work", "working", "team", "teams", "experience", "skills", "skill",
    "ability", "strong", "excellent", "knowledge", "required", "requirements", "preferred", "qualifications",
    "responsibilities", "including", "include", "years", "year", "company", "candidate", "candidates",
    "position", "benefits", "salary", "pay", "equal", "opportunity", "employer", "employment", "applicants",
    "apply", "please", "etc", "new", "help", "support", "across", "within", "well", "good", "great",
    "environment", "high", "degree",
}


@dataclass
class Guidance:
    """What earlier applications say about how to write a new document."""

    prompt: str = ""        # block for the writing prompt, empty if nothing was learned
    approved: str = ""      # approved document for the most similar role, if there is one
    own_text: str = ""      # lines the person wrote themselves: these count as facts
    header: list[str] = field(default_factory=list)  # name and contact lines the person changed


def _lines(text: str) -> list[str]:
    """Lines without the differences that Word makes on its own (quotes, dashes, spacing)."""
    out = []
    for raw in sanitize_text(text).replace("\u00a0", " ").replace("\u2022", "-").replace("\u2026", "...").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if line:
            out.append(line)
    return out


def find_changes(draft: str, final: str) -> list[dict[str, list[str]]]:
    """What the person removed and wrote, as [{"removed": [...], "wrote": [...]}]."""
    before, after = _lines(draft), _lines(final)
    return [
        {"removed": before[a1:a2], "wrote": after[b1:b2]}
        for op, a1, a2, b1, b2 in SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
        if op != "equal"
    ]


def remember(conn: sqlite3.Connection, job: dict, kind: str, draft: str, final: str) -> list[dict]:
    """Save the approved version of a document. Returns the changes the person made."""
    changes = find_changes(draft, final)
    conn.execute(
        "INSERT OR REPLACE INTO learned_documents (url, kind, title, description, final_text, changes, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (job["url"], kind, job.get("title") or "", (job.get("full_description") or "")[:6000],
         "\n".join(_lines(final)), json.dumps(changes), datetime.now(UTC).isoformat()),
    )
    conn.commit()
    return changes


def forget(conn: sqlite3.Connection, url: str) -> int:
    """Delete what was learned from one job. Returns the number of documents removed."""
    count = conn.execute("DELETE FROM learned_documents WHERE url = ?", (url,)).rowcount
    conn.commit()
    return count


def learned(conn: sqlite3.Connection, kind: str | None = None) -> list[dict]:
    """Everything learned, newest first."""
    rows = conn.execute(
        "SELECT * FROM learned_documents WHERE ? IS NULL OR kind = ? ORDER BY updated_at DESC", (kind, kind)
    ).fetchall()
    return [{**dict(row), "changes": json.loads(row["changes"])} for row in rows]


def has_newer_edits(conn: sqlite3.Connection, job: dict, kind: str, written_at: str | None) -> bool:
    """True if the person edited another job's document after this one was written."""
    return any(
        row["changes"] and row["url"] != job["url"] and row["updated_at"] > (written_at or "")
        for row in learned(conn, kind)
    )


def _words(text: str, ignore: set[str]) -> list[str]:
    words = re.findall(r"[a-z][a-z0-9+#]*", text.lower())
    return [w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w for w in words if w not in ignore]


def similarity(job: dict, other: dict) -> float:
    """How alike two jobs are, from 0 to 1, by title and description."""
    a, b = (set(_words(j.get("title") or "", _TITLE_NOISE)) for j in (job, other))
    title = len(a & b) / len(a | b) if a and b else 0.0
    x = Counter(w for w in _words(job.get("full_description") or "", _COMMON) if len(w) > 2)
    y = Counter(w for w in _words(other.get("full_description") or other.get("description") or "", _COMMON) if len(w) > 2)
    dot = sum(log1p(x[w]) * log1p(y[w]) for w in x.keys() & y.keys())
    norm = sqrt(sum(log1p(n) ** 2 for n in x.values()) * sum(log1p(n) ** 2 for n in y.values()))
    return 0.55 * title + 0.45 * (dot / norm if norm else 0.0)


def _is_contact(line: str) -> bool:
    return "@" in line or "|" in line or "linkedin" in line.lower() or sum(c.isdigit() for c in line) >= 7


def _edited_header(rows: list[dict]) -> list[str]:
    """Name and contact lines from the newest resume where the person changed them."""
    for row in rows:
        header, _ = split_sections(row["final_text"])
        if not header:
            continue
        wrote = {line for change in row["changes"] for line in change["wrote"]}
        details = header[:1] + [line for line in header[1:] if _is_contact(line)]
        if len(details) > 1 and wrote & set(details):
            # Details entered in the profile since then win
            profile = config.PROFILE_PATH
            edited = datetime.fromisoformat(row["updated_at"]).timestamp()
            return [] if profile.exists() and profile.stat().st_mtime > edited else details
    return []


def _format_changes(row: dict) -> str:
    out = [f'For "{row["title"]}":']
    for change in row["changes"]:
        out += [f"  REMOVED: {line}" for line in change["removed"]]
        out += [f"  WROTE: {line}" for line in change["wrote"]]
        out.append("")
    return "\n".join(out)[:MAX_CHANGE_CHARS].rstrip()


def guidance(conn: sqlite3.Connection, job: dict, kind: str) -> Guidance:
    """Collect what earlier applications teach about writing this document."""
    everything = [row for row in learned(conn) if row["url"] != job["url"]]
    rows = [row for row in everything if row["kind"] == kind]
    if not rows:
        return Guidance()

    # Most similar first. Between equally similar jobs, an edited document wins, then the newest.
    scored = [(similarity(job, row), row) for row in rows]
    similar = [row for score, row in sorted(
        scored, key=lambda s: (round(s[0], 1), bool(s[1]["changes"]), s[1]["updated_at"]), reverse=True,
    ) if score >= SIMILAR][:MAX_SIMILAR]
    # Changes for similar roles matter most, then the newest ones
    changed = [row for row in similar if row["changes"]]
    changed += [row for row in rows if row["changes"] and row not in changed]
    changed = changed[:MAX_CHANGED]
    if not similar and not changed:
        return Guidance()

    name = kind.replace("_", " ")
    parts = [
        f"## WHAT THIS CANDIDATE WANTS (learned from {name}s they edited and approved)",
        "This section overrides the structure, style, length and wording rules above. It does not override the output format.",
    ]
    if similar:
        parts.append(
            f"Start from the FIRST approved {name} below. Keep its structure, wording, emphasis and what it leaves out, "
            "and change only what this job calls for."
        )
        parts += [
            f'### APPROVED {name.upper()} FOR A SIMILAR JOB: "{row["title"]}"\n{row["final_text"][:MAX_DOCUMENT_CHARS]}'
            for row in similar
        ]
    if changed:
        parts.append(
            "### CHANGES THE CANDIDATE MADE TO EARLIER DRAFTS\n"
            "Work out the preference behind each change and follow it here. Never bring back something they removed for a "
            "similar job. If two changes conflict, follow the one listed first.\n\n"
            + "\n\n".join(_format_changes(row) for row in changed)
        )
    parts.append(
        "Lines the candidate WROTE are true, so you may use those facts. Never carry over another employer's name, "
        "product or job-specific details from an earlier application."
    )
    if kind == RESUME:
        parts.append(
            'If an approved resume has sections that the JSON has no field for, add "extra_sections": '
            '[{"heading":"CERTIFICATIONS","lines":["- line"]}]. Leave "projects" or "skills" empty if the first '
            "approved resume has no such section."
        )
    own = [line for row in everything for change in row["changes"] for line in change["wrote"]]
    return Guidance(
        prompt="\n\n" + "\n\n".join(parts),
        approved=similar[0]["final_text"] if similar else "",
        own_text="\n".join(dict.fromkeys(own))[:6000],
        header=_edited_header(rows) if kind == RESUME else [],
    )
