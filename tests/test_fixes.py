"""Regression tests for discovery filtering and the apply queue."""

import pytest

from applypilot import config
from applypilot.apply import launcher
from applypilot.discovery import jobspy, smartextract, workday

URL = "https://jobs.example/1"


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
