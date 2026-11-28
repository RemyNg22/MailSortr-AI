# Tests for the Ollama client, using a fake session (no Ollama needed).
# Tests du client Ollama avec une fausse session (Ollama n'est pas nécessaire).
import json

import pytest
import requests

from mailsortr.classifier.ollama_client import OllamaClient, OllamaError, OllamaUnavailable
from mailsortr.config import FALLBACK_ID, Category, LLMConfig

CATS = (
    Category("BANK", "Banking", "Bank accounts and cards.", False),
    Category(FALLBACK_ID, "Unsure", "Use only if impossible.", False),
)


class FakeResponse:
    def __init__(self, status_code=200, data=None, lines=None):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self._lines = lines or []

    def json(self):
        return self._data

    def iter_lines(self):
        return iter(self._lines)

    def close(self):
        pass


class FakeSession:
    """Returns prepared responses in order and records the requests.
    Renvoie des réponses préparées dans l'ordre et enregistre les requêtes.
    """

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_client(responses):
    session = FakeSession(responses)
    return OllamaClient(LLMConfig(), session=session), session


def chat_ok(category: str) -> FakeResponse:
    content = json.dumps({"category": category})
    return FakeResponse(data={"message": {"content": content}})


def test_has_model_normalizes_names():
    # 'gemma3' and 'gemma3:latest' are the same model for Ollama.
    # 'gemma3' et 'gemma3:latest' désignent le même modèle pour Ollama.
    tags = FakeResponse(data={"models": [{"name": "qwen3:4b"}, {"name": "gemma3:latest"}]})
    client, _ = make_client([tags, tags, tags])
    assert client.has_model("qwen3:4b") is True
    assert client.has_model("gemma3") is True
    assert client.has_model("llama3") is False


def test_pull_reports_progress():
    # Progress lines are turned into percentages. / Les lignes de progression deviennent des pourcentages.
    lines = [
        json.dumps({"status": "pulling manifest"}).encode(),
        json.dumps({"status": "pulling abc", "total": 200, "completed": 100}).encode(),
        json.dumps({"status": "success"}).encode(),
    ]
    client, _ = make_client([FakeResponse(lines=lines)])
    updates = list(client.pull_model("qwen3:4b"))
    assert updates[0].percent is None
    assert updates[1].percent == 50.0
    assert updates[-1].status == "success"


def test_pull_error_line_raises():
    # An error sent during the stream must raise. / Une erreur envoyée pendant le flux doit lever une exception.
    lines = [json.dumps({"error": "pull model manifest: file does not exist"}).encode()]
    client, _ = make_client([FakeResponse(lines=lines)])
    with pytest.raises(OllamaError):
        list(client.pull_model("nope"))


def test_classify_returns_category():
    # A valid answer is returned as is. / Une réponse valide est retournée telle quelle.
    client, session = make_client([chat_ok("BANK")])
    assert client.classify(CATS, "bank@example.com", "Your statement", "Hello") == "BANK"
    sent = session.calls[0][2]["json"]
    assert sent["format"]["properties"]["category"]["enum"] == ["BANK", "UNSURE"]


def test_think_is_dropped_when_not_supported():
    # If the model refuses `think`, the request is repeated without it.
    # Si le modèle refuse `think`, la requête est répétée sans ce paramètre.
    refusal = FakeResponse(status_code=400, data={"error": "this model does not support think"})
    client, session = make_client([refusal, chat_ok("BANK")])
    assert client.classify(CATS, "a@b.c", "Hi", "text") == "BANK"
    assert "think" in session.calls[0][2]["json"]
    assert "think" not in session.calls[1][2]["json"]


def test_unreachable_ollama_is_reported():
    # A refused connection becomes a clear error. / Une connexion refusée devient une erreur claire.
    client, _ = make_client([requests.ConnectionError("refused")])
    with pytest.raises(OllamaUnavailable):
        client.version()