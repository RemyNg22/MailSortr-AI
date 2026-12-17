# Tests for the local web API, with a fake mailbox and a fake AI (no Gmail, no Ollama).
# Tests de l'API web locale, avec une fausse boîte mail et une fausse IA (ni Gmail, ni Ollama).
import io
import json
import threading

import pytest
from test_actions import ANSWERS, MESSAGES, FakeClassifier, FakeProvider, make_config

from mailsortr.classifier.ollama_client import PullProgress
from mailsortr.config import config_to_dict, save_config
from mailsortr.providers import gmail
from mailsortr.storage import Storage
from mailsortr.web.app import TOKEN_HEADER, AppState, create_app

TOKEN = "test-token"
HEADERS = {TOKEN_HEADER: TOKEN}


class FakeOllama(FakeClassifier):
    """Fake AI that also answers the status and download calls.
    Fausse IA qui répond aussi aux appels d'état et de téléchargement.
    """

    def __init__(self):
        super().__init__(ANSWERS)

    def version(self):
        return "0.0-test"

    def has_model(self, name=None):
        return True

    def list_models(self):
        return ["fake"]

    def pull_model(self, name=None):
        yield PullProgress("pulling", 100, 50)
        yield PullProgress("success", 100, 100)


class Api:
    def __init__(self, state, provider):
        self.state = state
        self.provider = provider
        self.client = create_app(state).test_client()

    def get(self, path, **kwargs):
        return self.client.get(path, headers=HEADERS, **kwargs)

    def post(self, path, body=None):
        return self.client.post(path, json=body or {}, headers=HEADERS)

    def put(self, path, body):
        return self.client.put(path, json=body, headers=HEADERS)

    def job(self):
        """Waits for the current job and returns its final state.
        Attend la tâche en cours et retourne son état final.
        """
        self.state.jobs.wait(10)
        return self.get("/api/job").get_json()["job"]


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail, "data_dir", lambda: tmp_path / "gmail")
    config_path = tmp_path / "config.yaml"
    save_config(make_config(), config_path)
    provider = FakeProvider(MESSAGES)
    state = AppState(
        config_path=config_path,
        storage=Storage(tmp_path / "history.sqlite"),
        token=TOKEN,
        provider_factory=lambda: provider,
        classifier_factory=lambda llm: FakeOllama(),
    )
    return Api(state, provider)


def sort_all(api):
    assert api.post("/api/sort").status_code == 202
    return api.job()


def test_api_requires_the_token(api):
    assert api.client.get("/api/state").status_code == 403
    assert api.client.get("/api/state", headers={TOKEN_HEADER: "wrong"}).status_code == 403
    assert api.get("/api/state").status_code == 200


def test_unexpected_host_is_rejected(api):
    response = api.client.get("/api/state", base_url="http://evil.example", headers=HEADERS)
    assert response.status_code == 403


def test_state_describes_the_setup(api):
    data = api.get("/api/state").get_json()
    assert data["config"] == {"exists": True, "valid": True, "error": None}
    assert data["ollama"]["running"] is True and data["ollama"]["model_installed"] is True
    assert data["gmail"]["connected"] is False


def test_sort_then_apply_with_archive(api):
    job = sort_all(api)
    assert job["state"] == "done" and job["result"]["count"] == 4

    items = {p["id"]: p for p in api.get("/api/proposals").get_json()["proposals"]}
    assert items["m2"]["category_id"] == "PROMO" and items["m2"]["archivable"] is True
    assert items["m3"]["archivable"] is False  # starred / favori

    assert api.post("/api/apply", {"archive": True, "simulate": False}).status_code == 202
    job = api.job()
    assert job["result"]["labeled"] == 4 and job["result"]["archived"] == 1
    assert api.provider.inbox == {"m1", "m3", "m4"}
    assert api.get("/api/proposals").get_json()["proposals"] == []


def test_correction_replaces_the_category(api):
    sort_all(api)
    response = api.post("/api/proposals/m2/correct", {"category_id": "BANK"})
    assert response.status_code == 200
    proposal = response.get_json()["proposal"]
    assert proposal["category_id"] == "BANK" and proposal["archivable"] is False
    assert api.post("/api/proposals/m2/correct", {"category_id": "NOPE"}).status_code == 400
    assert api.post("/api/proposals/zzz/correct", {"category_id": "BANK"}).status_code == 400


def test_simulation_keeps_the_proposals(api):
    sort_all(api)
    api.post("/api/apply", {"archive": True, "simulate": True})
    job = api.job()
    assert job["result"]["simulate"] is True and job["result"]["labeled"] == 4
    assert api.provider.calls == []  # nothing reached the mailbox / rien n'a atteint la boîte mail
    assert len(api.get("/api/proposals").get_json()["proposals"]) == 4


def test_second_job_is_refused_with_409(api):
    release = threading.Event()
    api.state.jobs.start("slow", lambda ctx: release.wait(5))
    response = api.post("/api/sort")
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "busy"
    release.set()
    api.job()


def test_undo_through_the_api(api):
    sort_all(api)
    api.post("/api/apply", {"archive": True, "simulate": False})
    run_id = api.job()["result"]["run_id"]
    api.post("/api/undo", {"run_id": run_id})
    assert api.job()["result"]["undone"] == 5
    assert api.provider.inbox == {"m1", "m2", "m3", "m4"}


def test_config_validation_and_roundtrip(api):
    data = config_to_dict(make_config())
    data["language"] = "fr"
    assert api.put("/api/config", data).status_code == 200
    assert api.get("/api/config").get_json()["config"]["language"] == "fr"

    data["categories"] = data["categories"][:1]  # below the minimum of 2 / sous le minimum de 2
    response = api.put("/api/config", data)
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "config"


def upload(api, content: bytes):
    return api.client.post(
        "/api/gmail/secret",
        data={"file": (io.BytesIO(content), "client_secret.json")},
        content_type="multipart/form-data",
        headers=HEADERS,
    )


def test_secret_upload_is_validated(api):
    assert upload(api, b"not json").status_code == 400
    good = json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}).encode()
    assert upload(api, good).status_code == 200
    data = api.get("/api/state").get_json()
    assert data["gmail"]["secret_imported"] is True and data["gmail"]["connected"] is False


def test_model_download_reports_progress(api):
    assert api.post("/api/models/pull", {"model": "x:1b"}).status_code == 202
    job = api.job()
    assert job["state"] == "done" and job["result"]["model"] == "x:1b" and job["done"] == 1000
    assert api.post("/api/models/pull", {"model": "bad name; rm"}).status_code == 400


def test_history_and_purge(api):
    sort_all(api)
    api.post("/api/apply", {"simulate": False})
    run_id = api.job()["result"]["run_id"]

    runs = api.get("/api/history").get_json()["runs"]
    assert runs[0]["id"] == run_id and runs[0]["simulate"] is False
    assert len(api.get(f"/api/history/{run_id}").get_json()["actions"]) == 4
    assert api.get("/api/history/999").status_code == 400

    assert api.post("/api/history/purge").status_code == 200
    assert api.get("/api/history").get_json()["runs"] == []


def test_auth_error_is_reported_by_the_job(api):
    sort_all(api)
    api.provider.auth_fail = True
    api.post("/api/apply", {"simulate": False})
    job = api.job()
    assert job["state"] == "failed" and job["error_code"] == "auth"


def test_page_needs_the_token_then_a_cookie(api):
    assert api.client.get("/").status_code == 403
    response = api.client.get(f"/?t={TOKEN}")
    page = response.get_data(as_text=True)
    assert response.status_code == 200
    assert TOKEN in page and "__TOKEN__" not in page
    cookie = response.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert api.client.get("/").status_code == 200  # reload: the cookie is enough / rechargement : le cookie suffit


def test_security_headers_are_sent(api):
    response = api.client.get("/static/app.js")
    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"

def test_manual_archive_and_partial_selection(api):
    sort_all(api)
    for mid in ("m3", "m4", "missing"):
        assert api.post("/api/apply", {"ids": [mid], "archive_ids": [mid]}).status_code == 400
    assert api.post("/api/apply", {"ids": ["m1"], "archive_ids": ["m2"]}).status_code == 400
    api.post("/api/apply", {"ids": ["m1", "m2"], "archive_ids": ["m1"], "simulate": False})
    assert api.job()["result"]["archived"] == 1
    assert api.provider.inbox == {"m2", "m3", "m4"}
    assert [p["id"] for p in api.get("/api/proposals").get_json()["proposals"]] == ["m3", "m4"]
    api.state.clear_proposals()
    api.post("/api/scan/restore")
    assert api.state.proposal_count() == 2


def test_scan_restart_and_account_isolation(api):
    ai = FakeOllama()
    api.state.classifier_factory = lambda llm: ai
    classify = ai.classify

    def pause(*args):
        api.state.jobs.cancel()
        return classify(*args)

    ai.classify = pause
    api.provider.inbox.remove("m4")
    api.post("/api/sort", {"scope": "all", "fresh": True})
    assert api.job()["state"] == "cancelled"
    scan = api.get("/api/scan").get_json()["scan"]
    assert (scan["done"], scan["total"]) == (1, 4)
    state = AppState(config_path=api.state.config_path, token=TOKEN,
                     storage=Storage(api.state.storage.path),
                     provider_factory=lambda: api.provider,
                     classifier_factory=lambda llm: ai)
    restarted = Api(state, api.provider)
    ai.classify = classify
    api.provider.account = "other@example.com"
    restarted.post("/api/scan/restore")
    assert state.proposal_count() == 0
    api.provider.account = "me@example.com"
    restarted.post("/api/sort", {"resume": True})
    assert restarted.job()["result"]["count"] == 4
    assert ai.calls == [m.subject for m in MESSAGES]
    assert restarted.get("/api/proposals").get_json()["proposals"][-1]["can_archive"] is False
    assert restarted.post("/api/scan/discard").status_code == 200
    assert restarted.get("/api/scan").get_json()["scan"] is None
    assert state.proposal_count() == 0
    assert not api.provider.calls


def test_inventory_pages_and_filters(api):
    from dataclasses import replace
    from mailsortr.web.scan import Scan

    provider = FakeProvider([replace(MESSAGES[0], id=str(n)) for n in range(2501)])
    provider.inbox.remove("0")
    scan = Scan(api.state.storage, provider.account)
    api.state._provider = provider
    original = provider.get_message

    def stop_after_first(mid):
        api.state.jobs.cancel()
        return original(mid)

    provider.get_message = stop_after_first
    api.post("/api/sort", {"scope": "inbox"})
    assert api.job()["state"] == "cancelled"
    assert scan.status()["total"] == 2500
    api.post("/api/sort", {"scope": "limited", "limit": 35})
    api.job()
    assert scan.status()["total"] == 35
    api.post("/api/sort", {"scope": "all", "unread_only": True})
    assert api.job()["result"]["count"] == 0


def test_category_changes_keep_review(api):
    sort_all(api)
    config = api.get("/api/config").get_json()["config"]
    config["categories"].append(dict(id="HOME", name="Home", description="Household expenses"))
    assert api.put("/api/config", config).status_code == 200
    assert api.state.proposal_count() == 4
    api.post("/api/proposals/m1/correct", {"category_id": "HOME"})
    config["categories"][-1]["name"] = "House"
    api.put("/api/config", config)
    api.post("/api/scan/restore")
    assert api.state.get_proposal("m1").category_id == "HOME"
    config["categories"].pop()
    api.put("/api/config", config)
    assert api.state.get_proposal("m1").category_id == "UNSURE"
    api.post("/api/history/purge")
    assert api.state.proposal_count() == 0
    assert api.get("/api/scan").get_json()["scan"] is None


def test_archive_rechecks_star_after_analysis(api):
    from dataclasses import replace

    sort_all(api)
    assert len(api.get("/api/proposals?offset=3").get_json()["proposals"]) == 1
    api.provider.templates["m2"] = replace(MESSAGES[1], is_starred=True)
    api.post("/api/apply", {"ids": ["m2"], "archive_ids": ["m2"], "simulate": False})
    assert api.job()["result"]["archived"] == 0
    assert "m2" in api.provider.inbox
