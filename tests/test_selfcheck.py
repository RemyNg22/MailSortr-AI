# Tests for the installation self-check. / Tests de l'auto-vérification de l'installation.
from mailsortr import cli
from mailsortr.selfcheck import run_checks


def test_every_check_passes_in_development():
    failed = [(name, detail) for name, passed, detail in run_checks() if not passed]
    assert failed == []


def test_selfcheck_command_reports_success(capsys):
    assert cli.main(["selfcheck"]) == 0
    output = capsys.readouterr().out
    assert "FAIL" not in output and "OK" in output