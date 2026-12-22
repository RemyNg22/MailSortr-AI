# Tests for the Gmail provider, using a fake Gmail service (no network, no account).
# Tests du fournisseur Gmail avec un faux service Gmail (ni réseau, ni compte).
import base64
import json

import httplib2
import pytest
from googleapiclient.errors import HttpError

from mailsortr.providers import gmail
from mailsortr.providers.base import AuthError, ProviderError
from mailsortr.providers.gmail import GmailProvider


class Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries=0):
        return self.fn()


@pytest.mark.parametrize("reason, expected", [
    ("Project #123456 has been deleted.", gmail.ProjectDeletedError),
    ("Quota exceeded", ProviderError),
    ("Insufficient permissions", AuthError),
])
def test_project_deleted_is_distinct_from_other_forbidden_errors(reason, expected):
    def fail():
        raise HttpError(httplib2.Response({"status": "403"}),
                        json.dumps({"error": {"message": reason}}).encode())

    with pytest.raises(expected) as caught:
        gmail._run(Req(fail))
    assert type(caught.value) is expected


class FakeGmail:
    """Imitates the chain service.users().messages()... / Imite la chaîne service.users().messages()..."""

    def __init__(self):
        self.calls = []
        self.pages = {}
        self.msgs = {}
        self.label_list = [{"id": "INBOX", "name": "INBOX"}]
        self.error = None

    def users(self):
        return self

    def messages(self):
        return FakeMessages(self)

    def labels(self):
        return FakeLabels(self)


class FakeMessages:
    def __init__(self, gmail_):
        self.g = gmail_

    def list(self, userId, q, maxResults, pageToken=None):
        self.g.calls.append(("list", q, maxResults, pageToken))
        return Req(lambda: self.g.pages[pageToken])

    def get(self, userId, id, format, metadataHeaders=None):
        return Req(lambda: self.g.msgs[id])

    def modify(self, userId, id, body):
        def run():
            if self.g.error:
                raise self.g.error
            self.g.calls.append(("modify", id, body))
            return {}
        return Req(run)

    def batchModify(self, userId, body):
        def run():
            self.g.calls.append(("batch", len(body["ids"])))
            return {}
        return Req(run)


class FakeLabels:
    def __init__(self, gmail_):
        self.g = gmail_

    def list(self, userId):
        return Req(lambda: {"labels": self.g.label_list})

    def create(self, userId, body):
        def run():
            label = {"id": f"L{len(self.g.label_list)}", "name": body["name"]}
            self.g.label_list.append(label)
            self.g.calls.append(("create", body["name"]))
            return label
        return Req(run)


def make():
    fake = FakeGmail()
    return GmailProvider(fake, "me@example.com"), fake


def encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def test_list_paginates_and_builds_query():
    provider, fake = make()
    fake.pages = {
        None: {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "t2"},
        "t2": {"messages": [{"id": "c"}]},
    }
    assert provider.list_message_ids(3, unread_only=True) == ["a", "b", "c"]
    query = fake.calls[0][1]
    assert "in:inbox" in query and "is:unread" in query and "-in:trash" in query


def test_get_message_reads_metadata():
    provider, fake = make()
    fake.msgs["m1"] = {
        "internalDate": "1700000000000",
        "labelIds": ["INBOX", "UNREAD", "STARRED", "CATEGORY_PROMOTIONS"],
        "payload": {"headers": [
            {"name": "From", "value": "Shop <s@x.com>"},
            {"name": "Subject", "value": "Sale"},
            {"name": "List-Unsubscribe", "value": "<mailto:x>"},
        ]},
    }
    message = provider.get_message("m1")
    assert message.sender == "Shop <s@x.com>" and message.subject == "Sale"
    assert message.is_unread and message.in_inbox and message.is_starred
    assert message.has_unsubscribe and message.provider_hint == "PROMOTIONS"
    assert message.received_at.startswith("2023-11-14")


def test_get_body_prefers_plain_text():
    provider, fake = make()
    fake.msgs["m1"] = {"payload": {"mimeType": "multipart/alternative", "parts": [
        {"mimeType": "text/plain", "body": {"data": encode("Hello plain")}},
        {"mimeType": "text/html", "body": {"data": encode("<p>Hello html</p>")}},
    ]}}
    assert provider.get_body("m1") == "Hello plain"


def test_get_body_falls_back_to_html():
    provider, fake = make()
    fake.msgs["m1"] = {"payload": {"mimeType": "text/html",
                                   "body": {"data": encode("<p>Hello html</p><script>x()</script>")}}}
    assert provider.get_body("m1") == "Hello html"


def test_labels_are_created_once_and_reused():
    provider, fake = make()
    provider.add_label("m1", "AI/Banking")
    provider.add_label("m2", "ai/banking")  # same label, different case / même libellé, casse différente
    assert [c for c in fake.calls if c[0] == "create"] == [("create", "AI/Banking")]
    assert ("modify", "m1", {"addLabelIds": ["L1"]}) in fake.calls
    provider.remove_label("m1", "AI/Banking")
    assert ("modify", "m1", {"removeLabelIds": ["L1"]}) in fake.calls


def test_removing_unknown_label_does_nothing():
    provider, fake = make()
    provider.remove_label("m1", "AI/Nope")
    assert fake.calls == []


def test_archive_and_read_state_changes():
    provider, fake = make()
    provider.archive("m1")
    provider.unarchive("m1")
    provider.mark_read("m1")
    provider.mark_unread("m1")
    assert [c[2] for c in fake.calls] == [
        {"removeLabelIds": ["INBOX"]},
        {"addLabelIds": ["INBOX"]},
        {"removeLabelIds": ["UNREAD"]},
        {"addLabelIds": ["UNREAD"]},
    ]


def test_system_labels_are_refused():
    # Adding TRASH would delete a mail, removing INBOX would archive it: both are blocked.
    # Ajouter TRASH supprimerait un mail, retirer INBOX l'archiverait : les deux sont bloqués.
    provider, fake = make()
    for name in ("TRASH", "inbox", "CATEGORY_PROMOTIONS"):
        with pytest.raises(ProviderError):
            provider.add_label("m1", name)
        with pytest.raises(ProviderError):
            provider.remove_label("m1", name)
    assert fake.calls == []


def test_mark_read_many_uses_chunks():
    provider, fake = make()
    provider.mark_read_many([str(i) for i in range(2500)])
    assert [c[1] for c in fake.calls] == [1000, 1000, 500]


def test_401_becomes_auth_error():
    provider, fake = make()
    fake.error = HttpError(httplib2.Response({"status": 401}), b"{}")
    with pytest.raises(AuthError):
        provider.archive("m1")


def test_other_errors_become_provider_errors():
    provider, fake = make()
    body = json.dumps({"error": {"message": "Backend failed"}}).encode()
    fake.error = HttpError(httplib2.Response({"status": 500}), body)
    with pytest.raises(ProviderError) as info:
        provider.archive("m1")
    assert not isinstance(info.value, AuthError)
    assert "Backend failed" in str(info.value)


def test_client_secret_must_be_desktop_type(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail, "data_dir", lambda: tmp_path / "data")
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"installed": {"client_id": "a", "client_secret": "b"}}))
    gmail.import_client_secret(good)
    assert gmail.client_secret_path().exists()

    web = tmp_path / "web.json"
    web.write_text(json.dumps({"web": {"client_id": "a", "client_secret": "b"}}))
    with pytest.raises(ProviderError):
        gmail.import_client_secret(web)


def test_missing_token_means_not_connected(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail, "data_dir", lambda: tmp_path / "data")
    with pytest.raises(AuthError):
        gmail.load_credentials()
