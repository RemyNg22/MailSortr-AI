"""Runs one long operation at a time in the background, with progress and cancel.
Exécute une longue opération à la fois en arrière-plan, avec progression et annulation.

The web page starts a job, then polls its state: every request stays short.
La page web lance une tâche puis interroge son état : chaque requête reste courte.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from mailsortr.actions import BusyError
from mailsortr.classifier.ollama_client import OllamaError
from mailsortr.config import ConfigError
from mailsortr.providers.base import AuthError, ProjectDeletedError, ProviderError

log = logging.getLogger(__name__)

RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"


def error_code(error: BaseException) -> str:
    """Short code the page translates into a message for the user.
    Code court que la page traduit en message pour l'utilisateur.
    """
    if isinstance(error, ProjectDeletedError):
        return "project_deleted"
    if isinstance(error, AuthError):       # must come before ProviderError / doit précéder ProviderError
        return "auth"
    if isinstance(error, ProviderError):
        return "provider"
    if isinstance(error, OllamaError):
        return "ollama"
    if isinstance(error, BusyError):
        return "busy"
    if isinstance(error, ConfigError):     # must come before ValueError / doit précéder ValueError
        return "config"
    if isinstance(error, ValueError):
        return "invalid"
    return "internal"


def public_message(error: BaseException, code: str) -> str:
    """Unexpected errors do not show their details (they can contain file paths).
    Les erreurs imprévues n'affichent pas leur détail (il peut contenir des chemins de fichiers).
    """
    if code == "internal":
        return "Unexpected error. The details are in the console."
    return str(error)


class Job:
    def __init__(self, job_id: int, kind: str):
        self.id = job_id
        self.kind = kind
        self.state = RUNNING
        self.done = 0
        self.total = 0
        self.message = ""
        self.result: Any = None
        self.error: str | None = None
        self.error_code: str | None = None
        self.cancel_event = threading.Event()
        self.started_at = time.time()
        self.finished_at: float | None = None


class JobContext:
    """What a running job can use: report progress, check for cancellation.
    Ce qu'une tâche en cours peut utiliser : signaler sa progression, vérifier l'annulation.
    """

    def __init__(self, job: Job, lock: threading.Lock):
        self._job = job
        self._lock = lock

    def progress(self, done: int, total: int) -> None:
        with self._lock:
            self._job.done = done
            self._job.total = total

    def message(self, text: str) -> None:
        with self._lock:
            self._job.message = text

    def cancelled(self) -> bool:
        return self._job.cancel_event.is_set()


class JobManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._job: Job | None = None
        self._thread: threading.Thread | None = None
        self._counter = 0

    def start(self, kind: str, work: Callable[[JobContext], Any]) -> int:
        """Starts a job. Raises BusyError if one is already running.
        Démarre une tâche. Lève BusyError si une tâche est déjà en cours.
        """
        with self._lock:
            if self._job is not None and self._job.state == RUNNING:
                raise BusyError("Another operation is already running. Wait for it to finish.")
            self._counter += 1
            job = Job(self._counter, kind)
            self._job = job
            self._thread = threading.Thread(target=self._run, args=(job, work), daemon=True)
            self._thread.start()
        return job.id

    def _run(self, job: Job, work: Callable[[JobContext], Any]) -> None:
        context = JobContext(job, self._lock)
        try:
            result = work(context)
            with self._lock:
                job.result = result
                stopped = isinstance(result, dict) and result.get("cancelled")
                job.state = CANCELLED if stopped else DONE
        except Exception as error:  # a job must never crash the server / une tâche ne doit jamais planter le serveur
            code = error_code(error)
            if code == "internal":
                log.exception("Unexpected error in job %s", job.kind)
            with self._lock:
                job.state = FAILED
                job.error_code = code
                job.error = public_message(error, code)
        finally:
            with self._lock:
                job.finished_at = time.time()

    def is_running(self) -> bool:
        with self._lock:
            return self._job is not None and self._job.state == RUNNING

    def cancel(self, job_id: int | None = None) -> bool:
        """Asks the running job to stop after the current item.
        Demande à la tâche en cours de s'arrêter après l'élément en cours.
        """
        with self._lock:
            if (self._job is not None and self._job.state == RUNNING
                    and (job_id is None or self._job.id == job_id)):
                self._job.cancel_event.set()
                return True
            return False

    def snapshot(self) -> dict | None:
        with self._lock:
            job = self._job
            if job is None:
                return None
            return {
                "id": job.id,
                "kind": job.kind,
                "state": job.state,
                "done": job.done,
                "total": job.total,
                "message": job.message,
                "result": job.result,
                "error": job.error,
                "error_code": job.error_code,
                "cancel_requested": job.cancel_event.is_set(),
            }

    def wait(self, timeout: float | None = None) -> None:
        """Waits for the current job to end (used by the tests).
        Attend la fin de la tâche en cours (utilisé par les tests).
        """
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
