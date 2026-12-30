import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from mailsortr import benchmark, cli
from mailsortr.classifier.ollama_client import OllamaClient
from mailsortr.classifier.prompt import build_system_prompt
from mailsortr.config import LLMConfig, parse_config
from mailsortr.defaults import default_config


@pytest.mark.parametrize("language", ["fr", "en"])
@pytest.mark.parametrize("subject,category", [
    ("Confirmation de votre RDV", "RDV"),
    ("Appointment confirmed", "RDV"),
    ("Votre facture EDF est disponible", "BILLS"),
    ("Your invoice is ready", "BILLS"),
    ("Votre colis a été expédié", "ORDERS"),
    ("Your order has shipped", "ORDERS"),
])
def test_direct_classification(language, subject, category):
    client = OllamaClient(LLMConfig())
    client._chat = Mock(side_effect=AssertionError("unexpected call"))
    categories = parse_config(default_config(language)).all_categories
    result = client.classify_result(categories, "test@example.invalid", subject, "")
    assert result.category == category and result.importance == "NORMAL"
    assert len(build_system_prompt(categories)) < 1500


@pytest.mark.parametrize("mode", [
    "deadline", "alert", "bulk", "correction", "custom", "promotion", "missing", "archive", "ai_only"
])
def test_bypass_for_ambiguity(mode):
    client = OllamaClient(LLMConfig())
    client._chat = Mock(return_value='{"category":"BILLS","importance":"IMPORTANT"}')
    categories = parse_config(default_config("fr")).all_categories
    if mode == "missing":
        categories = tuple(c for c in categories if c.id != "BILLS")
    if mode in ("custom", "archive"):
        edit = {"exclude": "EDF"} if mode == "custom" else {"archive": True}
        categories = tuple(replace(c, **edit) if c.id == "BILLS" else c for c in categories)
    body = {"deadline": "À payer demain", "alert": "Unauthorized login detected"}.get(mode, "")
    client.classify_result(categories, "", "Facture EDF disponible", body,
                           gmail_category="PROMOTIONS" if mode == "promotion" else None,
                           has_unsubscribe=mode == "bulk", ai_only=mode == "ai_only",
                           examples=[("EDF", "BANK")] if mode == "correction" else ())
    assert client._chat.called


@pytest.mark.parametrize("vram,expected", [(0, "CPU"), (40, "CPU/GPU"), (100, "GPU"), (None, "unknown")])
def test_placement(vram, expected):
    assert benchmark.placement({"size": 100, "size_vram": vram})["placement"] == expected


def test_legacy_descriptions_do_not_disable_shortcuts():
    raw = default_config("fr")
    bank = next(c for c in raw["categories"] if c["id"] == "BANK")
    bank["description"] = "Comptes bancaires, cartes, virements, relevés, crédits, assurances."
    client = OllamaClient(LLMConfig())
    client._chat = Mock(return_value='{"category":"RDV","importance":"NORMAL"}')
    client.classify_result(parse_config(raw).all_categories, "", "Confirmation de votre RDV", "")
    client._chat.assert_not_called()
    bank["description"] += " Inclure les RDV bancaires."
    client.classify_result(parse_config(raw).all_categories, "", "Confirmation de votre RDV", "")
    client._chat.assert_called_once()


def test_cli_benchmark_json(monkeypatch, capsys):
    monkeypatch.setattr(OllamaClient, "version", lambda self: "demo")
    monkeypatch.setattr(OllamaClient, "has_model", lambda self: True)
    monkeypatch.setattr(benchmark, "hardware", lambda: {})
    monkeypatch.setattr(OllamaClient, "_chat", Mock(side_effect=AssertionError()))
    assert cli.main(["benchmark", "--model", "demo", "--json", "--limit", "2"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["placement"] == "local rules"
    assert report["counts"]["local"] == report["counts"]["correct"] == 2
    assert report["counts"]["calls"] == 0
    assert cli.main(["benchmark", "--model", "demo", "--start", "100"]) == 1
