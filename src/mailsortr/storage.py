"""Local history database: classifications, runs and actions (the basis of undo).
Base de données locale d'historique : classifications, passages et actions (base de l'annulation).

This module never talks to Gmail or Ollama. Mail bodies and tokens are never stored here.
Ce module ne communique jamais avec Gmail ni Ollama. Les corps de mails et les jetons ne sont jamais stockés ici.
"""

from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from platformdirs import user_data_path
from mailsortr.config import APP_NAME

SCHEMA_VERSION = 2
MAX_TEXT = 300  # sender and subject are truncated / expéditeur et objet sont tronqués

# Action types / Types d'action
LABEL = "LABEL"
ARCHIVE = "ARCHIVE"
MARK_READ = "MARK_READ"
ACTION_TYPES = (LABEL, ARCHIVE, MARK_READ)

# Run modes / Modes de passage
MODES = ("sort", "sort_archive", "mark_read")

# Action states / États d'une action
PENDING = "PENDING"        # written before the Gmail call / écrite avant l'appel à Gmail
DONE = "DONE"              # confirmed by Gmail / confirmée par Gmail
FAILED = "FAILED"
SIMULATED = "SIMULATED"    # simulation: nothing changed in Gmail / simulation : rien n'a changé dans Gmail
UNDONE = "UNDONE"
UNDOABLE = (PENDING, DONE)  # PENDING included: the outcome is unknown after a crash

# Run states / États d'un passage
RUNNING = "RUNNING"
FINISHED = "FINISHED"
CANCELLED = "CANCELLED"
INTERRUPTED = "INTERRUPTED"
RUN_FAILED = "FAILED"

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    account TEXT PRIMARY KEY,
    options TEXT NOT NULL,
    listed INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scan_items (
    account TEXT NOT NULL REFERENCES scans(account) ON DELETE CASCADE,
    gmail_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    proposal TEXT,
    PRIMARY KEY (account, gmail_id)
);
CREATE INDEX IF NOT EXISTS idx_scan_items ON scan_items(account, state);

CREATE TABLE IF NOT EXISTS classifications (
    account     TEXT NOT NULL,
    gmail_id    TEXT NOT NULL,
    category_id TEXT NOT NULL,
    model       TEXT NOT NULL,
    sender      TEXT NOT NULL DEFAULT '',
    subject     TEXT NOT NULL DEFAULT '',
    corrected   INTEGER NOT NULL DEFAULT 0,
    importance  TEXT NOT NULL DEFAULT 'NORMAL',
    rules       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (account, gmail_id)
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account     TEXT NOT NULL,
    mode        TEXT NOT NULL CHECK (mode IN ('sort', 'sort_archive', 'mark_read')),
    simulate    INTEGER NOT NULL,
    status      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    account     TEXT NOT NULL,
    gmail_id    TEXT NOT NULL,
    action_type TEXT NOT NULL CHECK (action_type IN ('LABEL', 'ARCHIVE', 'MARK_READ')),
    category_id TEXT,
    details     TEXT,
    status      TEXT NOT NULL,
    error       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actions_run ON actions(run_id);
CREATE INDEX IF NOT EXISTS idx_actions_mail ON actions(account, gmail_id, action_type);
"""


class StorageError(RuntimeError):
    """The history database cannot be used. / La base d'historique est inutilisable."""


def default_db_path() -> Path:
    """Returns the history file path in the user's data folder.
    Retourne le chemin du fichier d'historique dans le dossier de données de l'utilisateur.
    """
    return user_data_path(APP_NAME, appauthor=False) / "history.sqlite"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _short(text: str | None) -> str:
    return (text or "")[:MAX_TEXT]


class Storage:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # Connection / Connexion

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One connection per operation: safe with the multi-threaded web server.
        Une connexion par opération : compatible avec le serveur web multi-threads.
        """
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _init_schema(self) -> None:
        with self._connect() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise StorageError(
                    "This history file was created by a newer version of MailSortr AI."
                )
            connection.executescript(SCHEMA)
            if version < 2:
                connection.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in connection.execute("PRAGMA table_info(classifications)")}
                if "importance" not in columns:
                    connection.execute("ALTER TABLE classifications ADD COLUMN importance TEXT NOT NULL DEFAULT 'NORMAL'")
                if "rules" not in columns:
                    connection.execute("ALTER TABLE classifications ADD COLUMN rules TEXT NOT NULL DEFAULT ''")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_corrections "
                               "ON classifications(account, sender, updated_at) WHERE corrected=1")
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # Classifications / Classifications

    def save_classification(
        self,
        account: str,
        gmail_id: str,
        category_id: str,
        model: str,
        sender: str = "",
        subject: str = "",
        corrected: bool = False,
        importance: str = "NORMAL",
        rules: str = "",
    ) -> None:
        """Saves a category. A user correction is never overwritten by the AI.
        Enregistre une catégorie. Une correction de l'utilisateur n'est jamais écrasée par l'IA.
        """
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO classifications
                    (account, gmail_id, category_id, model, sender, subject,
                     corrected, created_at, updated_at, importance, rules)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, gmail_id) DO UPDATE SET
                    category_id = excluded.category_id,
                    model       = excluded.model,
                    sender      = excluded.sender,
                    subject     = excluded.subject,
                    corrected   = excluded.corrected,
                    importance  = excluded.importance,
                    rules       = excluded.rules,
                    updated_at  = excluded.updated_at
                WHERE classifications.corrected = 0 OR excluded.corrected = 1
                """,
                (account, gmail_id, category_id, model, _short(sender), _short(subject),
                 int(corrected), now, now, importance, rules),
            )

    def correction_examples(self, account, sender):
        if not sender:
            return []
        with self._connect() as db:
            rows = db.execute("""
                SELECT subject, category_id FROM classifications
                WHERE account=? AND sender=? AND corrected=1
                ORDER BY updated_at DESC LIMIT 3
            """, (account, _short(sender)))
            return [(row[0][:100], row[1]) for row in rows if row[0]]

    def get_classification(self, account: str, gmail_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM classifications WHERE account = ? AND gmail_id = ?",
                (account, gmail_id),
            ).fetchone()
        return dict(row) if row else None

    # Runs / Passages

    def start_run(self, account: str, mode: str, simulate: bool) -> int:
        if mode not in MODES:
            raise ValueError(f"Unknown mode: {mode}")
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO runs (account, mode, simulate, status, started_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (account, mode, int(simulate), RUNNING, _now()),
            )
            return int(cursor.lastrowid)

    def finish_run(self, run_id: int, status: str = FINISHED) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE runs SET status = ?, finished_at = ? WHERE id = ?",
                (status, _now(), run_id),
            )

    def close_stale_runs(self) -> int:
        """Marks runs left in RUNNING (app closed mid-run) as INTERRUPTED.
        Marque INTERRUPTED les passages restés en RUNNING (appli fermée en cours de route).
        """
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE runs SET status = ?, finished_at = ? WHERE status = ?",
                (INTERRUPTED, _now(), RUNNING),
            )
            return cursor.rowcount

    def get_run(self, run_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def dashboard(self, account=None) -> dict:
        """Local activity across all runs. / Activité locale de tout l'historique."""
        with self._connect() as db:
            counts = db.execute("""
                SELECT account, action_type, category_id, COUNT(*) AS n FROM actions
                WHERE id IN (
                    SELECT MAX(a.id) FROM actions a JOIN runs r ON r.id=a.run_id
                    WHERE (? IS NULL OR a.account=?) AND a.status='DONE' AND r.simulate=0
                      AND a.action_type IN ('LABEL', 'ARCHIVE')
                    GROUP BY a.account, a.gmail_id, a.action_type
                ) GROUP BY account, action_type, category_id
            """, (account, account))
            boxes = {}
            categories = {}
            for address, action, category, n in counts:
                box = boxes.setdefault(address, {"sorted": 0, "archived": 0})
                if action == "LABEL":
                    box["sorted"] += n
                    key = category or "UNSURE"
                    categories[key] = categories.get(key, 0) + n
                else:
                    box["archived"] += n

            scans = db.execute("""
                WITH items AS (
                    SELECT i.account, i.state,
                        CASE WHEN i.state='ready' AND NOT EXISTS (
                            SELECT 1 FROM actions a WHERE a.account=i.account
                            AND a.gmail_id=i.gmail_id AND a.action_type='LABEL' AND a.status='DONE'
                        ) THEN COALESCE(json_extract(i.proposal, '$.importance'), 'NORMAL') END AS priority
                    FROM scan_items i WHERE (? IS NULL OR i.account=?)
                )
                SELECT s.account, s.listed, COUNT(i.state) AS total,
                       COUNT(CASE WHEN i.state!='pending' THEN 1 END) AS done,
                       COUNT(CASE WHEN i.state='failed' THEN 1 END) AS failed,
                       COUNT(priority) AS ready,
                       COUNT(CASE WHEN priority='CRITICAL' THEN 1 END) AS critical,
                       COUNT(CASE WHEN priority='IMPORTANT' THEN 1 END) AS important
                FROM scans s LEFT JOIN items i ON i.account=s.account
                WHERE (? IS NULL OR s.account=?) GROUP BY s.account
            """, (account, account, account, account)).fetchall()
            days = db.execute("""
                SELECT date(created_at, 'localtime') AS day, COUNT(DISTINCT actions.account || char(0) || gmail_id) AS n
                FROM actions JOIN runs ON runs.id = actions.run_id
                WHERE (? IS NULL OR runs.account=?) AND actions.status='DONE' AND runs.simulate=0 AND action_type='LABEL'
                  AND date(created_at, 'localtime') >= date('now', 'localtime', '-89 days')
                GROUP BY day
            """, (account, account)).fetchall()
            recent = db.execute("""
                SELECT r.account, r.started_at, r.mode, r.status, COUNT(DISTINCT a.gmail_id) AS emails
                FROM runs r LEFT JOIN actions a ON a.run_id=r.id AND a.status='DONE'
                WHERE (? IS NULL OR r.account=?) AND r.simulate=0 GROUP BY r.id ORDER BY r.id DESC LIMIT 3
            """, (account, account)).fetchall()
        return {
            "sorted": sum(box["sorted"] for box in boxes.values()),
            "archived": sum(box["archived"] for box in boxes.values()),
            "accounts": boxes, "categories": categories,
            "scans": {row["account"]: dict(row) for row in scans},
            "daily": {row["day"]: row["n"] for row in days},
            "recent": [dict(row) for row in recent],
        }

    def list_runs(self, limit: int = 50, account=None) -> list[dict]:
        """Latest runs first, with counters for the history screen.
        Passages les plus récents d'abord, avec des compteurs pour l'écran d'historique.
        """
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT r.*,
                  (SELECT COUNT(*) FROM actions a WHERE a.run_id = r.id
                     AND a.status IN ('PENDING', 'DONE')) AS applied,
                  (SELECT COUNT(*) FROM actions a WHERE a.run_id = r.id
                     AND a.status = 'UNDONE') AS undone,
                  (SELECT COUNT(*) FROM actions a WHERE a.run_id = r.id
                     AND a.status = 'FAILED') AS failed
                FROM runs r WHERE (? IS NULL OR r.account=?) ORDER BY r.id DESC LIMIT ?
                """,
                (account, account, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # Actions / Actions

    def record_action(
        self,
        run_id: int,
        account: str,
        gmail_id: str,
        action_type: str,
        category_id: str | None = None,
        details: str | None = None,
    ) -> int:
        """Records an action BEFORE the Gmail call. Returns its id.
        Enregistre une action AVANT l'appel à Gmail. Retourne son identifiant.

        In a simulated run, the action is stored as SIMULATED (never undoable).
        Dans un passage simulé, l'action est stockée comme SIMULATED (jamais annulable).
        """
        if action_type not in ACTION_TYPES:
            raise ValueError(f"Unknown action type: {action_type}")
        now = _now()
        with self._connect() as connection:
            run = connection.execute(
                "SELECT simulate FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run is None:
                raise ValueError(f"Unknown run: {run_id}")
            status = SIMULATED if run["simulate"] else PENDING
            cursor = connection.execute(
                """
                INSERT INTO actions
                    (run_id, account, gmail_id, action_type, category_id, details,
                     status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, account, gmail_id, action_type, category_id, details, status, now, now),
            )
            return int(cursor.lastrowid)

    def complete_action(self, action_id: int) -> None:
        """PENDING -> DONE once Gmail confirmed. Other states are left untouched.
        PENDING -> DONE une fois Gmail confirmé. Les autres états ne sont pas modifiés.
        """
        with self._connect() as connection:
            connection.execute(
                "UPDATE actions SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                (DONE, _now(), action_id, PENDING),
            )

    def fail_action(self, action_id: int, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE actions SET status = ?, error = ?, updated_at = ? "
                "WHERE id = ? AND status = ?",
                (FAILED, _short(error), _now(), action_id, PENDING),
            )

    def mark_undone(self, action_id: int) -> bool:
        """Marks an action as undone. Returns False if it was not undoable.
        Marque une action comme annulée. Retourne False si elle n'était pas annulable.
        """
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE actions SET status = ?, updated_at = ? "
                "WHERE id = ? AND status IN (?, ?)",
                (UNDONE, _now(), action_id, *UNDOABLE),
            )
            return cursor.rowcount > 0

    def undoable_actions(self, run_id: int) -> list[dict]:
        """Actions to reverse, newest first (reverse order of execution).
        Actions à annuler, les plus récentes d'abord (ordre inverse de l'exécution).
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM actions WHERE run_id = ? AND status IN (?, ?) ORDER BY id DESC",
                (run_id, *UNDOABLE),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_actions(self, run_id: int) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT a.*, c.sender, c.subject FROM actions a "
                "LEFT JOIN classifications c "
                "ON c.account = a.account AND c.gmail_id = a.gmail_id "
                "WHERE a.run_id = ? ORDER BY a.id",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def already_done(self, account: str, gmail_id: str, action_type: str) -> bool:
        """True if this action was already applied (and not undone) on this mail.
        Vrai si cette action a déjà été appliquée (et non annulée) sur ce mail.
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM actions WHERE account = ? AND gmail_id = ? "
                "AND action_type = ? AND status = ? LIMIT 1",
                (account, gmail_id, action_type, DONE),
            ).fetchone()
        return row is not None

    # Privacy / Confidentialité

    def purge_history(self) -> None:
        """Deletes all stored history. Gmail is not touched.
        Supprime tout l'historique stocké. Gmail n'est pas modifié.
        """
        with self._connect() as connection:
            connection.execute("DELETE FROM actions")
            connection.execute("DELETE FROM runs")
            connection.execute("DELETE FROM classifications")
            connection.execute("DELETE FROM scans")
