"""Resumable mailbox scans. / Analyses de messagerie avec reprise."""

import json
from dataclasses import asdict

from mailsortr.actions import Proposal, _exclusive
from mailsortr.config import FALLBACK_ID
from mailsortr.providers.base import AuthError, MailMessage, ProviderError


class Scan:
    def __init__(self, storage, account):
        self.storage = storage
        self.account = account

    def discard(self):
        with self.storage._connect() as db:
            db.execute("DELETE FROM scans WHERE account=?", (self.account,))

    def status(self):
        with self.storage._connect() as db:
            row = db.execute("SELECT * FROM scans WHERE account=?", (self.account,)).fetchone()
            if not row:
                return None
            counts = dict(db.execute(
                "SELECT state, COUNT(*) FROM scan_items WHERE account=? GROUP BY state",
                (self.account,),
            ))
        total = sum(counts.values())
        return dict(total=total, done=total-counts.get("pending", 0), listed=bool(row["listed"]),
                    failed=counts.get("failed", 0), ready=counts.get("ready", 0),
                    skipped=row["skipped"], options=json.loads(row["options"]))

    def restore(self, config):
        valid = {c.id for c in config.all_categories}
        with self.storage._connect() as db:
            rows = db.execute("""
                SELECT proposal FROM scan_items i WHERE account=? AND state='ready'
                AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.account=i.account
                    AND a.gmail_id=i.gmail_id AND a.action_type='LABEL' AND a.status='DONE')
                ORDER BY i.rowid
            """, (self.account,))
            for row in rows:
                data = json.loads(row["proposal"])
                category = data["category_id"]
                yield Proposal(MailMessage(**data["message"]),
                               category if category in valid else FALLBACK_ID, True,
                               data.get("importance", "NORMAL"))

    def save(self, message_id, proposal):
        with self.storage._connect() as db:
            db.execute("""
                UPDATE scan_items SET state=?, proposal=? WHERE account=? AND gmail_id=?
            """, ("ready" if proposal else "failed",
                  json.dumps(asdict(proposal)) if proposal else None, self.account, message_id))

    def reconcile(self):
        with self.storage._connect() as db:
            db.execute("""
                UPDATE scan_items SET state='applied', proposal=NULL
                WHERE account=? AND state IN ('pending','ready') AND EXISTS (
                    SELECT 1 FROM actions a WHERE a.account=scan_items.account
                    AND a.gmail_id=scan_items.gmail_id AND a.action_type='LABEL' AND a.status='DONE')
            """, (self.account,))
            db.execute("""
                DELETE FROM scans WHERE account=? AND listed=1
                AND EXISTS (SELECT 1 FROM scan_items WHERE account=scans.account AND state='applied')
                AND NOT EXISTS (
                    SELECT 1 FROM scan_items WHERE account=? AND state IN ('pending','ready'))
            """, (self.account, self.account))

    def inventory(self, provider, options, ctx):
        limit = options["limit"]
        with self.storage._connect() as db:
            done = {r[0] for r in db.execute("""
                SELECT gmail_id FROM actions WHERE account=? AND action_type='LABEL' AND status='DONE'
            """, (self.account,))}
        seen = set()
        todo = []
        for page in provider.message_pages(options["unread"], options["scope"] != "all"):
            if ctx.cancelled():
                return
            for mid in page:
                if mid not in seen and mid not in done:
                    todo.append(mid)
                seen.add(mid)
                if limit and len(todo) >= limit:
                    break
            if limit and len(todo) >= limit:
                break
        # Commit the whole inventory together. / Valider la liste en une seule transaction.
        with self.storage._connect() as db:
            db.executemany("INSERT INTO scan_items(account,gmail_id) VALUES (?,?)",
                           ((self.account, mid) for mid in todo))
            db.execute("UPDATE scans SET listed=1, skipped=? WHERE account=?",
                       (len(seen)-len(todo), self.account))

    def steps(self, sorter, options, ctx, state):
        resume = options is None
        if options is not None:
            with self.storage._connect() as db:
                db.execute("DELETE FROM scans WHERE account=?", (self.account,))
                db.execute("INSERT INTO scans(account,options) VALUES (?,?)",
                           (self.account, json.dumps(options)))
            state.clear_proposals()
        info = self.status()
        if not info:
            raise ValueError("No saved scan.")
        options = info["options"]
        if not info["listed"]:
            self.inventory(sorter.provider, options, ctx)
            info = self.status()
        if resume and info["listed"]:
            self.reconcile()
            # Revisit stale AI suggestions only. / Revoir uniquement les suggestions IA périmées.
            with self.storage._connect() as db:
                db.execute("""
                    UPDATE scan_items SET state='pending', proposal=NULL
                    WHERE account=? AND state='ready' AND EXISTS (
                        SELECT 1 FROM classifications c
                        WHERE c.account=scan_items.account AND c.gmail_id=scan_items.gmail_id
                          AND c.corrected=0 AND c.rules<>?)
                """, (self.account, sorter.rules))
            info = self.status()
            if not info:
                state.clear_proposals()
                return
        state.set_proposals(self.restore(sorter.config))
        yield info["done"], info["total"]
        with self.storage._connect() as db:
            pending = db.execute("""
                SELECT gmail_id FROM scan_items WHERE account=? AND state='pending' ORDER BY rowid
            """, (self.account,)).fetchall()
        for index, row in enumerate(pending, info["done"] + 1):
            if ctx.cancelled():
                break
            mid = row["gmail_id"]
            try:
                proposal = sorter.classify_one(mid, not options["fresh"])
            except AuthError:
                raise
            except ProviderError:
                proposal = None
            self.save(mid, proposal)
            if proposal:
                state.replace_proposal(proposal)
            yield index, info["total"]


def run_scans(boxes, options, ctx):
    """One message per mailbox per round. / Un message par boîte à chaque tour."""
    progress = {}
    streams = {}
    with _exclusive():
        for key, box in boxes.items():
            sorter = box.sorter()
            scan = box.scan()
            if options is None and not scan.status():
                continue
            streams[key] = scan.steps(sorter, options, ctx, box)
        while streams:
            for key, stream in list(streams.items()):
                point = next(stream, None)
                if point is None:
                    del streams[key]
                    continue
                progress[key] = point
                ctx.progress(sum(n for n, _ in progress.values()), sum(t for _, t in progress.values()))
                ctx.message(json.dumps(progress))
            if ctx.cancelled():
                break
    summaries = [box.scan().status() or {} for box in boxes.values()]
    return dict(count=sum(box.proposal_count() for box in boxes.values()),
                skipped=sum(item.get("skipped", 0) for item in summaries),
                failed=sum(item.get("failed", 0) for item in summaries), cancelled=ctx.cancelled())
