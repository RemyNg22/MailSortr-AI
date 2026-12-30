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


@pytest.mark.parametrize("mode,elapsed,expected", [
    ("auto", 2, 2), ("auto", 15, 1), ("fast", 2, 1), ("balanced", 20, 2), ("precision", 20, 2),
])
def test_mode_conflict_policy(mode, elapsed, expected, monkeypatch):
    from mailsortr.classifier import ollama_client

    client = OllamaClient(LLMConfig(mode=mode))
    client._chat = Mock(return_value='{"category":"ADMIN","importance":"NORMAL"}')
    monkeypatch.setattr(ollama_client, "time", Mock(monotonic=Mock(side_effect=[0, elapsed])))
    categories = parse_config(default_config("en")).all_categories
    result = client.classify_result(categories, "", "Appointment confirmed", "See details.")
    assert result.category == "RDV"
    assert client._chat.call_count == expected
    system = client._chat.call_args.args[0]["messages"][0]["content"]
    assert (categories[0].description in system) == (mode == "precision")


def test_suggestions_use_memory_and_measured_speed():
    gib = 2**30
    installed = [{"name": "small", "size": gib}, {"name": "large", "size": 6*gib},
                 {"name": "embed-only", "size": 2*gib}]
    gpu = {"placement": "GPU"}
    assert benchmark.recommend(installed, 16*gib, "large", gpu, 3) == "large"
    assert benchmark.recommend(installed, 16*gib, "large", gpu, 35) == "small"
    assert benchmark.recommend([], 4*gib, "large", {}) == "qwen3:1.7b"


def test_mode_round_trip():
    from mailsortr.config import config_to_dict, ConfigError

    data = default_config("fr")
    assert parse_config(data).llm.mode == "auto"
    data["llm"]["mode"] = "precision"
    assert config_to_dict(parse_config(data))["llm"]["mode"] == "precision"
    data["llm"]["mode"] = "other"
    with pytest.raises(ConfigError):
        parse_config(data)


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
