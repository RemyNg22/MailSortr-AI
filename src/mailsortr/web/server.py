"""Starts the local web server and opens the page in the browser.
Démarre le serveur web local et ouvre la page dans le navigateur.
"""

from __future__ import annotations

import socket
import threading
import webbrowser
from pathlib import Path

import waitress

from mailsortr.web.app import AppState, create_app

HOST = "127.0.0.1"  # this computer only / cet ordinateur uniquement


def find_free_port() -> int:
    """Asks the system for an unused port.
    Demande au système un port inutilisé.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def run(config_path: Path | None = None, port: int | None = None, open_browser: bool = True) -> None:
    state = AppState(config_path=config_path)
    app = create_app(state)
    port = port or find_free_port()
    url = f"http://{HOST}:{port}/?t={state.token}"

    print("MailSortr AI is running. Keep this window open while you use it.")
    print(f"If your browser does not open, copy this address into it:\n{url}")
    print("Press Ctrl+C to stop.")

    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        waitress.serve(app, host=HOST, port=port, threads=8)
    except OSError as error:
        raise ValueError(f"Cannot listen on port {port}: {error}") from error
    except KeyboardInterrupt:
        print("Stopped.")