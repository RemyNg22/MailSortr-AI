# Tests for the history database, using a temporary file.
# Tests de la base d'historique, avec un fichier temporaire.
import pytest

from mailsortr.storage import (
    ARCHIVE,
    DONE,
    FAILED,
    INTERRUPTED,
    LABEL,
    PENDING,
    SIMULATED,
    Storage,
)

ACCOUNT = "me@example.com"


@pytest.fixture
def db(tmp_path):
    return Storage(tmp_path / "test.sqlite")


def test_dashboard_counts_completed_emails_only(db):
    assert db.dashboard() == {
        "sorted": 0, "archived": 0, "daily": {}, "recent": [],
        "accounts": {}, "categories": {}, "scans": {},
    }
    run = db.start_run(ACCOUNT, "sort_archive", False)
    for action in (LABEL, ARCHIVE):
        db.complete_action(db.record_action(run, ACCOUNT, "m1", action))
    undone = db.record_action(run, ACCOUNT, "m2", LABEL)
    db.complete_action(undone)
    db.mark_undone(undone)
    db.record_action(run, ACCOUNT, "m3", LABEL)
    db.finish_run(run)
    simulated = db.start_run(ACCOUNT, "sort", True)
    db.record_action(simulated, ACCOUNT, "m4", LABEL)
    summary = db.dashboard()
    assert summary["sorted"] == summary["archived"] == 1
    assert sum(summary["daily"].values()) == 1
    assert [row["emails"] for row in summary["recent"]] == [1]


def test_classification_is_updated(db):
    db.save_classification(ACCOUNT, "m1", "BANK", "qwen3:4b", "a@b.c", "Statement")
    db.save_classification(ACCOUNT, "m1", "PROMO", "qwen3:4b", "a@b.c", "Statement")
    assert db.get_classification(ACCOUNT, "m1")["category_id"] == "PROMO"


def test_user_correction_is_not_overwritten_by_ai(db):
    # A correction made by the user must survive a new AI run.
    # Une correction faite par l'utilisateur doit survivre à un nouveau tri par l'IA.
    db.save_classification(ACCOUNT, "m1", "PROMO", "qwen3:4b")
    db.save_classification(ACCOUNT, "m1", "BANK", "user", corrected=True)
    db.save_classification(ACCOUNT, "m1", "PROMO", "qwen3:4b")
    row = db.get_classification(ACCOUNT, "m1")
    assert row["category_id"] == "BANK"
    assert row["corrected"] == 1


def test_simulated_actions_are_never_undoable(db):
    run = db.start_run(ACCOUNT, "sort", simulate=True)
    action = db.record_action(run, ACCOUNT, "m1", LABEL, "BANK")
    db.complete_action(action)  # must not change a simulated action / ne doit pas modifier une action simulée
    assert db.list_actions(run)[0]["status"] == SIMULATED
    assert db.undoable_actions(run) == []


def test_action_lifecycle_and_undo_order(db):
    run = db.start_run(ACCOUNT, "sort_archive", simulate=False)
    first = db.record_action(run, ACCOUNT, "m1", LABEL, "PROMO")
    second = db.record_action(run, ACCOUNT, "m1", ARCHIVE, "PROMO")
    db.complete_action(first)
    db.complete_action(second)
    # Newest first: the archive is reversed before the label.
    # Plus récent d'abord : l'archivage est annulé avant le libellé.
    assert [a["id"] for a in db.undoable_actions(run)] == [second, first]
    assert db.mark_undone(second) is True
    assert db.mark_undone(second) is False  # already undone / déjà annulée
    assert [a["id"] for a in db.undoable_actions(run)] == [first]


def test_pending_action_is_undoable_after_a_crash(db):
    # PENDING means the Gmail result is unknown: undo must still cover it.
    # PENDING signifie que le résultat côté Gmail est inconnu : l'annulation doit le couvrir.
    run = db.start_run(ACCOUNT, "sort", simulate=False)
    action = db.record_action(run, ACCOUNT, "m1", LABEL, "BANK")
    assert db.list_actions(run)[0]["status"] == PENDING
    assert [a["id"] for a in db.undoable_actions(run)] == [action]


def test_failed_action_is_not_undoable(db):
    run = db.start_run(ACCOUNT, "sort", simulate=False)
    action = db.record_action(run, ACCOUNT, "m1", LABEL, "BANK")
    db.fail_action(action, "Gmail error")
    assert db.list_actions(run)[0]["status"] == FAILED
    assert db.undoable_actions(run) == []


def test_stale_runs_are_closed(db):
    run = db.start_run(ACCOUNT, "sort", simulate=False)
    assert db.close_stale_runs() == 1
    assert db.get_run(run)["status"] == INTERRUPTED


def test_already_done_ignores_undone_actions(db):
    run = db.start_run(ACCOUNT, "sort", simulate=False)
    action = db.record_action(run, ACCOUNT, "m1", LABEL, "BANK")
    assert db.already_done(ACCOUNT, "m1", LABEL) is False  # still pending / encore en attente
    db.complete_action(action)
    assert db.already_done(ACCOUNT, "m1", LABEL) is True
    db.mark_undone(action)
    assert db.already_done(ACCOUNT, "m1", LABEL) is False


def test_invalid_values_are_rejected(db):
    run = db.start_run(ACCOUNT, "sort", simulate=False)
    with pytest.raises(ValueError):
        db.record_action(run, ACCOUNT, "m1", "DELETE")
    with pytest.raises(ValueError):
        db.start_run(ACCOUNT, "delete_everything", simulate=False)


def test_purge_removes_everything(db):
    run = db.start_run(ACCOUNT, "sort", simulate=False)
    db.record_action(run, ACCOUNT, "m1", LABEL, "BANK")
    db.save_classification(ACCOUNT, "m1", "BANK", "qwen3:4b")
    db.purge_history()
    assert db.list_runs() == []
    assert db.get_classification(ACCOUNT, "m1") is None


def test_dashboard_multiple_accounts_and_priorities(db):
    other = "second@example.com"
    for address, category in [(ACCOUNT, "OLD"), (ACCOUNT, "CUSTOM"), (other, "BANK")]:
        run = db.start_run(address, "sort", False)
        for _ in range(2):
            db.complete_action(db.record_action(run, address, "same", LABEL, category))
        db.finish_run(run)
    with db._connect() as conn:
        conn.execute("INSERT INTO scans(account, options, listed) VALUES (?, '{}', 1)", (ACCOUNT,))
        conn.executemany(
            "INSERT INTO scan_items VALUES (?, ?, ?, ?)",
            [(ACCOUNT, mid, "ready", '{"importance":"' + level + '"}') for mid, level in
             [("same", "IMPORTANT"), ("a", "IMPORTANT"), ("b", "CRITICAL")]]
            + [(ACCOUNT, "c", "ready", "{}"), (ACCOUNT, "d", "pending", None)],
        )
    summary = db.dashboard()
    assert summary["categories"] == {"CUSTOM": 1, "BANK": 1}
    assert summary["sorted"] == 2
    assert summary["accounts"][ACCOUNT]["sorted"] == 1
    scan = summary["scans"][ACCOUNT]
    assert (scan["ready"], scan["critical"], scan["important"]) == (3, 1, 1)
    assert (scan["done"], scan["total"]) == (4, 5)
    assert db.dashboard(other)["scans"] == {}
    assert db.dashboard(other)["categories"] == {"BANK": 1}
