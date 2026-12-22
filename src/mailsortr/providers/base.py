"""Common interface for mail providers (Gmail now, Outlook and IMAP later).
Interface commune des fournisseurs de mail (Gmail maintenant, Outlook et IMAP plus tard).

The sorting logic only talks to this interface, never to a specific provider.
La logique de tri ne parle qu'à cette interface, jamais à un fournisseur précis.

There is deliberately NO method to delete or trash an email.
Il n'existe volontairement AUCUNE méthode pour supprimer un e-mail ou le mettre à la corbeille.
"""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Sequence


class ProviderError(RuntimeError):
    """A provider request failed. The message can be shown to the user.
    Une requête vers le fournisseur a échoué. Le message peut être affiché à l'utilisateur.
    """


class AuthError(ProviderError):
    """The sign-in expired or was refused: the user must reconnect the account.
    La connexion a expiré ou a été refusée : l'utilisateur doit reconnecter le compte.
    """


class ProjectDeletedError(AuthError):
    """The OAuth project was deleted. / Le projet OAuth a été supprimé."""


@dataclass(frozen=True)
class MailMessage:
    """Light description of an email (no body).
    Description légère d'un e-mail (sans le corps).
    """

    id: str
    sender: str = ""
    subject: str = ""
    received_at: str = ""          # ISO 8601, UTC
    is_unread: bool = False
    in_inbox: bool = True
    is_starred: bool = False       # starred emails are never archived / un mail favori n'est jamais archivé
    has_unsubscribe: bool = False  # sign of a mass mailing / signe d'un envoi de masse
    provider_hint: str | None = None  # e.g. Gmail's PROMOTIONS / ex. PROMOTIONS chez Gmail


class MailProvider(ABC):
    """What a mail provider must be able to do.
    Ce qu'un fournisseur de mail doit savoir faire.

    Every change has its reverse, which is what makes "undo" possible.
    Chaque modification a son inverse, ce qui rend l'annulation possible.
    """

    @property
    @abstractmethod
    def account(self) -> str:
        """The account address, used to separate histories.
        L'adresse du compte, utilisée pour séparer les historiques.
        """

    # Reading / Lecture

    @abstractmethod
    def list_message_ids(
        self, limit: int, unread_only: bool = False, inbox_only: bool = True
    ) -> list[str]:
        """Newest first. Excludes sent, drafts, spam and trash.
        Du plus récent au plus ancien. Exclut envoyés, brouillons, spam et corbeille.
        """

    def message_pages(self, unread_only=False, inbox_only=True, size=500):
        """Fallback for providers without cursors. / Fournisseurs sans pagination native."""
        offset = 0
        while True:
            ids = self.list_message_ids(offset + size, unread_only, inbox_only)
            yield ids[offset:]
            if len(ids) < offset + size:
                break
            offset += size

    @abstractmethod
    def get_message(self, message_id: str) -> MailMessage:
        """Metadata only: cheap to call. / Métadonnées seulement : appel peu coûteux."""

    @abstractmethod
    def get_body(self, message_id: str) -> str:
        """Plain-text body. Heavier: only call it when the email must be classified.
        Corps en texte brut. Plus lourd : à n'appeler que si le mail doit être classé.
        """

    # Changes and their reverse / Modifications et leur inverse

    @abstractmethod
    def add_label(self, message_id: str, label: str) -> None:
        """Adds a label, creating it if needed. The email stays where it is.
        Ajoute un libellé, en le créant si besoin. Le mail reste où il est.
        """

    @abstractmethod
    def remove_label(self, message_id: str, label: str) -> None:
        """Reverse of add_label. Does nothing if the label is absent.
        Inverse de add_label. Sans effet si le libellé est absent.
        """

    @abstractmethod
    def archive(self, message_id: str) -> None:
        """Removes the email from the inbox. It is kept in the account.
        Retire le mail de la boîte de réception. Il reste dans le compte.
        """

    @abstractmethod
    def unarchive(self, message_id: str) -> None:
        """Reverse of archive: puts the email back in the inbox.
        Inverse de archive : remet le mail dans la boîte de réception.
        """

    @abstractmethod
    def mark_read(self, message_id: str) -> None:
        ...

    @abstractmethod
    def mark_unread(self, message_id: str) -> None:
        """Reverse of mark_read. / Inverse de mark_read."""

    # Optional speed-ups / Accélérations facultatives

    def mark_read_many(self, message_ids: Sequence[str]) -> None:
        """Marks many emails as read. Providers can override it with a faster grouped call.
        Marque plusieurs mails comme lus. Un fournisseur peut le remplacer par un appel groupé plus rapide.
        """
        for message_id in message_ids:
            self.mark_read(message_id)
