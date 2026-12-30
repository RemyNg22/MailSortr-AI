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


def test_guide_uses_english_image_when_translation_is_missing(api, tmp_path, monkeypatch):
    from mailsortr.web import app

    guide = api.get("/api/state").get_json()["gmail"]["guide"]
    assert guide["en"][0] == "/static/guide/en/01.png"
    assert api.get(guide["en"][0]).data.startswith(b"\x89PNG")

    monkeypatch.setattr(app, "STATIC_DIR", tmp_path)
    for lang in ("en", "fr"):
        folder = tmp_path / "guide" / lang
        folder.mkdir(parents=True)
        (folder / "01.png").touch()
        assert app._guide_image("fr", 1) == f"/static/guide/{lang}/01.png"
    assert app._guide_image("fr", 2) is None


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


def upload(api, content: bytes, *, replace=False):
    return api.client.post(
        "/api/gmail/secret",
        data={"file": (io.BytesIO(content), "client_secret.json"), "replace": str(replace).lower()},
        content_type="multipart/form-data",
        headers=HEADERS,
    )


def test_secret_upload_is_validated(api):
    assert upload(api, b"not json").status_code == 400
    good = json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}).encode()
    assert upload(api, good).status_code == 200
    data = api.get("/api/state").get_json()
    assert data["gmail"]["secret_imported"] is True and data["gmail"]["connected"] is False


def desktop_json(client):
    return json.dumps({"installed": {
        "client_id": client, "client_secret": "fixture",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }}).encode()


def test_replace_client_requires_confirmation_and_valid_json(api):
    assert upload(api, desktop_json("old")).status_code == 200
    gmail.token_path().touch()
    gmail.save_profile("main", "test@example.com", "Demo", "blue")
    assert upload(api, desktop_json("new")).status_code == 409
    for bad in (b"{}", b"invalid", desktop_json("new").replace(b"googleapis", b"invalid")):
        response = upload(api, bad, replace=True)
        assert response.status_code == 400
        assert response.get_json()["error"]["code"] == "invalid_client"
    assert gmail.token_path().exists()
    assert gmail.client_secret_path().read_bytes() == desktop_json("old")


def test_replace_client_write_failure_restores_sessions(api, monkeypatch):
    upload(api, desktop_json("old"))
    gmail.token_path().touch()
    gmail._authorized_at_path().touch()
    replace = gmail.os.replace

    def fail_install(source, target):
        if target == gmail.client_secret_path():
            raise PermissionError("test")
        replace(source, target)

    monkeypatch.setattr(gmail.os, "replace", fail_install)
    assert upload(api, desktop_json("new"), replace=True).status_code == 500
    assert gmail.token_path().exists() and gmail._authorized_at_path().exists()
    assert gmail.client_secret_path().read_bytes() == desktop_json("old")


def test_project_deleted_job(api, monkeypatch):
    def deleted(**kwargs):
        raise gmail.ProjectDeletedError("Project deleted")

    monkeypatch.setattr(gmail, "authorize", deleted)
    api.post("/api/gmail/authorize")
    assert api.job()["error_code"] == "project_deleted"


def test_model_diagnostic_and_benchmark_do_not_change_settings(api, monkeypatch):
    from mailsortr import benchmark
    from mailsortr.classifier.prompt import Decision

    calls = []

    class Local(FakeOllama):
        def __init__(self, config):
            super().__init__()
            self.model, self.mode = config.model, config.mode

        def installed_models(self):
            return [{"name": "small", "size": 2**30}]

        def running_model(self):
            return {"size": 200, "size_vram": 100}

        def classify_result(self, categories, sender, subject, body, *, ai_only):
            assert ai_only and sender.endswith(".invalid") and not body
            calls.append(subject)
            return Decision("RDV")

    api.state.classifier_factory = Local
    monkeypatch.setattr(benchmark, "hardware", lambda: {"ram_bytes": 8 * 2**30})
    before = api.get("/api/config").get_json()
    diag = api.get("/api/models/diagnostic").get_json()
    assert diag["runtime"]["placement"] == "CPU/GPU"
    assert diag["suggestion"] == "small"
    url = "/api/models/benchmark"
    assert api.post(url, {"model": "demo:cloud"}).status_code == 400
    assert api.post(url, {"mode": "other"}).status_code == 400
    assert api.post(url, {"model": "small", "mode": "fast", "language": "fr"}).status_code == 202
    job = api.job()
    assert job["state"] == "done" and job["done"] == job["total"] == len(calls) == 3
    assert job["result"]["correct"] == 1
    assert job["result"]["mode"] == "fast" and job["result"]["model"] == "small"
    assert api.get("/api/config").get_json() == before
    assert api.state._provider is None


def test_benchmark_cancel(api, monkeypatch):
    from mailsortr.classifier.prompt import Decision

    def stop(*args, **kwargs):
        api.state.jobs.cancel()
        return Decision("RDV")

    ai = FakeOllama()
    ai.classify_result = stop
    api.state.classifier_factory = lambda llm: ai
    assert api.post("/api/models/benchmark").status_code == 202
    job = api.job()
    assert job["state"] == "cancelled" and job["done"] == 1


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


def test_resume_after_category_edit_refreshes_only_ai_decisions(api):
    from mailsortr.classifier.prompt import Decision

    ai = FakeOllama()
    api.state.classifier_factory = lambda llm: ai
    assert sort_all(api)["state"] == "done"
    api.post("/api/proposals/m1/correct", {"category_id": "BANK"})
    config = api.get("/api/config").get_json()["config"]
    config["categories"].append(dict(id="CAR", name="Auto", description="Car repairs",
                                     include="garage", exclude="sales", archive=True))
    assert api.put("/api/config", config).status_code == 200
    calls = []

    def classify(*args, **kwargs):
        calls.append(args[2])
        return Decision("CAR", "IMPORTANT")

    ai.classify_result = classify
    api.post("/api/sort", {"resume": True})
    assert api.job()["state"] == "done"
    assert len(calls) == 3
    api.post("/api/scan/restore")
    items = api.get("/api/proposals").get_json()["proposals"]
    assert len(items) == 4
    for item in items:
        if item["id"] == "m1":
            assert item["category_id"] == "BANK"
        else:
            assert item["importance"] == "IMPORTANT" and item["category_id"] == "CAR"
            assert not item["archivable"]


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


@pytest.fixture
def pair(api, monkeypatch):
    other = FakeProvider(MESSAGES)
    other.account = "work@example.com"
    boxes = {"main": api.provider, "work": other}
    monkeypatch.setattr(gmail, "accounts", lambda: [
        dict(key=k, address=v.account, color="teal", name=k) for k, v in boxes.items()
    ])
    monkeypatch.setattr(gmail, "connect", lambda key: boxes[key])
    return boxes


def test_combined_sort_filter_apply_and_undo(api, pair):
    order = []
    for key, provider in pair.items():
        get = provider.get_message

        def record(mid, key=key, get=get):
            order.append(key)
            return get(mid)

        provider.get_message = record
    assert api.post("/api/sort", {"accounts": list(pair)}).status_code == 202
    job = api.job()
    assert job["result"]["count"] == 8
    assert order == ["main", "work"] * 4
    assert job["done"] == job["total"] == 8
    api.post("/api/proposals/m1/correct", {"account": "work", "category_id": "PROMO"})
    assert api.state.get_proposal("m1").category_id == "BANK"
    batches = {
        key: dict(address=p.account, ids=["m1"], archive_ids=["m1"] if key == "work" else [])
        for key, p in pair.items()
    }
    assert api.post("/api/apply", {"batches": batches, "simulate": False}).status_code == 202
    result = api.job()["result"]
    assert (result["labeled"], result["archived"]) == (2, 1)
    assert "m1" in pair["main"].inbox and "m1" not in pair["work"].inbox
    assert api.get("/api/dashboard").get_json()["sorted"] == 2
    assert sum(api.get("/api/dashboard").get_json()["daily"].values()) == 2
    assert api.get("/api/dashboard?account=me@example.com").get_json()["archived"] == 0
    runs = api.get("/api/history?account=work@example.com").get_json()["runs"]
    assert len(runs) == 1 and runs[0]["account"] == pair["work"].account
    api.post("/api/undo", {"run_id": runs[0]["id"]})
    assert api.job()["result"]["undone"] == 2
    assert pair["main"].labels["m1"] and not pair["work"].labels["m1"]


def test_selection_and_wrong_account_rejected(api, pair):
    assert api.post("/api/sort", {"accounts": []}).status_code == 400
    assert api.post("/api/sort", {"accounts": ["unknown"]}).status_code == 400
    api.post("/api/sort", {"accounts": ["work"]})
    assert api.job()["result"]["count"] == 4
    assert api.state.proposal_count() == 0
    body = {"batches": {"work": {"ids": ["m1"], "address": pair["main"].account}}}
    assert api.post("/api/apply", body).status_code == 400
    assert not pair["main"].calls and not pair["work"].calls


def test_group_pause_resume_and_discard(api, pair):
    original = pair["work"].get_message

    def stop(mid):
        api.state.jobs.cancel()
        return original(mid)

    pair["work"].get_message = stop
    api.post("/api/sort", {"accounts": list(pair)})
    assert api.job()["state"] == "cancelled"
    path = "/api/scan?account=main&account=work"
    assert [s["done"] for s in api.get(path).get_json()["scans"].values()] == [1, 1]
    pair["work"].get_message = original
    api.post("/api/sort", {"accounts": ["work"], "resume": True})
    assert api.job()["result"]["count"] == 4
    assert api.get(path).get_json()["scans"]["main"]["done"] == 1
    api.post("/api/scan/discard", {"accounts": ["work"]})
    assert list(api.get(path).get_json()["scans"]) == ["main"]


def test_legacy_account_and_disconnect(api, monkeypatch):
    gmail.data_dir().mkdir(parents=True)
    gmail.token_path().touch()
    monkeypatch.setattr(gmail, "connect", lambda key: api.provider)
    assert gmail.accounts()[0]["address"] == api.provider.account
    key = "a" * 64
    gmail.save_profile(key, "work@example.com", "", "teal")
    gmail.token_path(key).touch()
    body = dict(account=key, name="Office", color="blue")
    assert api.put("/api/gmail/profile", body).status_code == 200
    assert gmail.profile(key)["name"] == "Office"
    assert api.post("/api/gmail/disconnect", {"account": key}).status_code == 200
    assert gmail.token_path().exists() and not gmail.token_path(key).exists()
    assert len(gmail.accounts()) == 1


def test_wrong_login_never_replaces_account(api, monkeypatch):
    from types import SimpleNamespace
    from mailsortr.providers.base import AuthError

    gmail.save_profile("main", api.provider.account, "", "teal")
    gmail.token_path().touch()
    gmail.client_secret_path().touch()
    flow = SimpleNamespace(run_local_server=lambda **kwargs: object())
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_secrets_file", lambda *args: flow)
    monkeypatch.setattr(gmail, "build", lambda *args, **kwargs: object())
    monkeypatch.setattr(gmail, "_fetch_address", lambda service: "different@example.com")
    with pytest.raises(AuthError):
        gmail.authorize(expected="main")
    assert gmail.accounts()[0]["address"] == api.provider.account


def test_replace_client_reconnect_in_reverse_order(api, monkeypatch):
    from types import SimpleNamespace

    upload(api, desktop_json("old"))
    addresses = iter(["a@example.com", "b@example.com", "b@example.com", "a@example.com"])
    monkeypatch.setattr(gmail, "_browser_login", lambda *args: SimpleNamespace(to_json=lambda: "{}"))
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_secrets_file", lambda *args: object())
    monkeypatch.setattr(gmail, "build", lambda *args, **kwargs: object())
    monkeypatch.setattr(gmail, "_fetch_address", lambda service: next(addresses))

    def login():
        api.post("/api/gmail/authorize")
        assert api.job()["state"] == "done"

    login()
    login()
    gmail.save_profile("main", "a@example.com", "Personal", "purple")
    profiles = gmail.accounts()
    api.state.provider()
    assert upload(api, desktop_json("new"), replace=True).status_code == 200
    assert not gmail.accounts() and api.state._provider is None
    assert gmail.client_secret_path().read_bytes() == desktop_json("new")
    login()
    login()
    assert gmail.accounts() == profiles


def test_add_reconnect_and_remove_two_accounts(api, monkeypatch):
    from types import SimpleNamespace

    gmail.data_dir().mkdir(parents=True)
    gmail.client_secret_path().touch()
    addresses = iter(["personal@example.com", "work@example.com", "work@example.com"])
    credentials = SimpleNamespace(to_json=lambda: "{}")
    flow = SimpleNamespace()
    monkeypatch.setattr(gmail, "_browser_login", lambda flow, cancelled: credentials)
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_secrets_file", lambda *args: flow)
    monkeypatch.setattr(gmail, "build", lambda *args, **kwargs: object())
    monkeypatch.setattr(gmail, "_fetch_address", lambda service: next(addresses))
    for _ in range(2):
        api.post("/api/gmail/authorize")
        assert api.job()["state"] == "done"
    first, second = gmail.accounts()
    assert first["address"] == "personal@example.com"
    assert second["address"] == "work@example.com"
    assert gmail.token_path(first["key"]) != gmail.token_path(second["key"])
    api.post("/api/gmail/authorize", {"account": second["key"]})
    assert api.job()["state"] == "done"
    assert gmail.accounts() == [first, second]
    api.post("/api/gmail/disconnect", {"account": first["key"]})
    assert gmail.accounts() == [second]
    assert api.get("/api/state").get_json()["gmail"]["connected"]


@pytest.fixture
def local_login(api, monkeypatch):
    from types import SimpleNamespace

    gmail.data_dir().mkdir(parents=True)
    gmail.client_secret_path().touch()
    opened = threading.Event()
    flow = SimpleNamespace(authorization_url=lambda **kwargs: ("https://example.invalid", "demo"))
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_secrets_file", lambda *args: flow)
    monkeypatch.setattr(gmail.webbrowser, "open", lambda *args, **kwargs: opened.set() or True)
    return flow, opened


def test_cancel_signin_and_start_another_job(api, local_login):
    import socket

    flow, opened = local_login
    job_id = api.post("/api/gmail/authorize").get_json()["job"]
    assert opened.wait(3)
    assert upload(api, desktop_json("new"), replace=True).status_code == 409
    assert not api.post("/api/job/cancel", {"id": job_id - 1}).get_json()["cancelled"]
    assert api.post("/api/job/cancel", {"id": job_id}).get_json()["cancelled"]
    api.state.jobs.wait(2)
    assert api.state.jobs.snapshot()["state"] == "cancelled"
    port = gmail.urlsplit(flow.redirect_uri).port
    with socket.socket() as sock:
        sock.settimeout(1)
        assert sock.connect_ex(("127.0.0.1", port)) != 0
    assert not gmail.token_path().exists()
    assert sort_all(api)["state"] == "done"


def test_login_timeout(api, local_login, monkeypatch):
    monkeypatch.setattr(gmail, "LOGIN_TIMEOUT", 0.05)
    api.post("/api/gmail/authorize")
    result = api.job()
    assert result["state"] == "cancelled" and result["result"]["timeout"]
    assert not gmail.token_path().exists()


def test_login_checks_state_and_handles_denial(api, local_login):
    import http.client

    flow, opened = local_login
    api.post("/api/gmail/authorize")
    assert opened.wait(3)
    for state, status in [("other", 400), ("demo", 200)]:
        client = http.client.HTTPConnection("127.0.0.1", gmail.urlsplit(flow.redirect_uri).port, timeout=2)
        client.request("GET", f"/?state={state}&error=access_denied")
        response = client.getresponse()
        assert response.status == status
        response.read()
        client.close()
    assert api.job()["state"] == "cancelled"
    assert not gmail.token_path().exists()


def test_partial_apply_can_be_undone(api):
    sort_all(api)
    add = api.provider.add_label

    def stop_after_label(mid, label):
        add(mid, label)
        api.state.jobs.cancel()

    api.provider.add_label = stop_after_label
    api.post("/api/apply", {"simulate": False})
    job = api.job()
    assert job["state"] == "cancelled" and job["result"]["labeled"] == 1
    assert api.state.proposal_count() == 3
    api.post("/api/undo", {"run_id": job["result"]["run_id"]})
    assert api.job()["result"]["undone"] == 1
    assert not any(api.provider.labels.values())


def test_local_login_success(api, local_login, monkeypatch):
    import http.client
    from types import SimpleNamespace

    flow, opened = local_login
    calls = []
    flow.fetch_token = lambda **kwargs: calls.append(kwargs)
    flow.credentials = SimpleNamespace(to_json=lambda: "{}")
    monkeypatch.setattr(gmail, "build", lambda *args, **kwargs: object())
    monkeypatch.setattr(gmail, "_fetch_address", lambda service: "demo@example.com")
    api.post("/api/gmail/authorize")
    assert opened.wait(3)
    client = http.client.HTTPConnection("127.0.0.1", gmail.urlsplit(flow.redirect_uri).port, timeout=2)
    client.request("GET", "/?state=demo&code=example")
    response = client.getresponse()
    assert response.status == 200
    response.read()
    client.close()
    assert api.job()["state"] == "done"
    assert calls[0]["code"] == "example" and flow.autogenerate_code_verifier
    assert gmail.accounts()[0]["address"] == "demo@example.com"
