"""Checks that an installation is complete: bundled files, libraries and web server.
Vérifie qu'une installation est complète : fichiers embarqués, bibliothèques et serveur web.

Meant for the packaged application, where a missing file only shows up when it is needed.
Destiné à l'application empaquetée, où un fichier manquant ne se voit qu'au moment où on en a besoin.
"""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path
from typing import Callable

REQUIRED_PAGE_FILES = ("index.html", "app.js", "style.css", "i18n/en.json", "i18n/fr.json")


def _page_files() -> str:
    from mailsortr.web.app import STATIC_DIR

    missing = [name for name in REQUIRED_PAGE_FILES if not (STATIC_DIR / name).is_file()]
    if missing:
        raise FileNotFoundError(f"missing in {STATIC_DIR}: {', '.join(missing)}")
    return str(STATIC_DIR)


def _default_config() -> str:
    from mailsortr.config import parse_config
    from mailsortr.defaults import default_config

    for language in ("en", "fr"):
        parse_config(default_config(language))
    return ""


def _gmail_api_description() -> str:
    import httplib2
    from googleapiclient.discovery import build

    # Builds the Gmail client from the bundled description, with no network access.
    # Construit le client Gmail à partir de la description embarquée, sans accès réseau.
    service = build(
        "gmail", "v1", http=httplib2.Http(), cache_discovery=False, static_discovery=True
    )
    service.users()
    return ""


def _certificates() -> str:
    import certifi

    path = Path(certifi.where())
    if not path.is_file():
        raise FileNotFoundError(str(path))
    return ""


def _web_server() -> str:
    """Starts a real server on a free port and fetches the page and a translation file.
    Démarre un vrai serveur sur un port libre et récupère la page et un fichier de traduction.
    """
    import requests
    import waitress

    from mailsortr.storage import Storage
    from mailsortr.web.app import AppState, create_app
    from mailsortr.web.server import HOST, find_free_port

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        state = AppState(
            config_path=Path(folder) / "config.yaml",
            storage=Storage(Path(folder) / "history.sqlite"),
        )
        port = find_free_port()
        server = waitress.create_server(create_app(state), host=HOST, port=port)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        session = requests.Session()
        session.trust_env = False  # ignore any system proxy / ignorer tout proxy du système
        session.headers["Connection"] = "close"
        base = f"http://{HOST}:{port}"
        try:
            page = session.get(f"{base}/", params={"t": state.token}, timeout=10)
            if page.status_code != 200:
                raise RuntimeError(f"the page answered {page.status_code}")
            session.get(f"{base}/static/i18n/fr.json", timeout=10).json()
        finally:
            session.close()
            # Finish pending requests before closing the socket.
            # Terminer les requêtes en cours avant de fermer la socket.
            server.task_dispatcher.shutdown()
            server.close()
            thread.join(5)
    return ""


CHECKS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("web page files", _page_files),
    ("default configuration", _default_config),
    ("Gmail API description", _gmail_api_description),
    ("TLS certificates", _certificates),
    ("local web server", _web_server),
)


def run_checks() -> list[tuple[str, bool, str]]:
    """Returns (name, passed, detail) for each check. Never raises.
    Retourne (nom, réussi, détail) pour chaque vérification. Ne lève jamais d'exception.
    """
    results = []
    for name, check in CHECKS:
        try:
            results.append((name, True, check()))
        except Exception as error:  # a broken installation can fail in many ways / une installation cassée peut échouer de nombreuses façons
            results.append((name, False, f"{type(error).__name__}: {error}"))
    return results
