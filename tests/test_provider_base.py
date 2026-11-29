# Tests for the provider contract. / Tests du contrat des fournisseurs.
import pytest

from mailsortr.providers.base import MailMessage, MailProvider


class Recorder(MailProvider):
    """Minimal provider that records calls. / Fournisseur minimal qui enregistre les appels."""

    def __init__(self):
        self.read = []

    account = "me@example.com"

    def list_message_ids(self, limit, unread_only=False, inbox_only=True):
        return []

    def get_message(self, message_id):
        return MailMessage(id=message_id)

    def get_body(self, message_id):
        return ""

    def add_label(self, message_id, label):
        pass

    def remove_label(self, message_id, label):
        pass

    def archive(self, message_id):
        pass

    def unarchive(self, message_id):
        pass

    def mark_read(self, message_id):
        self.read.append(message_id)

    def mark_unread(self, message_id):
        pass


def test_interface_cannot_be_used_directly():
    # An abstract class must not be instantiated. / Une classe abstraite ne s'instancie pas.
    with pytest.raises(TypeError):
        MailProvider()


def test_no_method_can_delete_an_email():
    # Safety net: nobody can add a destructive method without failing this test.
    # Filet de sécurité : personne ne peut ajouter une méthode destructive sans faire échouer ce test.
    forbidden = ("delete", "trash", "remove_message", "purge", "erase")
    names = [name.lower() for name in dir(MailProvider) if not name.startswith("_")]
    for name in names:
        assert not any(word in name for word in forbidden), name


def test_every_change_has_a_reverse():
    # Undo relies on these pairs. / L'annulation repose sur ces paires.
    for action, reverse in (
        ("add_label", "remove_label"),
        ("archive", "unarchive"),
        ("mark_read", "mark_unread"),
    ):
        assert hasattr(MailProvider, action)
        assert hasattr(MailProvider, reverse)


def test_mark_read_many_falls_back_to_a_loop():
    provider = Recorder()
    provider.mark_read_many(["a", "b", "c"])
    assert provider.read == ["a", "b", "c"]


def test_message_defaults_are_safe():
    # By default an email is not starred and not a mass mailing.
    # Par défaut, un mail n'est ni favori ni un envoi de masse.
    message = MailMessage(id="m1")
    assert message.is_starred is False
    assert message.has_unsubscribe is False
    assert message.provider_hint is None