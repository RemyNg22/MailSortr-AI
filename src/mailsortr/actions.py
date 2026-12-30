"""Core logic: classify, apply (label / archive), mark everything as read, undo.
Logique centrale : classer, appliquer (libellé / archivage), tout marquer comme lu, annuler.

This module talks to a MailProvider interface, never to a specific provider.
Ce module parle à l'interface MailProvider, jamais à un fournisseur précis.
"""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, Sequence
from mailsortr import storage as st
from mailsortr.classifier.prompt import PROTECTED
from mailsortr.config import FALLBACK_ID, AppConfig, Category
from mailsortr.providers.base import AuthError, MailMessage, MailProvider, ProviderError
from mailsortr.storage import Storage

POOL_FACTOR = 5          # how many mails we look at to find `limit` new ones / combien de mails on regarde pour en trouver `limit` de nouveaux
MAX_POOL = 2000          # hard cap on the pool / plafond du lot examiné
MARK_READ_LIMIT = 5000   # max mails per "mark all as read" / max de mails par « tout marquer comme lu »
MARK_READ_CHUNK = 500    # mails sent to the provider at once / mails envoyés d'un coup au fournisseur

ProgressFn = Callable[[int, int], None]  # (done, total)
CancelFn = Callable[[], bool]


class BusyError(RuntimeError):
    """Another operation is already running.
    Une autre opération est déjà en cours.
    """

# Only one operation at a time, across the whole application.
# Une seule opération à la fois, dans toute l'application.
_RUN_LOCK = threading.Lock()


@contextmanager
def _exclusive() -> Iterator[None]:
    if not _RUN_LOCK.acquire(blocking=False):
        raise BusyError("Another operation is already running. Wait for it to finish.")
    try:
        yield
    finally:
        _RUN_LOCK.release()


@dataclass(frozen=True)
class Proposal:
    """A category suggested for one email, waiting for the user's review.
    Une catégorie proposée pour un e-mail, en attente de la revue de l'utilisateur.
    """

    message: MailMessage
    category_id: str
    from_cache: bool = False
    importance: str = "NORMAL"


@dataclass
class ClassifyResult:
    proposals: list[Proposal] = field(default_factory=list)
    skipped: int = 0     # already sorted earlier / déjà triés auparavant
    failed: int = 0      # could not be read / lecture impossible
    cancelled: bool = False


@dataclass
class RunReport:
    run_id: int | None = None
    simulate: bool = False   # if True, counters say what WOULD be done / si vrai, les compteurs indiquent ce qui SERAIT fait
    labeled: int = 0
    archived: int = 0
    marked_read: int = 0
    failed: int = 0
    cancelled: bool = False


@dataclass
class UndoReport:
    undone: int = 0
    failed: int = 0
    cancelled: bool = False

def can_archive(message: MailMessage, category: Category) -> bool:
    """Archiving safety rules. All conditions must be true.
    Règles de sécurité de l'archivage. Toutes les conditions doivent être vraies.
    """
    return bool(
        category.archive
        and category.id != FALLBACK_ID
        and message.in_inbox
        and not message.is_starred
    )


class Sorter:
    def __init__(self, config: AppConfig, provider: MailProvider, classifier, storage: Storage):
        # `classifier` is an OllamaClient (or anything with the same classify() and model).
        # `classifier` est un OllamaClient (ou tout objet avec le même classify() et model).
        self.config = config
        self.provider = provider
        self.classifier = classifier
        self.storage = storage
        self._categories = {c.id: c for c in config.all_categories}
        # Version the inference rules, not the Gmail label prefix.
        # Versionner les règles de classement indépendamment du préfixe Gmail.
        rules = ("v4", classifier.model, config.llm.mode, config.categories)
        self.rules = hashlib.sha256(repr(rules).encode()).hexdigest()

    # Helpers / Outils

    def label_for(self, category: Category) -> str:
        return f"{self.config.label_prefix}/{category.name}"

    
    def should_archive(self, message: MailMessage, category: Category) -> bool:
        return can_archive(message, category)

    def correct(self, proposal: Proposal, category_id: str) -> Proposal:
        """The user changes a category in the review screen. The AI will never overwrite it.
        L'utilisateur change une catégorie dans l'écran de revue. L'IA ne l'écrasera jamais.
        """
        if category_id not in self._categories:
            raise ValueError(f"Unknown category: {category_id}")
        message = proposal.message
        self.storage.save_classification(
            self.provider.account, message.id, category_id, "user",
            message.sender, message.subject, corrected=True, importance=proposal.importance,
        )
        return Proposal(message, category_id, from_cache=True, importance=proposal.importance)

    # 1. Classification (changes nothing in the mailbox)
    # Classification (ne modifie rien dans la boîte mail)

    def classify_one(self, message_id: str, use_cache: bool) -> Proposal:
        account = self.provider.account
        message = self.provider.get_message(message_id)
        cached = self.storage.get_classification(account, message_id)
        reusable = (
            cached is not None
            and cached["category_id"] in self._categories
            and (cached["corrected"] or (use_cache and cached["rules"] == self.rules))
        )
        if reusable:
            proposal = Proposal(message, cached["category_id"], True, cached["importance"])
        else:
            body = self.provider.get_body(message_id)
            # An OllamaError is not caught: if the AI is down, everything stops.
            # Une OllamaError n'est pas interceptée : si l'IA est en panne, tout s'arrête.
            args = (
                self.config.all_categories,
                message.sender,
                message.subject,
                body,
                message.provider_hint,
                message.has_unsubscribe,
            )
            if hasattr(self.classifier, "classify_result"):
                examples = [(s, c) for s, c in self.storage.correction_examples(account, message.sender)
                            if c in self._categories and c != FALLBACK_ID]
                result = self.classifier.classify_result(*args, examples=examples)
                category_id, importance = result.category, result.importance
            else:
                category_id, importance = self.classifier.classify(*args), "NORMAL"
            self.storage.save_classification(
                account, message_id, category_id, self.classifier.model,
                message.sender, message.subject, importance=importance, rules=self.rules,
            )
            proposal = Proposal(message, category_id, importance=importance)
        return proposal

    def classify(
        self,
        limit: int | None = None,
        unread_only: bool = False,
        use_cache: bool = True,
        progress: ProgressFn | None = None,
        cancel: CancelFn | None = None,
    ) -> ClassifyResult:
        limit = limit or self.config.max_mails
        account = self.provider.account
        result = ClassifyResult()

        with _exclusive():
            pool = min(limit * POOL_FACTOR, MAX_POOL)
            ids = self.provider.list_message_ids(pool, unread_only=unread_only, inbox_only=True)

            todo: list[str] = []
            for message_id in ids:
                if self.storage.already_done(account, message_id, st.LABEL):
                    result.skipped += 1
                    continue
                todo.append(message_id)
                if len(todo) >= limit:
                    break

            for index, message_id in enumerate(todo, start=1):
                if cancel and cancel():
                    result.cancelled = True
                    break
                try:
                    proposal = self.classify_one(message_id, use_cache)
                    result.proposals.append(proposal)
                except AuthError:
                    raise
                except ProviderError:
                    result.failed += 1
                if progress:
                    progress(index, len(todo))

        return result

    # 2. Apply (label, then archive if asked) / Application

    def apply(
        self,
        proposals: Sequence[Proposal],
        archive: bool = False,
        simulate: bool | None = None,
        progress: ProgressFn | None = None,
        cancel: CancelFn | None = None,
        archive_ids: set[str] | None = None,
    ) -> RunReport:
        simulate = self.config.simulate if simulate is None else simulate
        report = RunReport(simulate=simulate)

        with _exclusive():
            mode = "sort_archive" if archive or archive_ids else "sort"
            run_id = self.storage.start_run(self.provider.account, mode, simulate)
            report.run_id = run_id
            status = st.FINISHED
            try:
                total = len(proposals)
                for index, proposal in enumerate(proposals, start=1):
                    if cancel and cancel():
                        report.cancelled = True
                        status = st.CANCELLED
                        break
                    manual = archive_ids is not None
                    requested = proposal.message.id in archive_ids if manual else archive
                    self._apply_one(run_id, proposal, requested, simulate, report, manual)
                    if progress:
                        progress(index, total)
            except Exception:
                status = st.RUN_FAILED
                raise
            finally:
                self.storage.finish_run(run_id, status)

        return report

    def _apply_one(
        self, run_id: int, proposal: Proposal, archive: bool, simulate: bool, report: RunReport,
        manual: bool = False,
    ) -> None:
        message = proposal.message
        category = self._categories.get(proposal.category_id) or self._categories[FALLBACK_ID]
        label = self.label_for(category)

        labeled = self._do(
            run_id, message.id, st.LABEL, category.id, label, simulate,
            lambda: self.provider.add_label(message.id, label), report,
        )
        if not labeled:
            return  # no archiving for a mail that could not be labelled / pas d'archivage si le libellé a échoué
        report.labeled += 1

        if proposal.importance in PROTECTED:
            priority = "Important" if proposal.importance == "IMPORTANT" else (
                "Critique" if self.config.language == "fr" else "Critical")
            extra = f"{self.config.label_prefix}/{priority}"
            if extra.casefold() != label.casefold():
                self._do(run_id, message.id, st.LABEL, category.id, extra, simulate,
                         lambda: self.provider.add_label(message.id, extra), report)
            if not manual:
                return

        if archive and manual:
            try:
                current = self.provider.get_message(message.id)
            except AuthError:
                raise
            except ProviderError:
                report.failed += 1
                return
            if current.is_starred or not current.in_inbox or category.id == FALLBACK_ID:
                return
        if archive and (manual or self.should_archive(message, category)):
            done = self._do(
                run_id, message.id, st.ARCHIVE, category.id, None, simulate,
                lambda: self.provider.archive(message.id), report,
            )
            if done:
                report.archived += 1

    def _do(
        self, run_id, mail_id, action_type, category_id, details, simulate, call, report
    ) -> bool:
        """Records the action, runs it, confirms it. Returns False on a non-fatal failure.
        Enregistre l'action, l'exécute, la confirme. Retourne False en cas d'échec non fatal.
        """
        action_id = self.storage.record_action(
            run_id, self.provider.account, mail_id, action_type, category_id, details
        )
        if simulate:
            return True
        try:
            call()
        except AuthError as error:
            self.storage.fail_action(action_id, str(error))
            raise
        except ProviderError as error:
            self.storage.fail_action(action_id, str(error))
            report.failed += 1
            return False
        self.storage.complete_action(action_id)
        return True

    # 3. Mark everything as read / Tout marquer comme lu

    def mark_all_read(
        self,
        simulate: bool | None = None,
        progress: ProgressFn | None = None,
        cancel: CancelFn | None = None,
    ) -> RunReport:
        simulate = self.config.simulate if simulate is None else simulate
        account = self.provider.account
        report = RunReport(simulate=simulate)

        with _exclusive():
            # Only mails that are really unread are recorded: undo must not
            # turn an already-read mail back into an unread one.
            # Seuls les mails réellement non lus sont enregistrés : l'annulation ne doit pas
            # remettre « non lu » un mail déjà lu.
            ids = self.provider.list_message_ids(
                MARK_READ_LIMIT, unread_only=True, inbox_only=False
            )
            run_id = self.storage.start_run(account, "mark_read", simulate)
            report.run_id = run_id
            status = st.FINISHED
            try:
                for start in range(0, len(ids), MARK_READ_CHUNK):
                    if cancel and cancel():
                        report.cancelled = True
                        status = st.CANCELLED
                        break
                    chunk = ids[start:start + MARK_READ_CHUNK]
                    action_ids = [
                        self.storage.record_action(run_id, account, mail_id, st.MARK_READ)
                        for mail_id in chunk
                    ]
                    if not simulate:
                        try:
                            self.provider.mark_read_many(chunk)
                        except AuthError as error:
                            for action_id in action_ids:
                                self.storage.fail_action(action_id, str(error))
                            raise
                        except ProviderError as error:
                            for action_id in action_ids:
                                self.storage.fail_action(action_id, str(error))
                            report.failed += len(chunk)
                            continue
                        for action_id in action_ids:
                            self.storage.complete_action(action_id)
                    report.marked_read += len(chunk)
                    if progress:
                        progress(min(start + MARK_READ_CHUNK, len(ids)), len(ids))
            except Exception:
                status = st.RUN_FAILED
                raise
            finally:
                self.storage.finish_run(run_id, status)

        return report

    # 4. Undo / Annulation

    def undo_run(
        self,
        run_id: int,
        progress: ProgressFn | None = None,
        cancel: CancelFn | None = None,
    ) -> UndoReport:
        run = self.storage.get_run(run_id)
        if run is None:
            raise ValueError(f"Unknown run: {run_id}")
        if run["account"] != self.provider.account:
            raise ValueError("This run belongs to another account.")
        if run["simulate"]:
            raise ValueError("A simulation changed nothing: there is nothing to undo.")

        report = UndoReport()
        with _exclusive():
            actions = self.storage.undoable_actions(run_id)  # newest first / plus récentes d'abord
            for index, action in enumerate(actions, start=1):
                if cancel and cancel():
                    report.cancelled = True
                    break
                try:
                    self._reverse(action)
                except AuthError:
                    raise
                except ProviderError:
                    report.failed += 1
                    continue
                self.storage.mark_undone(action["id"])
                report.undone += 1
                if progress:
                    progress(index, len(actions))

        return report

    def _reverse(self, action: dict) -> None:
        mail_id = action["gmail_id"]
        kind = action["action_type"]
        if kind == st.LABEL:
            label = action["details"]
            if not label:
                raise ProviderError("The label name was not recorded.")
            self.provider.remove_label(mail_id, label)
        elif kind == st.ARCHIVE:
            self.provider.unarchive(mail_id)
        elif kind == st.MARK_READ:
            self.provider.mark_unread(mail_id)
