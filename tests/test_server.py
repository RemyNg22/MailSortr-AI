# Tests for the launcher and the `ui` command. / Tests du lanceur et de la commande `ui`.
from mailsortr import cli
from mailsortr.web.server import find_free_port


def test_free_port_is_in_the_usable_range():
    assert 1024 <= find_free_port() <= 65535


def test_ui_command_is_registered():
    args = cli.build_parser().parse_args(["ui", "--no-browser", "--port", "8123"])
    assert args.func is cli.cmd_ui
    assert args.port == 8123 and args.no_browser is True


def test_no_command_opens_the_interface(monkeypatch):
    called = []

    def fake_ui(args):
        called.append(args.command)
        return 0

    monkeypatch.setattr(cli, "cmd_ui", fake_ui)
    assert cli.main([]) == 0
    assert called == ["ui"]