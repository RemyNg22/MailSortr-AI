# Tests for the core logic, with a fake provider and a fake AI (no Gmail, no Ollama).
# Tests de la logique centrale, avec un faux fournisseur et une fausse IA (ni Gmail, ni Ollama).
from dataclasses import replace
from mailsortr.classifier.prompt import Decision

import pytest

from mailsortr.actions import BusyError, Sorter
from mailsortr.classifier.ollama_client import OllamaError
from mailsortr.config import parse_config
from mailsortr.providers.base import AuthError, MailMessage, MailProvider, ProviderError
from mailsortr.storage import Storage

MESSAGES = [
    MailMessage(id="m1", sender="bank@x.com", subject="Statement"),
    MailMessage(id="m2", sender="shop@x.com", subject="Sale", is_unread=True),
    MailMessage(id="m3", sender="shop@x.com", subject="Star sale", is_starred=True),
    MailMessage(id="m4", sender="who@x.com", subject="Weird"),
]
ANSWERS = {"Statement": "BANK", "Sale": "PROMO", "Star sale": "PROMO", "Weird": "UNSURE"}


class FakeProvider(MailProvider):
    """In-memory mailbox that records every change. / Boîte mail en mémoire qui enregistre chaque modification."""

    account = "me@example.com"

    def __init__(self, messages):
        self.templates = {m.id: m for m in messages}
        self.inbox = {m.id for m in messages if m.in_inbox}
        self.unread = {m.id for m in messages if m.is_unread}
        self.labels = {m.id: set() for m in messages}
        self.calls = []
        self.fail_on = set()
        self.auth_fail = False

    def _check(self, message_id=None):
        if self.auth_fail:
            raise AuthError("expired")
        if message_id in self.fail_on:
            raise ProviderError("boom")

    def list_message_ids(self, limit, unread_only=False, inbox_only=True):
        ids = list(self.templates)
        if inbox_only:
            ids = [i for i in ids if i in self.inbox]
        if unread_only:
            ids = [i for i in ids if i in self.unread]
        return ids[:limit]

    def get_message(self, message_id):
        return replace(
            self.templates[message_id],
            in_inbox=message_id in self.inbox,
            is_unread=message_id in self.unread,
        )

    def get_body(self, message_id):
        return "body"

    def add_label(self, message_id, label):
        self._check(message_id)
        self.calls.append(("add_label", message_id, label))
        self.labels[message_id].add(label)

    def remove_label(self, message_id, label):
        self.calls.append(("remove_label", message_id, label))
        self.labels[message_id].discard(label)

    def archive(self, message_id):
        self._check(message_id)
        self.calls.append(("archive", message_id))
        self.inbox.discard(message_id)

    def unarchive(self, message_id):
        self.calls.append(("unarchive", message_id))
        self.inbox.add(message_id)

    def mark_read(self, message_id):
        self.unread.discard(message_id)

    def mark_unread(self, message_id):
        self.calls.append(("mark_unread", message_id))
        self.unread.add(message_id)

    def mark_read_many(self, message_ids):
        self._check()
        self.calls.append(("mark_read_many", tuple(message_ids)))
        self.unread.difference_update(message_ids)


class FakeClassifier:
    model = "fake"

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def classify(self, categories, sender, subject, body, gmail_category=None, has_unsubscribe=False):
        self.calls.append(subject)
        return self.answers[subject]


class DownClassifier:
    model = "fake"

    def classify(self, *args, **kwargs):
        raise OllamaError("Ollama is down")


def make_config(simulate=False):
    return parse_config({
        "simulate": simulate,
        "categories": [
            {"id": "BANK", "name": "Banking", "description": "Bank accounts and cards."},
            {"id": "PROMO", "name": "Promotions", "description": "Sales and discounts.",
             "archive": True},
        ],
    })


def build(tmp_path, simulate=False):
    storage = Storage(tmp_path / "t.sqlite")
    provider = FakeProvider(MESSAGES)
    classifier = FakeClassifier(ANSWERS)
    sorter = Sorter(make_config(simulate), provider, classifier, storage)
    return sorter, provider, classifier, storage


@pytest.mark.parametrize("level,label", [("IMPORTANT", "Important"), ("CRITICAL", "Critique")])
def test_priority_survives_cache_and_blocks_auto_archive(tmp_path, level, label):
    sorter, provider, classifier, storage = build(tmp_path)
    classifier.classify_result = lambda *a, **kw: Decision("PROMO", level)
    sorter = Sorter(replace(sorter.config, language="fr"), provider, classifier, storage)
    item = sorter.classify_one("m2", True)
    cached = sorter.classify_one("m2", True)
    assert cached.from_cache and cached.importance == level
    assert sorter.correct(item, "PROMO").importance == level
    assert sorter.classify_one("m2", False).importance == level
    report = sorter.apply([item], archive=True)
    assert not report.archived and "m2" in provider.inbox
    assert provider.labels["m2"] == {"AI/Promotions", "AI/" + label}
    sorter.undo_run(report.run_id)
    assert not provider.labels["m2"]


def test_category_changes_refresh_cache_except_user_choices(tmp_path):
    sorter, provider, classifier, storage = build(tmp_path)
    sorter.classify_one("m1", True)
    sorter.correct(sorter.classify_one("m2", True), "BANK")
    bank, promo = sorter.config.categories
    config = replace(sorter.config, categories=(replace(bank, exclude="sale"), promo))
    changed = Sorter(config, provider, classifier, storage)
    assert not changed.classify_one("m1", True).from_cache
    assert changed.classify_one("m2", True).category_id == "BANK"
    assert storage.correction_examples(provider.account, "shop@x.com") == [("Sale", "BANK")]
    assert not storage.correction_examples("other@example.invalid", "shop@x.com")


def test_sort_adds_labels_without_archiving(tmp_path):
    sorter, provider, _, _ = build(tmp_path)
    report = sorter.apply(sorter.classify().proposals, archive=False)
    assert report.labeled == 4 and report.archived == 0
    assert provider.labels["m1"] == {"AI/Banking"}
    assert provider.labels["m4"] == {"AI/Unsure"}
    assert provider.inbox == {"m1", "m2", "m3", "m4"}


def test_archive_respects_the_guardrails(tmp_path):
    # Only the archivable, unstarred, classified mail leaves the inbox.
    # Seul le mail archivable, sans étoile et classé quitte la boîte de réception.
    sorter, provider, _, _ = build(tmp_path)
    report = sorter.apply(sorter.classify().proposals, archive=True)
    assert report.archived == 1
    assert provider.inbox == {"m1", "m3", "m4"}


def test_simulation_changes_nothing(tmp_path):
    sorter, provider, _, storage = build(tmp_path, simulate=True)
    report = sorter.apply(sorter.classify().proposals, archive=True)
    assert report.simulate is True and report.labeled == 4
    assert provider.calls == []
    assert all(a["status"] == "SIMULATED" for a in storage.list_actions(report.run_id))
    with pytest.raises(ValueError):
        sorter.undo_run(report.run_id)


def test_undo_reverses_everything(tmp_path):
    sorter, provider, _, _ = build(tmp_path)
    report = sorter.apply(sorter.classify().proposals, archive=True)
    undo = sorter.undo_run(report.run_id)
    assert undo.undone == 5  # 4 labels + 1 archive / 4 libellés + 1 archivage
    assert provider.inbox == {"m1", "m2", "m3", "m4"}
    assert all(not labels for labels in provider.labels.values())
    assert sorter.undo_run(report.run_id).undone == 0  # nothing left to undo / plus rien à annuler


def test_mark_all_read_in_chunks_and_undo(tmp_path, monkeypatch):
    monkeypatch.setattr("mailsortr.actions.MARK_READ_CHUNK", 2)
    sorter, provider, _, _ = build(tmp_path)
    provider.unread.update({"m1", "m3"})  # m1, m2, m3 unread; m4 already read / m4 déjà lu
    report = sorter.mark_all_read()
    assert report.marked_read == 3 and provider.unread == set()
    assert sum(1 for call in provider.calls if call[0] == "mark_read_many") == 2
    sorter.undo_run(report.run_id)
    assert provider.unread == {"m1", "m2", "m3"}  # m4 stays read / m4 reste lu


def test_cache_and_user_correction(tmp_path):
    sorter, provider, classifier, _ = build(tmp_path)
    first = sorter.classify()
    assert len(classifier.calls) == 4
    sorter.classify()  # served from the cache / servi par le cache
    assert len(classifier.calls) == 4

    sale = next(p for p in first.proposals if p.message.id == "m2")
    sorter.correct(sale, "BANK")
    again = sorter.classify(use_cache=False)  # reclassifies all but the corrected mail
    assert len(classifier.calls) == 7
    assert next(p for p in again.proposals if p.message.id == "m2").category_id == "BANK"

    sorter.apply(again.proposals, archive=True)
    assert "m2" in provider.inbox  # BANK is not archivable / BANK n'est pas archivable


def test_already_sorted_mails_are_skipped(tmp_path):
    sorter, _, _, _ = build(tmp_path)
    sorter.apply(sorter.classify().proposals)
    result = sorter.classify()
    assert result.proposals == [] and result.skipped == 4


def test_cancel_stops_before_the_next_mail(tmp_path):
    sorter, _, _, storage = build(tmp_path)
    proposals = sorter.classify().proposals
    done = []
    report = sorter.apply(
        proposals, progress=lambda d, t: done.append(d), cancel=lambda: len(done) >= 1
    )
    assert report.cancelled is True and report.labeled == 1
    assert storage.get_run(report.run_id)["status"] == "CANCELLED"


def test_error_on_one_mail_does_not_stop_the_others(tmp_path):
    sorter, provider, _, storage = build(tmp_path)
    proposals = sorter.classify().proposals
    provider.fail_on = {"m1"}
    report = sorter.apply(proposals, archive=True)
    assert report.failed == 1 and report.labeled == 3 and report.archived == 1
    failed = [a for a in storage.list_actions(report.run_id) if a["gmail_id"] == "m1"]
    assert failed[0]["status"] == "FAILED"


def test_auth_error_aborts_and_fails_the_run(tmp_path):
    sorter, provider, _, storage = build(tmp_path)
    proposals = sorter.classify().proposals
    provider.auth_fail = True
    with pytest.raises(AuthError):
        sorter.apply(proposals)
    assert storage.list_runs()[0]["status"] == "FAILED"


def test_only_one_operation_at_a_time(tmp_path):
    sorter, _, _, _ = build(tmp_path)
    proposals = sorter.classify().proposals
    with pytest.raises(BusyError):
        sorter.apply(proposals, progress=lambda d, t: sorter.mark_all_read())
    sorter.mark_all_read(simulate=True)  # the lock was released / le verrou a été libéré


def test_should_archive_rules(tmp_path):
    sorter, _, _, _ = build(tmp_path)
    promo = next(c for c in sorter.config.categories if c.id == "PROMO")
    unsure = sorter.config.all_categories[-1]
    assert sorter.should_archive(MailMessage(id="x"), promo) is True
    assert sorter.should_archive(MailMessage(id="x", is_starred=True), promo) is False
    assert sorter.should_archive(MailMessage(id="x", in_inbox=False), promo) is False
    assert sorter.should_archive(MailMessage(id="x"), unsure) is False


def test_ai_failure_stops_classification(tmp_path):
    storage = Storage(tmp_path / "t.sqlite")
    sorter = Sorter(make_config(), FakeProvider(MESSAGES), DownClassifier(), storage)
    with pytest.raises(OllamaError):
        sorter.classify()
    assert storage.list_runs() == []


def test_undo_refuses_another_accounts_run(tmp_path):
    sorter, _, _, storage = build(tmp_path)
    run = storage.start_run("other@example.com", "sort", False)
    with pytest.raises(ValueError):
        sorter.undo_run(run)
