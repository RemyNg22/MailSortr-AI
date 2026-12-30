"""Command line interface for MailSortr AI.
Interface en ligne de commande de MailSortr AI.

Safe by default: `sort` and `mark-read` only simulate unless --apply is given.
Sûr par défaut : `sort` et `mark-read` ne font que simuler sans --apply.
"""

from __future__ import annotations
from dataclasses import replace
import argparse
import signal
import sys
import threading
import time
from pathlib import Path

from mailsortr import __version__
from mailsortr.actions import BusyError, ClassifyResult, RunReport, Sorter
from mailsortr.classifier.ollama_client import OllamaClient, OllamaError
from mailsortr.config import (
    ConfigError,
    LLMConfig,
    default_config_path,
    load_config,
    parse_config,
    save_config,
)
from mailsortr.defaults import default_config
from mailsortr.providers import gmail
from mailsortr.providers.base import AuthError, ProviderError
from mailsortr.storage import Storage

DEFAULT_MODEL = "qwen3:4b"


# Helpers / Outils

def _cut(text: str | None, width: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _fail(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)


def _config_path(args) -> Path:
    return Path(args.config) if args.config else default_config_path()


def _load(args):
    path = _config_path(args)
    if not path.exists():
        raise ConfigError(f"Configuration file not found: {path}\nCreate one with: mailsortr init")
    return load_config(path)


def _llm_config(args) -> LLMConfig:
    """The AI settings from the config file, or the defaults if there is no file yet.
    Les réglages de l'IA du fichier de config, ou les valeurs par défaut s'il n'y en a pas encore.
    """
    path = _config_path(args)
    return load_config(path).llm if path.exists() else LLMConfig()


def _open_storage() -> Storage:
    storage = Storage()
    storage.close_stale_runs()
    return storage


def _make_sorter(config, need_ai: bool = True) -> Sorter:
    """Builds the Sorter. Checks the AI first, so we fail before touching Gmail.
    Construit le Sorter. Vérifie l'IA d'abord, pour échouer avant de toucher à Gmail.
    """
    storage = _open_storage()
    classifier = OllamaClient(config.llm)
    if need_ai:
        classifier.version()  # raises OllamaUnavailable if Ollama is not running
        if not classifier.has_model():
            installed = classifier.list_models()
            hint = f" Installed models: {', '.join(installed)}." if installed else ""
            raise OllamaError(
                f"The model {config.llm.model!r} is not installed.{hint} "
                f"Change it in your config, or run: mailsortr pull {config.llm.model}"
            )
    return Sorter(config, gmail.connect(), classifier, storage)


def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes", "o", "oui")


class _Interrupt:
    """Turns Ctrl+C into a polite "stop after the current mail".
    Transforme Ctrl+C en un « arrêt après le mail en cours ».
    """

    def __init__(self):
        self._event = threading.Event()
        self._previous = None

    def __enter__(self):
        try:
            self._previous = signal.signal(signal.SIGINT, self._handle)
        except ValueError:  # not in the main thread / pas dans le thread principal
            self._previous = None
        return self

    def _handle(self, *_):
        self._event.set()
        print("\nStopping after the current mail...")

    def __exit__(self, *_):
        if self._previous is not None:
            signal.signal(signal.SIGINT, self._previous)

    def __call__(self) -> bool:
        return self._event.is_set()


def _progress(done: int, total: int) -> None:
    print(f"\r  {done}/{total}", end="", flush=True)


def _print_proposals(sorter: Sorter, result: ClassifyResult, archive: bool) -> None:
    categories = {c.id: c for c in sorter.config.all_categories}
    for proposal in result.proposals:
        category = categories.get(proposal.category_id)
        name = category.name if category else proposal.category_id
        mark = " [archive]" if (
            archive and category and proposal.importance not in ("IMPORTANT", "CRITICAL")
            and sorter.should_archive(proposal.message, category)
        ) else ""
        print(
            f"  {_cut(name, 16):<16} | {_cut(proposal.message.sender, 28):<28} | "
            f"{_cut(proposal.message.subject, 40)} [{proposal.importance}]{mark}"
        )
    print(
        f"{len(result.proposals)} proposal(s), {result.skipped} already sorted, "
        f"{result.failed} unreadable."
    )


def _print_sort_report(report: RunReport) -> None:
    if report.simulate:
        print(
            f"Simulation: nothing was changed. Would label {report.labeled} and "
            f"archive {report.archived}. Run again with --apply to apply."
        )
    else:
        print(
            f"Labelled {report.labeled}, archived {report.archived}, failed {report.failed}. "
            f"Undo with: mailsortr undo {report.run_id}"
        )


# Commands / Commandes

def cmd_init(args) -> int:
    path = _config_path(args)
    if path.exists() and not args.force:
        print(f"A configuration already exists: {path}\nUse --force to overwrite it.")
        return 1
    save_config(parse_config(default_config(args.language)), path)
    print(f"Configuration created: {path}\nEdit it to choose your own categories (2 to 30).")
    return 0


def cmd_connect(args) -> int:
    if args.secret:
        gmail.import_client_secret(Path(args.secret))
        print("Google client secret imported.")
    print("Signing in to Google: follow the instructions in your browser...")
    address = gmail.authorize(open_browser=not args.no_browser)
    print(f"Connected as {address}.")
    return 0


def cmd_status(args) -> int:
    print(f"MailSortr AI {__version__}")
    path = _config_path(args)
    print(f"Config: {path} ({'found' if path.exists() else 'missing, run: mailsortr init'})")

    llm = _llm_config(args)
    client = OllamaClient(llm)
    try:
        print(f"Ollama: running (version {client.version()})")
        installed = client.has_model()
        print(f"Model {llm.model}: {'installed' if installed else f'NOT installed, run: mailsortr pull {llm.model}'}")
    except OllamaError as error:
        print(f"Ollama: NOT AVAILABLE ({error})")

    if gmail.token_path().exists():
        age = gmail.token_age_days()
        text = "age unknown" if age is None else f"authorized {age:.1f} days ago"
        warn = " - reconnect soon: mailsortr connect" if (
            age is not None and age >= gmail.TOKEN_WARN_DAYS
        ) else ""
        print(f"Gmail: token present ({text}){warn}")
    else:
        print("Gmail: not connected, run: mailsortr connect")
    return 0


def cmd_models(args) -> int:
    models = OllamaClient(_llm_config(args)).list_models()
    print("\n".join(models) if models else "No model installed yet. Try: mailsortr pull qwen3:4b")
    return 0


def cmd_pull(args) -> int:
    llm = _llm_config(args)
    model = args.model or (llm.model if _config_path(args).exists() else DEFAULT_MODEL)
    print(f"Downloading {model} (this can take a while)...")
    for update in OllamaClient(llm).pull_model(model):
        percent = update.percent
        line = update.status + (f" {percent:.0f}%" if percent is not None else "")
        print(f"\r{line:<70}", end="", flush=True)
    print("\nDone.")
    return 0


def cmd_sort(args) -> int:
    config = _load(args)
    if args.model:
        config = replace(config, llm=replace(config.llm, model=args.model))
    sorter = _make_sorter(config)

    started = time.monotonic()
    with _Interrupt() as stop:
        print("Classifying (Ctrl+C to stop)...")
        result = sorter.classify(
            limit=args.limit, unread_only=args.unread_only, use_cache=not args.fresh,
            progress=_progress, cancel=stop,
        )
        print()
    elapsed = time.monotonic() - started

    _print_proposals(sorter, result, args.archive)
    if result.proposals:
        print(f"Classified in {elapsed:.0f}s ({elapsed / len(result.proposals):.1f}s per mail).")
    if result.cancelled:
        print("Stopped. Nothing was changed in your mailbox.")
        return 130
    if not result.proposals:
        return 0

    if args.apply and not _confirm(
        f"Apply these {len(result.proposals)} change(s) to your mailbox?", args.yes
    ):
        print("Cancelled. Nothing was changed.")
        return 1

    with _Interrupt() as stop:
        report = sorter.apply(
            result.proposals, archive=args.archive, simulate=not args.apply,
            progress=_progress, cancel=stop,
        )
        print()
    _print_sort_report(report)
    return 130 if report.cancelled else 0


def cmd_mark_read(args) -> int:
    config = _load(args)
    sorter = _make_sorter(config, need_ai=False)
    if args.apply and not _confirm("Mark ALL unread mails as read?", args.yes):
        print("Cancelled. Nothing was changed.")
        return 1

    with _Interrupt() as stop:
        report = sorter.mark_all_read(
            simulate=not args.apply, progress=_progress, cancel=stop
        )
        print()

    if report.simulate:
        print(f"Simulation: nothing was changed. Would mark {report.marked_read} mail(s) as read.")
    else:
        print(
            f"Marked {report.marked_read} mail(s) as read ({report.failed} failed). "
            f"Undo with: mailsortr undo {report.run_id}"
        )
    return 130 if report.cancelled else 0


def cmd_undo(args) -> int:
    config = _load(args)
    sorter = _make_sorter(config, need_ai=False)
    run = sorter.storage.get_run(args.run_id)
    if run is None:
        raise ValueError(f"Unknown run: {args.run_id}")

    count = len(sorter.storage.undoable_actions(args.run_id))
    if count == 0:
        print("Nothing to undo for this run.")
        return 0
    if not _confirm(f"Undo {count} action(s) from run #{args.run_id}?", args.yes):
        print("Cancelled.")
        return 1

    with _Interrupt() as stop:
        report = sorter.undo_run(args.run_id, progress=_progress, cancel=stop)
        print()
    print(f"Undone {report.undone}, failed {report.failed}.")
    return 130 if report.cancelled else 0


def cmd_history(args) -> int:
    storage = _open_storage()

    if args.purge:
        if not _confirm("Delete ALL history? Your mailbox is not touched.", args.yes):
            print("Cancelled.")
            return 1
        storage.purge_history()
        print("History deleted.")
        return 0

    if args.run_id is None:
        runs = storage.list_runs(args.limit)
        if not runs:
            print("No history yet.")
        for run in runs:
            kind = "simulation" if run["simulate"] else "real"
            print(
                f"  #{run['id']:<4} {run['started_at'][:16].replace('T', ' ')}  "
                f"{run['mode']:<13} {kind:<10} {run['status']:<11} "
                f"applied={run['applied']} undone={run['undone']} failed={run['failed']}"
            )
        return 0

    if storage.get_run(args.run_id) is None:
        raise ValueError(f"Unknown run: {args.run_id}")
    for action in storage.list_actions(args.run_id):
        print(
            f"  {action['status']:<10} {action['action_type']:<10} "
            f"{_cut(action['details'] or action['category_id'], 22):<22} | "
            f"{_cut(action['subject'], 40)}"
        )
    return 0


def cmd_ui(args) -> int:
    from mailsortr.web.server import run  # imported here: the CLI stays fast without the web part

    run(config_path=_config_path(args), port=args.port, open_browser=not args.no_browser)
    return 0

def cmd_selfcheck(args) -> int:
    from mailsortr.selfcheck import run_checks  # imported here: not needed for normal use

    results = run_checks()
    for name, passed, detail in results:
        print(f"{'OK  ' if passed else 'FAIL'} {name}" + (f" ({detail})" if detail else ""))
    return 0 if all(passed for _, passed, _ in results) else 1

# Entry point / Point d'entrée

def build_parser() -> argparse.ArgumentParser:
    from mailsortr import benchmark
    parser = argparse.ArgumentParser(
        prog="mailsortr",
        description="Sort and label your Gmail with a local AI (Ollama).",
    )
    parser.add_argument("--version", action="version", version=f"MailSortr AI {__version__}")
    parser.add_argument("--config", help="path to config.yaml (default: your user config folder)")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("benchmark", help="measure local classification on synthetic messages")
    p.add_argument("--model", required=True, help="installed Ollama model")
    p.add_argument("--language", choices=("fr", "en"), default="en")
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--limit", type=int, default=3)
    p.add_argument("--ai-only", action="store_true", help="bypass direct classification")
    p.add_argument("--json", action="store_true", help="print a machine-readable report")
    p.set_defaults(func=benchmark.run)

    p = sub.add_parser("init", help="create the default configuration")
    p.add_argument("--language", choices=("en", "fr"), default="en")
    p.add_argument("--force", action="store_true", help="overwrite an existing configuration")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("connect", help="connect your Gmail account")
    p.add_argument("--secret", help="path to the client secret JSON downloaded from Google Cloud")
    p.add_argument("--no-browser", action="store_true", help="print the link instead of opening it")
    p.set_defaults(func=cmd_connect)

    sub.add_parser("status", help="check Ollama, the model and the Gmail connection").set_defaults(func=cmd_status)
    sub.add_parser("models", help="list the installed AI models").set_defaults(func=cmd_models)

    p = sub.add_parser("pull", help="download an AI model through Ollama")
    p.add_argument("model", nargs="?", help=f"model name (default: the one in your config, or {DEFAULT_MODEL})")
    p.set_defaults(func=cmd_pull)

    p = sub.add_parser("sort", help="classify and label emails (simulation unless --apply)")
    p.add_argument("--model", help="use this model instead of the one in the config")
    p.add_argument("--limit", type=int, help="number of emails to sort (default: max_mails from the config)")
    p.add_argument("--archive", action="store_true", help="also archive the categories marked archivable")
    p.add_argument("--apply", action="store_true", help="really change the mailbox (default: simulation)")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--unread-only", action="store_true", help="only look at unread emails")
    p.add_argument("--fresh", action="store_true", help="ignore stored categories and ask the AI again")
    p.set_defaults(func=cmd_sort)

    p = sub.add_parser("mark-read", help="mark all unread emails as read (simulation unless --apply)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_mark_read)

    p = sub.add_parser("undo", help="undo a previous run")
    p.add_argument("run_id", type=int)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_undo)

    p = sub.add_parser("history", help="list the runs, or the details of one run")
    p.add_argument("run_id", type=int, nargs="?")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--purge", action="store_true", help="delete the whole history")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("ui", help="open the web interface in your browser")
    p.add_argument("--port", type=int, help="port to listen on (default: any free port)")
    p.add_argument("--no-browser", action="store_true", help="print the address instead of opening it")
    p.set_defaults(func=cmd_ui)

    sub.add_parser(
        "selfcheck", help="check that this installation is complete (used on the packaged app)"
    ).set_defaults(func=cmd_selfcheck)

    return parser




def main(argv: list[str] | None = None) -> int:
    # Subjects can contain characters the Windows console cannot display: never crash on them.
    # Les objets peuvent contenir des caractères que la console Windows ne sait pas afficher : ne jamais planter.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw)
    if not getattr(args, "func", None):
        args = parser.parse_args(raw + ["ui"])

    try:
        return args.func(args) or 0
    except AuthError as error:
        _fail(f"{error}\nReconnect with: mailsortr connect")
        return 2
    except OllamaError as error:
        _fail(str(error))
        return 3
    except (ProviderError, BusyError, ValueError) as error:  # ConfigError is a ValueError
        _fail(str(error))
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
