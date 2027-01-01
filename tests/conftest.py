import pytest

from applypilot import config, database
from applypilot.apply import launcher


@pytest.fixture
def conn(tmp_path, monkeypatch):
    """A temporary database with one job ready to apply to."""
    for name in ("APP_DIR", "LOG_DIR", "APPLY_WORKER_DIR", "DOCUMENTS_DIR"):
        monkeypatch.setattr(config, name, tmp_path / name)
        (tmp_path / name).mkdir()
    db = database.init_db(tmp_path / "test.db")
    monkeypatch.setattr(launcher, "get_connection", lambda: db)
    (tmp_path / "r.txt").write_text("Sam Sample\nClerk\n\nSUMMARY\nReliable.\n\nEXPERIENCE\nClerk at Co\n- Filed things")
    (tmp_path / "r_CL.txt").write_text("Dear team,\n\nHello.\n\nSam")
    db.execute(
        "INSERT INTO jobs (url, title, site, fit_score, tailored_resume_path, cover_letter_path) "
        "VALUES (?, 'Clerk', 'Co', 9, ?, ?)",
        ("https://jobs.example/1", str(tmp_path / "r.txt"), str(tmp_path / "r_CL.txt")),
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
