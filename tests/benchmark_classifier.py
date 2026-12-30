"""Compatibility wrapper. / Ancienne commande de mesure."""
import sys

from mailsortr.cli import main


if __name__ == "__main__":
    raise SystemExit(main(["benchmark", "--language", "fr", "--limit", "100", "--model", *sys.argv[1:]]))
