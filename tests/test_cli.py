# Tests for the command line, with a fake mailbox and a fake AI (no Gmail, no Ollama).
# Tests de la ligne de commande, avec une fausse boîte mail et une fausse IA (ni Gmail, ni Ollama).
import pytest
from test_actions import build  # reuses the fake mailbox / réutilise la fausse boîte mail

from mailsortr import cli
from mailsortr.config import load_config, parse_config, save_config
from mailsortr.defaults import default_config


@pytest.fixture
def env(tmp_path, monkeypatch):
    sorter, provider, _, storage = build(tmp_path)
    config_path = tmp_path / "config.yaml"
    save_config(sorter.config, config_path)
    monkeypatch.setattr(cli, "_make_sorter", lambda config, need_ai=True: sorter)
    monkeypatch.setattr(cli, "_open_storage", lambda: storage)
    return provider, storage, str(config_path)


def test_default_configs_are_valid():
    for language in ("en", "fr"):
        config = parse_config(default_config(language))
        assert 2 <= len(config.categories) <= 15
        assert config.language == language


def test_init_creates_a_valid_config_and_does_not_overwrite(tmp_path):
    path = tmp_path / "sub" / "config.yaml"
    assert cli.main(["--config", str(path), "init", "--language", "fr"]) == 0
    assert load_config(path).language == "fr"
    assert cli.main(["--config", str(path), "init"]) == 1  # refuses to overwrite / refuse d'écraser
    assert cli.main(["--config", str(path), "init", "--force"]) == 0


def test_missing_config_gives_a_hint(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "none.yaml"), "sort"]) == 1
    assert "mailsortr init" in capsys.readouterr().err


def test_sort_without_apply_only_simulates(env, capsys):
    provider, storage, config = env
    assert cli.main(["--config", config, "sort"]) == 0
    assert provider.calls == []  # nothing sent to the mailbox / rien envoyé à la boîte mail
    assert "Simulation" in capsys.readouterr().out
    assert storage.list_runs()[0]["simulate"] == 1


def test_sort_apply_then_undo(env):
    provider, storage, config = env
    assert cli.main(["--config", config, "sort", "--apply", "--yes", "--archive"]) == 0
    assert provider.labels["m1"] == {"AI/Banking"}
    assert "m2" not in provider.inbox  # the promotion was archived / la promotion a été archivée

    run_id = storage.list_runs()[0]["id"]
    assert cli.main(["--config", config, "undo", str(run_id), "--yes"]) == 0
    assert provider.inbox == {"m1", "m2", "m3", "m4"}
    assert all(not labels for labels in provider.labels.values())


def test_refusing_the_confirmation_changes_nothing(env, monkeypatch):
    provider, _, config = env
    monkeypatch.setattr("builtins.input", lambda _="": "n")
    assert cli.main(["--config", config, "sort", "--apply"]) == 1
    assert provider.calls == []


def test_mark_read_needs_apply(env):
    provider, _, config = env
    provider.unread.add("m1")  # m2 is already unread / m2 est déjà non lu
    assert cli.main(["--config", config, "mark-read"]) == 0
    assert provider.unread == {"m1", "m2"}
    assert cli.main(["--config", config, "mark-read", "--apply", "--yes"]) == 0
    assert provider.unread == set()


def test_history_and_purge(env, capsys):
    _, storage, config = env
    cli.main(["--config", config, "sort", "--apply", "--yes"])
    capsys.readouterr()
    assert cli.main(["--config", config, "history"]) == 0
    assert "#1" in capsys.readouterr().out
    assert cli.main(["--config", config, "history", "--purge", "--yes"]) == 0
    assert storage.list_runs() == []

def test_model_option_overrides_config(env, monkeypatch):
    # --model replaces the configured model for this run only.
    # --model remplace le modèle configuré pour ce passage uniquement.
    _, _, config = env
    seen = {}
    original = cli._make_sorter

    def spy(cfg, need_ai=True):
        seen["model"] = cfg.llm.model
        return original(cfg, need_ai)

    monkeypatch.setattr(cli, "_make_sorter", spy)
    cli.main(["--config", config, "sort", "--model", "other:1b"])
    assert seen["model"] == "other:1b"