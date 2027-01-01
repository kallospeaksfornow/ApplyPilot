"""The window holds personal details, so only its own page may use it."""

import http.client
import json
import os
import threading

import pytest
import yaml
from docx import Document

from applypilot import config, ui
from applypilot.llm import LLMClient

FORM = {
    "full_name": "Sam Sample", "email": "sam@example.com", "city": "Austin", "country": "USA", "authorized": "Yes",
    "sponsorship": "No", "salary": "$55,000", "titles": "Office Manager, Clerk", "resume": "My resume",
    "locations": "Austin, TX", "remote": True, "boards": ["indeed", "unknown"], "skills": "Excel",
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name, file in (("PROFILE_PATH", "profile.json"), ("SEARCH_CONFIG_PATH", "searches.yaml"),
                       ("RESUME_PATH", "resume.txt"), ("ENV_PATH", ".env")):
        monkeypatch.setattr(config, name, tmp_path / file)
    for key in ("GEMINI_API_KEY", "NTFY_TOPIC"):
        monkeypatch.setenv(key, "x")  # so that monkeypatch restores them afterwards
        monkeypatch.delenv(key)
    return tmp_path


@pytest.fixture
def request_(home):
    server = ui.make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def send(method, path, data=None, token=server.RequestHandlerClass.token, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
        headers = {"Host": host or f"127.0.0.1:{server.server_port}"}
        if token:
            headers["X-ApplyPilot"] = token
        conn.request(method, path, json.dumps(data) if data is not None else None, headers)
        reply = conn.getresponse()
        return reply.status, reply.read().decode()

    yield send
    server.shutdown()
    server.server_close()


def test_other_websites_are_refused(request_):
    assert request_("GET", "/api/setup")[0] == 200
    assert request_("GET", "/api/setup", token=None)[0] == 403
    assert request_("POST", "/api/setup", FORM, token="guess")[0] == 403
    assert request_("GET", "/", host="evil.example")[0] == 403


def test_errors_are_explained(request_):
    status, body = request_("POST", "/api/setup", {**FORM, "email": "", "salary": ""})
    assert status == 400
    assert "your email, your expected salary" in body
    assert request_("POST", "/api/job", {})[0] == 400


def test_setup_is_saved_and_other_settings_kept(home):
    config.PROFILE_PATH.write_text(json.dumps({"personal": {"password": "secret"}, "resume_facts": {"real_metrics": ["9"]}}))
    config.SEARCH_CONFIG_PATH.write_text("location_accept: [Austin]\n")
    ui.save_setup(FORM)
    profile = json.loads(config.PROFILE_PATH.read_text())
    assert profile["personal"]["password"] == "secret"
    assert profile["resume_facts"]["real_metrics"] == ["9"]
    assert profile["compensation"]["salary_expectation"] == "55000"
    searches = yaml.safe_load(config.SEARCH_CONFIG_PATH.read_text())
    assert searches["location_accept"] == ["Austin"]
    assert searches["sites"] == ["indeed"]
    shown = ui.get_setup()
    assert shown["titles"] == "Office Manager, Clerk"
    assert shown["locations"] == "Austin, TX"
    assert "secret" not in json.dumps(shown)


def test_env_values(home):
    config.ENV_PATH.write_text("GEMINI_API_KEY=old\nLLM_MODEL=m\n")
    ui.save_env("GEMINI_API_KEY", "new")
    assert config.ENV_PATH.read_text() == "LLM_MODEL=m\nGEMINI_API_KEY=new\n"
    assert os.environ["GEMINI_API_KEY"] == "new"
    with pytest.raises(ui.Problem):
        ui.save_env("NTFY_TOPIC", "a\nLLM_URL=http://evil")


def test_resume_files(tmp_path):
    doc = Document()
    doc.add_paragraph("Sam Sample, office manager with ten years of experience")
    doc.save(str(tmp_path / "cv.docx"))
    assert "ten years" in ui.read_resume("cv.docx", (tmp_path / "cv.docx").read_bytes())
    for name, body in (("cv.docx", b"broken"), ("cv.pdf", b"broken"), ("cv.exe", b"x"), ("cv.txt", b"short")):
        with pytest.raises(ui.Problem):
            ui.read_resume(name, body)


def test_empty_ai_answer_is_an_error():
    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": None}}]}

    with pytest.raises(RuntimeError):
        LLMClient._handle_compat_response(Reply())
