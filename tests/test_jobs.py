# Tests for the background job manager. / Tests du gestionnaire de tâches en arrière-plan.
import threading
import time

import pytest

from mailsortr.actions import BusyError
from mailsortr.classifier.ollama_client import OllamaError
from mailsortr.providers.base import AuthError, ProviderError
from mailsortr.web.jobs import JobManager, error_code


def test_job_reports_progress_and_result():
    jobs = JobManager()

    def work(ctx):
        ctx.message("working")
        ctx.progress(2, 4)
        return {"count": 4}

    jobs.start("sort", work)
    jobs.wait(5)
    snapshot = jobs.snapshot()
    assert snapshot["state"] == "done"
    assert (snapshot["done"], snapshot["total"]) == (2, 4)
    assert snapshot["result"] == {"count": 4}
    assert snapshot["message"] == "working"


def test_only_one_job_at_a_time():
    jobs = JobManager()
    release = threading.Event()
    jobs.start("a", lambda ctx: release.wait(5))
    with pytest.raises(BusyError):
        jobs.start("b", lambda ctx: None)
    release.set()
    jobs.wait(5)
    jobs.start("b", lambda ctx: None)  # allowed again / de nouveau possible
    jobs.wait(5)
    assert jobs.snapshot()["kind"] == "b"


def test_errors_get_a_code():
    assert error_code(AuthError("x")) == "auth"
    assert error_code(ProviderError("x")) == "provider"
    assert error_code(OllamaError("x")) == "ollama"
    assert error_code(ValueError("x")) == "invalid"
    assert error_code(KeyError("x")) == "internal"


def test_failed_job_keeps_its_code_and_hides_internal_details():
    jobs = JobManager()

    def expired(ctx):
        raise AuthError("expired")

    jobs.start("x", expired)
    jobs.wait(5)
    snapshot = jobs.snapshot()
    assert snapshot["state"] == "failed" and snapshot["error_code"] == "auth"

    def crash(ctx):
        raise KeyError(r"secret C:\Users\someone")

    jobs.start("y", crash)
    jobs.wait(5)
    snapshot = jobs.snapshot()
    assert snapshot["error_code"] == "internal"
    assert "secret" not in snapshot["error"]


def test_cancel_flag_reaches_the_work():
    jobs = JobManager()
    started = threading.Event()

    def work(ctx):
        started.set()
        while not ctx.cancelled():
            time.sleep(0.01)
        return {"cancelled": True}

    jobs.start("sort", work)
    assert started.wait(5)
    assert jobs.cancel() is True
    jobs.wait(5)
    assert jobs.snapshot()["state"] == "cancelled"
    assert jobs.cancel() is False  # nothing is running any more / plus rien en cours