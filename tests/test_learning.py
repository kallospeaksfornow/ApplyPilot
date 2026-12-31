"""Edits the person makes on one application must shape the next ones."""

import json

import pytest
from docx import Document

from applypilot import config, learning
from applypilot.apply import documents, launcher
from applypilot.scoring import cover_letter, tailor
from applypilot.scoring.pdf import build_html, build_letter_html, parse_resume
from applypilot.scoring.validator import validate_cover_letter, validate_json_fields

OFFICE = (
    "Manage calendars, travel, vendor invoices and office supplies. Coordinate meetings, front desk reception "
    "and filing. Support executives with scheduling and expense reports in Excel."
)
NURSE = "Provide bedside patient care, administer medication, chart vital signs and assist physicians on the ward."

DRAFT = """Sam Sample
Office Manager
sam@example.com | 555

SUMMARY
Dynamic professional.

TECHNICAL SKILLS
Tools: Excel

EXPERIENCE
Clerk at Co
2020-2025
- Filed things

PROJECTS
Side project
- Did stuff

EDUCATION
School"""

FINAL = """Sam Sample
Office Manager
sam@example.com | 555 | samsample.example

SUMMARY
Ten years keeping offices running.

EXPERIENCE
Clerk at Co
2020-2025
- Handled QuickBooks invoicing for 40 vendors

SKILLS
Tools: Excel, QuickBooks

CERTIFICATIONS
- Notary public

EDUCATION
School"""

AI = {
    "title": "Office Coordinator", "summary": "Keeps offices running.", "skills": {"Tools": "Excel, QuickBooks"},
    "experience": [{"header": "Clerk at Co", "subtitle": "2020-2025", "bullets": ["Handled invoicing"]}],
    "projects": [], "education": "School",
}


def _job(url, title, description):
    return {"url": url, "title": title, "full_description": description, "site": "indeed", "location": "Remote"}


MANAGER = _job("https://a", "Office Manager", OFFICE)
COORDINATOR = _job("https://b", "Senior Office Coordinator", "Coordinate meetings, calendars, vendor invoices and filing.")
WARD = _job("https://c", "Registered Nurse", NURSE)


@pytest.fixture
def client(monkeypatch):
    """Stands in for the AI: records prompts and gives fixed answers."""

    class Client:
        def __init__(self):
            self.prompts = []

        def chat(self, messages, **_):
            self.prompts.append("\n".join(m["content"] for m in messages))
            if "resume quality judge" in messages[0]["content"]:
                return "VERDICT: PASS\nISSUES: none"
            if "cover letter for" in messages[0]["content"]:
                return "Dear Hiring Manager,\n\nNew letter.\n\nSam"
            return json.dumps(AI)

    fake = Client()
    monkeypatch.setattr(tailor, "get_client", lambda: fake)
    monkeypatch.setattr(cover_letter, "get_client", lambda: fake)
    return fake


def test_similarity_separates_roles():
    assert learning.similarity(COORDINATOR, MANAGER) >= learning.SIMILAR
    assert learning.similarity(WARD, MANAGER) < learning.SIMILAR


def test_word_formatting_is_not_an_edit():
    assert learning.find_changes("It's a - b\n\n- x", "It\u2019s  a \u2013 b\n\u2022 x") == []


def test_similar_job_starts_from_the_approved_version(conn):
    learning.remember(conn, MANAGER, learning.RESUME, DRAFT, FINAL)
    learned = learning.guidance(conn, COORDINATOR, learning.RESUME)
    assert learned.approved.startswith("Sam Sample")
    assert "REMOVED: Dynamic professional." in learned.prompt
    assert "WROTE: Ten years keeping offices running." in learned.prompt


def test_different_job_only_gets_the_preferences(conn):
    learning.remember(conn, MANAGER, learning.RESUME, DRAFT, FINAL)
    learned = learning.guidance(conn, WARD, learning.RESUME)
    assert learned.approved == ""
    assert "REMOVED: Dynamic professional." in learned.prompt
    assert "APPROVED RESUME FOR A SIMILAR JOB" not in learned.prompt


def test_newest_edit_wins_between_similar_jobs(conn):
    learning.remember(conn, MANAGER, learning.COVER_LETTER, "a", "old")
    learning.remember(conn, {**MANAGER, "url": "https://d"}, learning.COVER_LETTER, "a", "new")
    assert learning.guidance(conn, COORDINATOR, learning.COVER_LETTER).approved == "new"


def test_new_resume_follows_the_approved_layout(conn, client):
    learning.remember(conn, MANAGER, learning.RESUME, DRAFT, FINAL)
    learned = learning.guidance(conn, COORDINATOR, learning.RESUME)
    text, report = tailor.tailor_resume("base", COORDINATOR, config.load_profile(), learned=learned)
    assert report["status"] == "approved"
    assert "samsample.example" in text  # contact line the person added
    headings = [line for line in text.splitlines() if line.isupper()]
    assert headings == ["SUMMARY", "EXPERIENCE", "SKILLS", "CERTIFICATIONS", "EDUCATION"]
    assert "- Notary public" in text
    assert "WRITTEN BY THE CANDIDATE" in client.prompts[-1]  # the judge accepts these facts


def test_validators_accept_what_the_person_approved():
    data = {**AI, "skills": {"Tools": "Django"}, "projects": []}
    assert not validate_json_fields(data, {})["passed"]
    assert validate_json_fields(data, {}, approved=FINAL, own_text="Built it in Django")["passed"]
    letter = "Hello team,\n\nI am passionate about filing."
    assert not validate_cover_letter(letter, "strict")["passed"]
    assert validate_cover_letter(letter, "strict", approved=letter)["passed"]


def test_waiting_documents_are_rewritten_after_an_edit(conn, client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RESUME_PATH", tmp_path / "resume.txt")
    config.RESUME_PATH.write_text("base")
    row = dict(conn.execute("SELECT * FROM jobs").fetchone())
    launcher.refresh_documents(row)
    assert client.prompts == []  # nothing learned yet, so no AI calls

    learning.remember(conn, MANAGER, learning.RESUME, DRAFT, FINAL)
    learning.remember(conn, MANAGER, learning.COVER_LETTER, "Dear team,\nOld", "Dear team,\nMine")
    launcher.refresh_documents(row)
    assert "Keeps offices running." in (tmp_path / "r.txt").read_text()
    assert "New letter." in (tmp_path / "r_CL.txt").read_text()

    calls = len(client.prompts)
    launcher.refresh_documents(dict(conn.execute("SELECT * FROM jobs").fetchone()))
    assert len(client.prompts) == calls  # already up to date


def test_edited_documents_are_never_rewritten(conn, client, tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "_to_pdf", lambda *a: False)
    row = dict(conn.execute("SELECT * FROM jobs").fetchone())
    docs = documents.ApplicationDocuments(row, "Sam Sample", tmp_path / "up")
    for path in docs.files.values():
        doc = Document(str(path))
        doc.add_paragraph("Mine")
        doc.save(str(path))
    learning.remember(conn, MANAGER, learning.RESUME, DRAFT, FINAL)
    learning.remember(conn, MANAGER, learning.COVER_LETTER, "a", "b")
    launcher.refresh_documents(row)
    assert client.prompts == []


def test_learning_from_word_files(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "_to_pdf", lambda *a: False)
    row = dict(conn.execute("SELECT * FROM jobs").fetchone())
    docs = documents.ApplicationDocuments(row, "Sam Sample", tmp_path / "up")
    launcher.learn_from(row, docs, submitted=False)
    assert learning.learned(conn) == []  # unedited and not submitted
    doc = Document(str(docs.files[documents.RESUME]))
    doc.add_paragraph("Mine")
    doc.save(str(docs.files[documents.RESUME]))
    launcher.learn_from(row, docs, submitted=True)
    saved = {r["kind"]: r["changes"] for r in learning.learned(conn)}
    assert saved == {"resume": [{"removed": [], "wrote": ["Mine"]}], "cover_letter": []}
    assert learning.forget(conn, row["url"]) == 2


def test_pdf_keeps_everything():
    html = build_html(parse_resume(FINAL))
    assert all(text in html for text in ("CERTIFICATIONS", "Notary public", "SKILLS", "QuickBooks"))
    assert "Fifth" in build_letter_html("Dear team,\n\nOne\n\nTwo\n\nThree\n\nFour\n\nFifth")
