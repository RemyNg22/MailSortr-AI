"""Local web API for MailSortr AI. The page that uses it comes in the next step.
API web locale de MailSortr AI. La page qui l'utilise arrive à l'étape suivante.

Only reachable from this computer: requests need a session token and a local host name.
Accessible uniquement depuis cet ordinateur : les requêtes exigent un jeton de session et un nom d'hôte local.
"""

from __future__ import annotations
from flask import Flask, Response, jsonify, request
import hmac
from itertools import islice
import re
import secrets
import tempfile
import threading
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

from mailsortr import __version__, benchmark
from mailsortr.actions import BusyError, Proposal, Sorter, can_archive
from mailsortr.classifier.prompt import PROTECTED
from mailsortr.classifier.ollama_client import OllamaClient, OllamaError
from mailsortr.config import (
    AppConfig,
    ConfigError,
    LLMConfig,
    MODES,
    config_to_dict,
    default_config_path,
    load_config,
    parse_config,
    save_config,
)
from mailsortr.defaults import default_config
from mailsortr.providers import gmail
from mailsortr.providers.base import ProviderError
from mailsortr.storage import Storage
from mailsortr.web.scan import Scan, run_scans
from mailsortr.web.jobs import JobManager, error_code, public_message

TOKEN_HEADER = "X-MailSortr-Token"
ALLOWED_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
MAX_UPLOAD_BYTES = 1_000_000
STATIC_DIR = Path(__file__).parent / "static"
COOKIE_NAME = "mailsortr_session"
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")
STATUS = {
    "project_deleted": 403,
    "auth": 401, "ollama": 503, "busy": 409, "config": 400,
    "invalid": 400, "provider": 502, "internal": 500,
}


class AppState:
    """Everything the API shares: configuration, mailbox connection, pending proposals.
    Tout ce que l'API partage : configuration, connexion à la boîte mail, propositions en attente.

    The factories can be replaced in the tests.
    Les fabriques peuvent être remplacées dans les tests.
    """

    def __init__(self, config_path=None, storage=None, token=None,
                 provider_factory=None, classifier_factory=None, jobs=None):
        self.config_path = Path(config_path) if config_path else default_config_path()
        self.storage = storage or Storage()
        self.token = token or secrets.token_urlsafe(32)
        self.provider_factory = provider_factory or gmail.connect
        self.classifier_factory = classifier_factory or OllamaClient
        self.jobs = jobs or JobManager()
        self._provider = None
        self._proposals: dict[str, Proposal] = {}
        self._provider_lock = threading.Lock()
        self._proposal_lock = threading.Lock()
        if jobs is None:
            self.storage.close_stale_runs()

    # Configuration

    def load_config(self) -> AppConfig | None:
        """None if there is no file yet. Raises ConfigError if the file is invalid.
        None s'il n'y a pas encore de fichier. Lève ConfigError si le fichier est invalide.
        """
        if not self.config_path.exists():
            return None
        return load_config(self.config_path)

    def require_config(self) -> AppConfig:
        config = self.load_config()
        if config is None:
            raise ConfigError("There is no configuration yet. Complete the setup first.")
        return config

    def llm_config(self) -> LLMConfig:
        try:
            config = self.load_config()
        except ConfigError:
            return LLMConfig()
        return config.llm if config else LLMConfig()

    # Mailbox and sorter

    def provider(self):
        with self._provider_lock:
            if self._provider is None:
                self._provider = self.provider_factory()
            return self._provider

    def reset_provider(self) -> None:
        """After a reconnection or a disconnection: forget the old connection and proposals.
        Après une reconnexion ou une déconnexion : oublier l'ancienne connexion et les propositions.
        """
        with self._provider_lock:
            self._provider = None
        self.clear_proposals()

    def sorter(self, need_ai: bool = True) -> Sorter:
        config = self.require_config()
        classifier = self.classifier_factory(config.llm)
        if need_ai:
            classifier.version()  # raises OllamaError if Ollama is not running
            if not classifier.has_model():
                raise OllamaError(
                    f"The model {config.llm.model!r} is not installed. "
                    "Download it from the settings."
                )
        return Sorter(config, self.provider(), classifier, self.storage)

    def scan(self):
        return Scan(self.storage, self.provider().account)

    # Review / Vérification

    def set_proposals(self, proposals) -> None:
        with self._proposal_lock:
            self._proposals = {p.message.id: p for p in proposals}

    def list_proposals(self, offset=0) -> list[Proposal]:
        with self._proposal_lock:
            return list(islice(self._proposals.values(), offset, None))

    def get_proposal(self, message_id: str) -> Proposal:
        with self._proposal_lock:
            proposal = self._proposals.get(message_id)
        if proposal is None:
            raise ValueError("Unknown proposal. Run a sort again.")
        return proposal

    def replace_proposal(self, proposal: Proposal) -> None:
        with self._proposal_lock:
            self._proposals[proposal.message.id] = proposal

    def select_proposals(self, ids) -> list[Proposal]:
        with self._proposal_lock:
            if ids is None:
                return list(self._proposals.values())
            return [self._proposals[i] for i in ids if i in self._proposals]

    def remove_proposals(self, ids) -> None:
        with self._proposal_lock:
            for message_id in ids:
                self._proposals.pop(message_id, None)

    def clear_proposals(self) -> None:
        with self._proposal_lock:
            self._proposals = {}

    def proposal_count(self) -> int:
        with self._proposal_lock:
            return len(self._proposals)


# Small helpers / Petits outils

def _token_ok(sent: str, expected: str) -> bool:
    return hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))

def _error(code: str, message: str, status: int):
    return jsonify(error={"code": code, "message": message}), status


def _guide_image(lang, number):
    for folder in dict.fromkeys((lang, "en")):
        path = f"guide/{folder}/{number:02}.png"
        if (STATIC_DIR / path).is_file():
            return f"/static/{path}"
    return None


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _opt_int(value, name: str, low: int, high: int):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _opt_bool(value, name: str):
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


def _proposal_json(proposal: Proposal, categories: dict) -> dict:
    message = proposal.message
    category = categories.get(proposal.category_id)
    return {
        "id": message.id,
        "sender": message.sender,
        "subject": message.subject,
        "received_at": message.received_at,
        "is_unread": message.is_unread,
        "is_starred": message.is_starred,
        "category_id": proposal.category_id,
        "importance": proposal.importance,
        "from_cache": proposal.from_cache,
        # Would this mail leave the inbox if the user asks to archive?
        # Ce mail quitterait-il la boîte de réception si l'utilisateur demande l'archivage ?
        "can_archive": message.in_inbox and not message.is_starred and category is not None
                       and category.id != "UNSURE",
        "archivable": bool(proposal.importance not in PROTECTED and category and can_archive(message, category)),
    }


# Application
def create_app(state: AppState | None = None) -> Flask:
    state = state or AppState()
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    app.extensions["mailsortr"] = state

    @app.before_request
    def guard():
        # Refuses names like evil.example pointing to 127.0.0.1 (DNS rebinding).
        # Refuse les noms comme evil.example qui pointeraient vers 127.0.0.1 (DNS rebinding).
        hostname = urlsplit("//" + (request.host or "")).hostname
        if hostname not in ALLOWED_HOSTNAMES:
            return _error("forbidden", "Unexpected host name.", 403)
        if request.path.startswith("/api/"):
            if not _token_ok(request.headers.get(TOKEN_HEADER, ""), state.token):
                return _error("forbidden", "Missing or invalid session token.", 403)

    @app.after_request
    def security_headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/")
    def index():
        # The address printed in the terminal carries the token; it is then kept in a cookie.
        # L'adresse affichée dans le terminal porte le jeton ; il est ensuite gardé dans un cookie.
        supplied = request.args.get("t") or request.cookies.get(COOKIE_NAME, "")
        if not _token_ok(supplied, state.token):
            return Response(
                "Open MailSortr AI with the address shown in the terminal.",
                403, mimetype="text/plain",
            )
        page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        response = Response(page.replace("__TOKEN__", state.token), mimetype="text/html")
        response.set_cookie(COOKIE_NAME, state.token, httponly=True, samesite="Strict")
        response.headers["Cache-Control"] = "no-store"
        return response

    
    @app.errorhandler(Exception)
    def on_error(error):
        if isinstance(error, HTTPException):
            return _error("http", error.description or error.name, error.code or 500)
        code = error_code(error)
        if code == "internal":
            app.logger.exception("Unexpected error")
        return _error(code, public_message(error, code), STATUS[code])

    def start(kind, work):
        with account_lock:
            return jsonify(job=state.jobs.start(kind, work)), 202

    mailboxes = {"main": state}
    account_lock = threading.RLock()

    def account_info(key):
        for item in gmail.accounts():
            if item["key"] == key:
                return item
        raise ValueError("Unknown account.")

    def mailbox(key):
        if key == "main":
            return state
        account_info(key)
        with account_lock:
            if key not in mailboxes:
                mailboxes[key] = AppState(
                    state.config_path, state.storage, state.token,
                    lambda: gmail.connect(key), state.classifier_factory, state.jobs,
                )
            return mailboxes[key]

    def selection(keys):
        if keys is None:
            return {"main": state}
        if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys)
                or len(keys) != len(set(keys))):
            raise ValueError("Select one or more accounts.")
        known = {a["key"]: a for a in gmail.accounts()}
        if any(not known.get(key, {}).get("address") for key in keys):
            raise ValueError("Reconnect the selected account.")
        return {key: mailbox(key) for key in keys}

    def ensure_idle():
        if state.jobs.is_running():
            raise BusyError("Wait for the current operation.")

    # State and configuration / État et configuration

    @app.get("/api/state")
    def get_state():
        config, config_error = None, None
        exists = state.config_path.exists()
        if exists:
            try:
                config = state.load_config()
            except ConfigError as error:
                config_error = str(error)
        llm = config.llm if config else LLMConfig()

        client = state.classifier_factory(llm)
        ollama = {
            "running": False, "version": None, "model": llm.model,
            "mode": llm.mode,
            "model_installed": False, "installed_models": [],
        }
        try:
            ollama["version"] = client.version()
            ollama["running"] = True
            ollama["installed_models"] = client.list_models()
            ollama["model_installed"] = client.has_model()
        except OllamaError:
            pass

        accounts = gmail.accounts()
        ages = [gmail.token_age_days(a["key"]) for a in accounts]
        age = max((value for value in ages if value is not None), default=None)
        return jsonify(
            version=__version__,
            config={"exists": exists, "valid": config is not None, "error": config_error},
            ollama=ollama,
            gmail={
                "secret_imported": gmail.client_secret_path().exists(),
                "connected": bool(accounts),
                "accounts": accounts,
                "guide": {lang: [_guide_image(lang, n) for n in range(1, 9)]
                          for lang in ("fr", "en")},
                "token_age_days": None if age is None else round(age, 1),
                "token_warning": age is not None and age >= gmail.TOKEN_WARN_DAYS,
            },
            job=state.jobs.snapshot(),
            proposals=sum(box.proposal_count() for box in list(mailboxes.values())),
        )

    @app.get("/api/config")
    def get_config():
        config = state.load_config()
        return jsonify(config=config_to_dict(config) if config else None)

    @app.get("/api/defaults")
    def get_defaults():
        language = request.args.get("language", "en")
        return jsonify(config=default_config("fr" if language == "fr" else "en"))

    @app.put("/api/config")
    def put_config():
        if state.jobs.is_running():
            raise BusyError("Wait for the current operation.")
        config = parse_config(request.get_json(silent=True))  # raises ConfigError if invalid
        save_config(config, state.config_path)
        valid = {c.id for c in config.all_categories}
        for box in list(mailboxes.values()):
            for item in box.list_proposals():
                if item.category_id not in valid:
                    replacement = Proposal(item.message, "UNSURE", importance=item.importance)
                    box.replace_proposal(replacement)
                    box.scan().save(item.message.id, replacement)
        return jsonify(config=config_to_dict(config))

    # AI models / Modèles d'IA

    hardware = lru_cache(maxsize=1)(benchmark.hardware)

    @app.get("/api/models/diagnostic")
    def diagnostic():
        llm = state.llm_config()
        client = state.classifier_factory(llm)
        system = hardware()
        try:
            models = client.installed_models()
            runtime = benchmark.placement(client.running_model())
        except OllamaError:
            models, runtime = [], {"placement": "unknown"}
        return jsonify(hardware=system, runtime=runtime,
                       suggestion=benchmark.recommend(models, system.get("ram_bytes"), llm.model, runtime))

    @app.post("/api/models/benchmark")
    def test_performance():
        ensure_idle()
        body = _body()
        llm = state.llm_config()
        model = body.get("model", llm.model)
        mode = body.get("mode", llm.mode)
        language = body.get("language", "en")
        if (not isinstance(model, str) or not model or "cloud" in model.lower()
                or mode not in MODES or language not in ("fr", "en")):
            raise ValueError("Choose a local model, mode and language.")
        client = state.classifier_factory(replace(llm, model=model, mode=mode))
        if not client.has_model():
            raise ValueError("Choose an installed model.")
        return start("benchmark", lambda ctx: benchmark.quick_test(client, language, ctx))

    @app.get("/api/models")
    def list_models():
        return jsonify(models=state.classifier_factory(state.llm_config()).list_models())

    @app.post("/api/models/pull")
    def pull_model():
        model = _body().get("model")
        if not isinstance(model, str) or not MODEL_PATTERN.match(model.strip()):
            raise ValueError("Invalid model name.")
        model = model.strip()
        client = state.classifier_factory(state.llm_config())

        def work(ctx):
            updates = client.pull_model(model)
            try:
                for update in updates:
                    ctx.message(update.status)
                    if update.percent is not None:
                        ctx.progress(int(update.percent * 10), 1000)
                    if ctx.cancelled():
                        return {"cancelled": True}
            finally:
                updates.close()  # closes the HTTP connection / ferme la connexion HTTP
            return {"model": model}

        return start("pull", work)

    # Gmail connection / Connexion Gmail

    @app.post("/api/gmail/secret")
    def upload_secret():
        ensure_idle()
        file = request.files.get("file")
        if file is None:
            raise ValueError("No file received.")
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "client_secret.json"
            file.save(target)
            with account_lock:
                ensure_idle()
                replace = request.form.get("replace") == "true"
                if gmail.client_secret_path().exists() and not replace:
                    return _error("confirm_replace", "Confirm replacement first.", 409)
                try:
                    gmail.import_client_secret(target, replace=replace)
                except ProviderError:
                    return _error("invalid_client", "Invalid Google desktop client JSON.", 400)
                if replace:
                    for box in mailboxes.values():
                        box.reset_provider()
        return jsonify(ok=True)

    @app.post("/api/gmail/authorize")
    def authorize_gmail():
        expected = _body().get("account")
        if expected is not None:
            account_info(expected)

        def work(ctx):
            try:
                address = gmail.authorize(open_browser=True, expected=expected, cancelled=ctx.cancelled)
            except gmail.LoginCancelled:
                return {"cancelled": True}
            except gmail.LoginTimeout:
                return {"cancelled": True, "timeout": True}
            for item in gmail.accounts():
                if item["address"] == address and item["key"] in mailboxes:
                    mailboxes[item["key"]].reset_provider()
            return {"account": address}

        return start("authorize", work)

    @app.put("/api/gmail/profile")
    def update_profile():
        ensure_idle()
        body = _body()
        item = account_info(body.get("account"))
        gmail.save_profile(item["key"], item["address"], body.get("name"), body.get("color"))
        return jsonify(ok=True)

    @app.post("/api/gmail/disconnect")
    def disconnect_gmail():
        ensure_idle()
        key = _body().get("account", "main")
        account_info(key)
        with account_lock:
            gmail.disconnect(key)
            if key in mailboxes:
                mailboxes[key].reset_provider()
                if key != "main":
                    del mailboxes[key]
        return jsonify(ok=True)

    # Sorting and review / Tri et revue

    @app.get("/api/scan")
    def scan_status():
        keys = request.args.getlist("account")
        if keys:
            scans = {}
            for key in keys:
                address = account_info(key)["address"]
                info = Scan(state.storage, address).status()
                if info:
                    scans[key] = info
            return jsonify(scans=scans)
        if state._provider is None and not gmail.token_path().exists():
            return jsonify(scan=None)
        return jsonify(scan=state.scan().status())

    @app.post("/api/scan/restore")
    def restore_scan():
        ensure_idle()
        for box in selection(_body().get("accounts")).values():
            scan = box.scan()
            scan.reconcile()
            box.set_proposals(scan.restore(box.require_config()))
        return jsonify(ok=True)

    @app.post("/api/scan/discard")
    def discard_scan():
        ensure_idle()
        for box in selection(_body().get("accounts")).values():
            box.scan().discard()
            box.clear_proposals()
        return jsonify(ok=True)

    @app.post("/api/sort")
    def start_sort():
        body = _body()
        limit = _opt_int(body.get("limit"), "limit", 1, 1000)
        unread_only = _opt_bool(body.get("unread_only"), "unread_only") or False
        fresh = _opt_bool(body.get("fresh"), "fresh") or False

        scope = body.get("scope", "limited")
        if scope not in ("limited", "all", "inbox"):
            raise ValueError("Invalid scope.")
        resume = _opt_bool(body.get("resume"), "resume")
        options = dict(scope=scope, unread=unread_only, fresh=fresh,
                       limit=(limit or state.require_config().max_mails) if scope == "limited" else None)

        boxes = selection(body.get("accounts"))

        def work(ctx):
            return run_scans(boxes, None if resume else options, ctx)

        return start("sort", work)

    @app.get("/api/proposals")
    def get_proposals():
        config = state.require_config()
        categories = {c.id: c for c in config.all_categories}
        return jsonify(
            proposals=[_proposal_json(p, categories) for p in
                       mailbox(request.args.get("account", "main")).list_proposals(
                           max(0, request.args.get("offset", 0, type=int)))],
            categories=[
                {"id": c.id, "name": c.name, "archive": c.archive}
                for c in config.all_categories
            ],
        )

    @app.post("/api/proposals/<message_id>/correct")
    def correct_proposal(message_id):
        if state.jobs.is_running():
            raise BusyError("Pause the scan first.")
        category_id = _body().get("category_id")
        box = mailbox(_body().get("account", "main"))
        proposal = box.get_proposal(message_id)  # ValueError if unknown / ValueError si inconnue
        sorter = box.sorter(need_ai=False)
        corrected = sorter.correct(proposal, str(category_id))  # ValueError if unknown category
        box.replace_proposal(corrected)
        box.scan().save(message_id, corrected)
        categories = {c.id: c for c in state.require_config().all_categories}
        return jsonify(proposal=_proposal_json(corrected, categories))

    def prepare_apply(box, body):
        archive = _opt_bool(body.get("archive"), "archive") or False
        simulate = _opt_bool(body.get("simulate"), "simulate")  # None = use the config / None = valeur de la config
        ids = body.get("ids")
        if ids is not None and (
            not isinstance(ids, list) or not all(isinstance(i, str) for i in ids)
        ):
            raise ValueError("ids must be a list of strings")
        selected = box.select_proposals(ids)
        if ids is not None and (len(ids) != len(set(ids)) or len(ids) != len(selected)):
            raise ValueError("Invalid selection.")
        manual = body.get("archive_ids")
        if manual is not None:
            allowed = {p.message.id for p in selected if p.message.in_inbox
                       and not p.message.is_starred and p.category_id != "UNSURE"}
            if not isinstance(manual, list) or not all(isinstance(i, str) and i in allowed for i in manual):
                raise ValueError("Invalid archive selection.")
            manual = set(manual)
        if not selected:
            raise ValueError("There is nothing to apply. Run a sort first.")

        return box, selected, archive, manual, simulate

    @app.post("/api/apply")
    def apply_proposals():
        body = _body()
        batches = body.get("batches")
        if batches is None:
            plans = [prepare_apply(state, body)]
        else:
            if not isinstance(batches, dict) or not batches:
                raise ValueError("Invalid selection.")
            boxes = selection(list(batches))
            plans = []
            for key, batch in batches.items():
                if (not isinstance(batch, dict) or not batch.get("ids")
                        or batch.get("address") != account_info(key)["address"]):
                    raise ValueError("Missing selected messages.")
                plans.append(prepare_apply(boxes[key], {**batch, "simulate": body.get("simulate")}))

        def work(ctx):
            total = sum(len(plan[1]) for plan in plans)
            offset = 0
            reports = []
            for box, selected, archive, manual, simulate in plans:
                if ctx.cancelled():
                    break
                sorter = box.sorter(need_ai=False)
                if batches is not None and not any(
                    boxes[key] is box and batch["address"] == sorter.provider.account
                    for key, batch in batches.items()
                ):
                    raise ValueError("Account changed. Reload the page.")
                try:
                    report = sorter.apply(
                        selected, archive=archive, archive_ids=manual, simulate=simulate,
                        progress=lambda n, _: ctx.progress(offset + n, total), cancel=ctx.cancelled,
                    )
                finally:
                    if not (sorter.config.simulate if simulate is None else simulate):
                        scan = box.scan()
                        scan.reconcile()
                        box.set_proposals(scan.restore(sorter.config))
                offset += len(selected)
                reports.append(report)
            return dict(
                run_id=reports[0].run_id if len(reports) == 1 else None,
                simulate=bool(reports and reports[0].simulate),
                labeled=sum(r.labeled for r in reports), archived=sum(r.archived for r in reports),
                failed=sum(r.failed for r in reports), cancelled=ctx.cancelled(),
            )

        return start("apply", work)

    @app.post("/api/mark-read")
    def mark_read():
        simulate = _opt_bool(_body().get("simulate"), "simulate")
        box = mailbox(_body().get("account", "main"))

        def work(ctx):
            sorter = box.sorter(need_ai=False)
            report = sorter.mark_all_read(
                simulate=simulate, progress=ctx.progress, cancel=ctx.cancelled
            )
            return {
                "run_id": report.run_id, "simulate": report.simulate,
                "marked_read": report.marked_read, "failed": report.failed,
                "cancelled": report.cancelled,
            }

        return start("mark_read", work)

    @app.post("/api/undo")
    def undo():
        run_id = _opt_int(_body().get("run_id"), "run_id", 1, 10**9)
        if run_id is None:
            raise ValueError("run_id is required")

        def work(ctx):
            run = state.storage.get_run(run_id)
            if not run:
                raise ValueError("Unknown run.")
            key = next((a["key"] for a in gmail.accounts() if a["address"] == run["account"]), None)
            if not key and (state._provider is None or state._provider.account != run["account"]):
                raise ValueError("Reconnect the account that owns this operation.")
            sorter = mailbox(key or "main").sorter(need_ai=False)
            report = sorter.undo_run(run_id, progress=ctx.progress, cancel=ctx.cancelled)
            return {"undone": report.undone, "failed": report.failed, "cancelled": report.cancelled}

        return start("undo", work)

    # History / Historique

    @app.get("/api/dashboard")
    def dashboard():
        return jsonify(state.storage.dashboard(request.args.get("account")))

    @app.get("/api/history")
    def get_history():
        runs = [{**run, "simulate": bool(run["simulate"])} for run in state.storage.list_runs(50, request.args.get("account"))]
        return jsonify(runs=runs)

    @app.get("/api/history/<int:run_id>")
    def get_run(run_id):
        run = state.storage.get_run(run_id)
        if run is None:
            raise ValueError(f"Unknown run: {run_id}")
        run["simulate"] = bool(run["simulate"])
        return jsonify(run=run, actions=state.storage.list_actions(run_id))

    @app.post("/api/history/purge")
    def purge_history():
        if state.jobs.is_running():
            raise BusyError("Another operation is already running. Wait for it to finish.")
        state.storage.purge_history()
        for box in list(mailboxes.values()):
            box.clear_proposals()
        return jsonify(ok=True)

    # Current job / Tâche en cours

    @app.get("/api/job")
    def get_job():
        return jsonify(job=state.jobs.snapshot())

    @app.post("/api/job/cancel")
    def cancel_job():
        job_id = _body().get("id")
        if job_id is not None and type(job_id) is not int:
            raise ValueError("Invalid job id.")
        return jsonify(cancelled=state.jobs.cancel(job_id))

    return app
