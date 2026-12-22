"""Gmail provider: OAuth connection and the MailProvider implementation.
Fournisseur Gmail : connexion OAuth et implémentation de MailProvider.

Files (client secret, token) live in the user's data folder, never in the repository.
Les fichiers (client secret, jeton) sont dans le dossier de données de l'utilisateur, jamais dans le dépôt.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import socket
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Sequence

import httplib2
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from platformdirs import user_data_path

from mailsortr.config import APP_NAME
from mailsortr.providers.base import AuthError, MailMessage, MailProvider, ProjectDeletedError, ProviderError

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
BASE_QUERY = "-in:trash -in:spam -in:sent -in:drafts"
RETRIES = 3
BATCH_SIZE = 1000          # Gmail limit for batchModify / limite de Gmail pour batchModify
MAX_BODY_CHARS = 5000
TOKEN_WARN_DAYS = 6        # "Testing" mode tokens expire after 7 days / les jetons du mode « Test » expirent après 7 jours

# Labels that must never be added or removed by this app (they would archive, trash...).
# Libellés que l'app ne doit jamais ajouter ni retirer (ils archiveraient, supprimeraient...).
SYSTEM_LABELS = {
    "INBOX", "UNREAD", "TRASH", "SPAM", "SENT", "DRAFT", "STARRED", "IMPORTANT", "CHAT",
}


# Files and connection / Fichiers et connexion

def data_dir() -> Path:
    return user_data_path(APP_NAME, appauthor=False) / "gmail"


def client_secret_path() -> Path:
    return data_dir() / "client_secret.json"


def _folder(key="main"):
    if key == "main":
        return data_dir()
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("Invalid account identifier.")
    return data_dir() / "accounts" / key


def token_path(key="main") -> Path:
    return _folder(key) / "token.json"


def _authorized_at_path(key="main") -> Path:
    return _folder(key) / "authorized_at.txt"


COLORS = ("teal", "blue", "amber", "purple")


def profile(key):
    try:
        return json.loads((_folder(key) / "profile.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def save_profile(key, address, name, color):
    if not address or not isinstance(name, str) or len(name.strip()) > 40 or color not in COLORS:
        raise ValueError("Invalid account settings.")
    folder = _folder(key)
    folder.mkdir(parents=True, exist_ok=True)
    data = dict(address=address, name=name.strip(), color=color)
    temp = folder / "profile.tmp"
    temp.write_text(json.dumps(data), encoding="utf-8")
    _restrict(temp)
    os.replace(temp, folder / "profile.json")


def _account_keys():
    return ["main"] + sorted(p.name for p in (data_dir() / "accounts").glob("*")
                             if p.is_dir() and re.fullmatch(r"[a-f0-9]{64}", p.name))


def accounts():
    # Keep the original CLI account in place. / Conserver le compte CLI à son emplacement.
    result = []
    for key in _account_keys():
        if not token_path(key).exists():
            continue
        item = profile(key)
        if not item:
            try:
                address = connect(key).account
                save_profile(key, address, "", COLORS[len(result) % len(COLORS)])
                item = profile(key)
            except (AuthError, ProviderError, OSError):
                item = dict(address="", name="", color="teal")
        result.append(dict(key=key, **item))
    return result


def import_client_secret(source: Path, *, replace=False) -> None:
    """Checks and copies the file downloaded from Google Cloud.
    Vérifie et copie le fichier téléchargé depuis Google Cloud.
    """
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ProviderError(f"Cannot read this file as JSON: {error}") from error

    installed = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(installed, dict) or not all(
        isinstance(installed.get(k), str) and installed[k].strip()
        for k in ("client_id", "client_secret")
    ):
        raise ProviderError(
            "This is not a valid client secret file. In Google Cloud, create an "
            "OAuth client of type 'Desktop app' and download its JSON file."
        )

    target = client_secret_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if replace and (installed.get("auth_uri") != "https://accounts.google.com/o/oauth2/auth"
                    or installed.get("token_uri") != "https://oauth2.googleapis.com/token"):
        raise ProviderError("Invalid Google OAuth endpoints.")
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        staged = Path(folder) / target.name
        staged.write_text(json.dumps(data), encoding="utf-8")
        _restrict(staged)
        moved = []
        try:
            if replace:
                # Keep profiles for reconnection. / Conserver les profils pour la reconnexion.
                for key in _account_keys():
                    for path in (token_path(key), _authorized_at_path(key)):
                        if path.exists():
                            backup = Path(folder) / f"{key}-{path.name}"
                            os.replace(path, backup)
                            moved.append((path, backup))
            os.replace(staged, target)
        except OSError:
            for path, backup in reversed(moved):
                os.replace(backup, path)
            raise


def _restrict(path: Path) -> None:
    """Owner-only permissions (limited effect on Windows).
    Droits limités au propriétaire (effet limité sous Windows).
    """
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _save_token(credentials: Credentials, key="main") -> None:
    path = token_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(credentials.to_json(), encoding="utf-8")
    _restrict(temp)
    os.replace(temp, path)  # atomic: no half-written token / atomique : jamais de jeton à moitié écrit


LOGIN_TIMEOUT = 300


class LoginTimeout(AuthError):
    pass


class LoginCancelled(Exception):
    pass


def _browser_login(flow, cancelled):
    """Interruptible local callback. / Retour OAuth local interruptible."""
    deadline = time.monotonic() + LOGIN_TIMEOUT
    response = None

    class Callback(BaseHTTPRequestHandler):
        timeout = 1

        def log_message(self, *args):
            pass  # The URL is private. / L’URL est confidentielle.

        def do_GET(self):
            nonlocal response
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if (self.headers.get("Host") != host or url.path != "/"
                    or params.get("state") != [state]
                    or not (params.get("code") or params.get("error"))):
                self.send_error(400)
                return
            response = params
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write("Return to MailSortr. / Revenez dans MailSortr.".encode())

    with HTTPServer(("127.0.0.1", 0), Callback, bind_and_activate=False) as server:
        server.allow_reuse_address = False
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.server_bind()
        server.server_activate()
        host = f"127.0.0.1:{server.server_port}"
        flow.redirect_uri = f"http://{host}/"
        flow.autogenerate_code_verifier = True
        url, state = flow.authorization_url(prompt="select_account consent")
        if cancelled():
            raise LoginCancelled()
        if not webbrowser.open(url, new=1):
            raise AuthError("Could not open the browser.")
        while response is None:
            if cancelled():
                raise LoginCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LoginTimeout()
            server.timeout = min(0.2, remaining)
            server.handle_request()

    if cancelled() or response.get("error") == ["access_denied"]:
        raise LoginCancelled()
    if "error" in response:
        raise AuthError("Google rejected the request.")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LoginTimeout()
    flow.fetch_token(code=response["code"][0], timeout=min(20, remaining))
    return flow.credentials


def authorize(open_browser: bool = True, expected=None, cancelled=None) -> str:
    """Runs the Google sign-in in the browser and stores the token. Returns the address.
    Lance la connexion Google dans le navigateur et stocke le jeton. Retourne l'adresse.
    """
    secret = client_secret_path()
    if not secret.exists():
        raise AuthError("The Google client secret file has not been imported yet.")

    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    try:
        if cancelled is not None:
            credentials = _browser_login(flow, cancelled)
        else:
            credentials = flow.run_local_server(
                host="localhost",
                port=0,  # any free port / n'importe quel port libre
                open_browser=open_browser,
                prompt="select_account consent",
                authorization_prompt_message="Open this link in your browser:\n{url}\n",
                success_message="MailSortr AI is connected. You can close this tab.",
            )
    except (LoginCancelled, LoginTimeout):
        raise
    except Exception as error:  # the OAuth libraries raise many different errors
        if cancelled and cancelled():
            raise LoginCancelled() from None
        raise AuthError("Google authorization failed.") from None

    if cancelled and cancelled():
        raise LoginCancelled()
    address = _fetch_address(build("gmail", "v1", credentials=credentials, cache_discovery=False))
    known = accounts()
    match = next((a for a in known if a["address"] == address), None)
    if expected is not None:
        old = next((a for a in known if a["key"] == expected), None)
        if not old or old["address"] != address or (match and match != old):
            raise AuthError("Please select the original Google account.")
        key = expected
    elif match:
        key = match["key"]
    else:
        main = profile("main")
        hashed = hashlib.sha256(address.encode()).hexdigest()
        if main and main["address"] == address:
            key = "main"
        elif main or token_path().exists() or profile(hashed):
            key = hashed
        else:
            key = "main"
    if any(item["key"] == key and item["address"] != address for item in known):
        raise AuthError("Disconnect the unidentified account before adding it again.")
    if cancelled and cancelled():
        raise LoginCancelled()
    previous = profile(key)
    if not previous or previous["address"] != address:
        save_profile(key, address, "", COLORS[len(known) % len(COLORS)])
    _save_token(credentials, key)
    _authorized_at_path(key).write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    return address


def load_credentials(key="main") -> Credentials:
    """Loads the stored token and refreshes it if needed.
    Charge le jeton stocké et le rafraîchit si nécessaire.
    """
    path = token_path(key)
    if not path.exists():
        raise AuthError("Gmail is not connected yet.")
    try:
        credentials = Credentials.from_authorized_user_file(str(path), SCOPES)
    except (ValueError, KeyError) as error:
        raise AuthError("The stored token is unreadable. Please reconnect.") from error

    if not credentials.valid:
        if credentials.expired and credentials.refresh_token:
            try:
                credentials.refresh(Request())
            except RefreshError as error:
                raise AuthError("The token expired or was revoked. Please reconnect.") from error
            except TransportError as error:
                raise ProviderError("Network error while refreshing the token.") from error
            _save_token(credentials, key)
        else:
            raise AuthError("The token is no longer valid. Please reconnect.")
    return credentials


def token_age_days(key="main") -> float | None:
    """Days since the last authorization, or None if unknown.
    Jours écoulés depuis la dernière autorisation, ou None si inconnu.
    """
    try:
        text = _authorized_at_path(key).read_text(encoding="utf-8").strip()
        authorized = datetime.fromisoformat(text)
        return (datetime.now(timezone.utc) - authorized).total_seconds() / 86400
    except (OSError, ValueError):
        return None


def disconnect(key="main") -> None:
    """Deletes the local token only. Nothing is deleted in the Gmail account.
    Supprime uniquement le jeton local. Rien n'est supprimé dans le compte Gmail.
    """
    for path in (token_path(key), _authorized_at_path(key), _folder(key) / "profile.json"):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def connect(key="main") -> "GmailProvider":
    service = build("gmail", "v1", credentials=load_credentials(key), cache_discovery=False)
    address = _fetch_address(service)
    saved = profile(key)
    if saved and saved["address"] != address:
        raise AuthError("The connected account has changed.")
    return GmailProvider(service, address)


def _fetch_address(service) -> str:
    return str(_run(service.users().getProfile(userId="me"))["emailAddress"])


# Request helper and errors / Outil de requête et erreurs

def _reason(error: HttpError) -> str:
    try:
        return str(json.loads(error.content)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return "no details"


def _run(request):
    """Executes a Gmail request and converts errors into AuthError / ProviderError.
    Exécute une requête Gmail et convertit les erreurs en AuthError / ProviderError.
    """
    try:
        return request.execute(num_retries=RETRIES)
    except HttpError as error:
        status = getattr(error.resp, "status", 0)
        reason = _reason(error)
        if status == 403 and re.search(r"\bproject\s+#?\d+\s+has been deleted\b", reason, re.I):
            raise ProjectDeletedError(
                "The Google Cloud project was deleted. Import the new OAuth JSON and reconnect."
            ) from error
        if status == 401 or (status == 403 and "insufficient" in reason.lower()):
            raise AuthError("Gmail refused the sign-in. Please reconnect.") from error
        raise ProviderError(f"Gmail error {status}: {reason}") from error
    except RefreshError as error:
        raise AuthError("The token expired or was revoked. Please reconnect.") from error
    except (OSError, TransportError, httplib2.HttpLib2Error) as error:
        raise ProviderError(f"Network error while contacting Gmail: {error}") from error


# Reading the body / Lecture du corps

class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        lines = "".join(self.parts).splitlines()
        return "\n".join(line.strip() for line in lines if line.strip())


def _extract(payload: dict, plain: list[str], html: list[str]) -> None:
    """Collects text parts recursively and skips attachments.
    Récupère les parties texte récursivement et ignore les pièces jointes.
    """
    if payload.get("filename"):
        return
    for part in payload.get("parts") or []:
        _extract(part, plain, html)
    data = (payload.get("body") or {}).get("data")
    if not data:
        return
    text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    mime = payload.get("mimeType", "")
    if mime == "text/plain":
        plain.append(text)
    elif mime == "text/html":
        html.append(text)


# Provider / Fournisseur

class GmailProvider(MailProvider):
    def __init__(self, service, account: str):
        # `service` is a Gmail API client (or a fake one in the tests).
        # `service` est un client de l'API Gmail (ou un faux dans les tests).
        self._service = service
        self._account = account
        self._labels: dict[str, str] | None = None  # lower-case name -> id

    @property
    def account(self) -> str:
        return self._account

    # Reading / Lecture

    def list_message_ids(
        self, limit: int, unread_only: bool = False, inbox_only: bool = True
    ) -> list[str]:
        ids = []
        for page in self.message_pages(unread_only, inbox_only, min(500, limit)):
            ids.extend(page)
            if len(ids) >= limit:
                break
        return ids[:limit]

    def message_pages(self, unread_only=False, inbox_only=True, size=500):
        query = BASE_QUERY
        if inbox_only:
            query += " in:inbox"
        if unread_only:
            query += " is:unread"

        page_token = None
        while True:
            response = _run(self._service.users().messages().list(
                userId="me",
                q=query,
                maxResults=size,
                pageToken=page_token,
            ))
            yield [m["id"] for m in response.get("messages", [])]
            page_token = response.get("nextPageToken")
            if not page_token:
                break

    def get_message(self, message_id: str) -> MailMessage:
        details = _run(self._service.users().messages().get(
            userId="me",
            id=message_id,
            format="metadata",
            metadataHeaders=["From", "Subject", "List-Unsubscribe", "Precedence"],
        ))
        headers = {
            h["name"].lower(): h["value"]
            for h in (details.get("payload") or {}).get("headers", [])
        }
        labels = details.get("labelIds", [])
        try:
            received = datetime.fromtimestamp(
                int(details["internalDate"]) / 1000, tz=timezone.utc
            ).isoformat()
        except (KeyError, ValueError):
            received = ""
        hint = next(
            (label.removeprefix("CATEGORY_") for label in labels if label.startswith("CATEGORY_")),
            None,
        )
        return MailMessage(
            id=message_id,
            sender=headers.get("from", ""),
            subject=headers.get("subject", ""),
            received_at=received,
            is_unread="UNREAD" in labels,
            in_inbox="INBOX" in labels,
            is_starred="STARRED" in labels,
            has_unsubscribe="list-unsubscribe" in headers
            or headers.get("precedence", "").lower() in ("bulk", "list"),
            provider_hint=hint,
        )

    def get_body(self, message_id: str) -> str:
        message = _run(self._service.users().messages().get(
            userId="me", id=message_id, format="full"
        ))
        plain: list[str] = []
        html: list[str] = []
        _extract(message.get("payload") or {}, plain, html)
        if plain:
            text = "\n".join(plain)
        elif html:
            parser = _HTMLText()
            for chunk in html:
                parser.feed(chunk)
            text = parser.text()
        else:
            text = ""
        return text.strip()[:MAX_BODY_CHARS]

    # Labels / Libellés

    @staticmethod
    def _check_label(name: str) -> None:
        upper = name.strip().upper()
        if upper in SYSTEM_LABELS or upper.startswith("CATEGORY_"):
            raise ProviderError(f"Refusing to modify the system label {name!r}.")

    def _label_cache(self) -> dict[str, str]:
        if self._labels is None:
            response = _run(self._service.users().labels().list(userId="me"))
            self._labels = {
                label["name"].lower(): label["id"] for label in response.get("labels", [])
            }
        return self._labels

    def _label_id(self, name: str, create: bool) -> str | None:
        cache = self._label_cache()
        key = name.lower()
        if key in cache:
            return cache[key]
        if not create:
            return None
        label = _run(self._service.users().labels().create(
            userId="me",
            body={"name": name, "labelListVisibility": "labelShow",
                  "messageListVisibility": "show"},
        ))
        cache[key] = label["id"]
        return label["id"]

    def _modify(self, message_id: str, add: list[str] | None = None,
                remove: list[str] | None = None) -> None:
        body: dict = {}
        if add:
            body["addLabelIds"] = add
        if remove:
            body["removeLabelIds"] = remove
        _run(self._service.users().messages().modify(userId="me", id=message_id, body=body))

    def add_label(self, message_id: str, label: str) -> None:
        self._check_label(label)
        self._modify(message_id, add=[self._label_id(label, create=True)])

    def remove_label(self, message_id: str, label: str) -> None:
        self._check_label(label)
        label_id = self._label_id(label, create=False)
        if label_id:  # unknown label: nothing to remove / libellé inconnu : rien à retirer
            self._modify(message_id, remove=[label_id])

    # Archive and read state / Archivage et statut lu

    def archive(self, message_id: str) -> None:
        self._modify(message_id, remove=["INBOX"])

    def unarchive(self, message_id: str) -> None:
        self._modify(message_id, add=["INBOX"])

    def mark_read(self, message_id: str) -> None:
        self._modify(message_id, remove=["UNREAD"])

    def mark_unread(self, message_id: str) -> None:
        self._modify(message_id, add=["UNREAD"])

    def mark_read_many(self, message_ids: Sequence[str]) -> None:
        ids = list(message_ids)
        for start in range(0, len(ids), BATCH_SIZE):
            _run(self._service.users().messages().batchModify(
                userId="me",
                body={"ids": ids[start:start + BATCH_SIZE], "removeLabelIds": ["UNREAD"]},
            ))
