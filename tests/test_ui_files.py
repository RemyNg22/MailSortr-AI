# Checks on the web page files: translations and browser safety rules.
# Vérifications des fichiers de la page web : traductions et règles de sécurité du navigateur.
import json
import re
from pathlib import Path

STATIC = Path(__file__).parent.parent / "src" / "mailsortr" / "web" / "static"
LANGUAGES = ("en", "fr")


def load(code: str) -> dict:
    return json.loads((STATIC / "i18n" / f"{code}.json").read_text(encoding="utf-8"))


def read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def test_both_languages_have_the_same_keys():
    assert set(load("en")) == set(load("fr"))


def test_no_empty_translation():
    for code in LANGUAGES:
        assert all(isinstance(text, str) and text.strip() for text in load(code).values())


def test_every_key_used_by_the_page_exists():
    used = set(re.findall(r'data-i18n="([^"]+)"', read("index.html")))
    used |= set(re.findall(r'\bt\("([^"]+)"', read("app.js")))
    # Keys that app.js builds from a variable. / Clés que app.js construit à partir d'une variable.
    used |= {f"error.{c}" for c in (
        "auth", "busy", "config", "invalid", "provider", "ollama", "internal",
        "http", "forbidden", "network",
    )}
    used |= {f"job.{k}" for k in ("sort", "apply", "mark_read", "undo", "pull", "authorize", "benchmark")}
    used |= {f"perf.{mode}Help" for mode in ("auto", "fast", "balanced", "precision")}
    used |= {f"mode.{m}" for m in ("sort", "sort_archive", "mark_read")}
    used |= {f"runstatus.{s}" for s in ("RUNNING", "FINISHED", "CANCELLED", "INTERRUPTED", "FAILED")}
    used |= {f"actionstatus.{s}" for s in ("PENDING", "DONE", "FAILED", "SIMULATED", "UNDONE")}
    used |= {f"actiontype.{a}" for a in ("LABEL", "ARCHIVE", "MARK_READ")}
    used |= {"result.apply.simulated", "result.apply.done",
             "result.markread.simulated", "result.markread.done"}
    for code in LANGUAGES:
        missing = used - set(load(code))
        assert not missing, (code, sorted(missing))


def test_page_respects_the_content_security_policy():
    # No inline script, inline style or inline event handler.
    # Ni script, ni style, ni gestionnaire d'événement intégrés.
    html = read("index.html")
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)
    assert " style=" not in html
    assert not re.search(r"\son[a-z]+=", html.lower())


def test_untrusted_text_is_never_inserted_as_html():
    # Senders and subjects come from emails: textContent only.
    # Les expéditeurs et objets viennent des e-mails : textContent uniquement.
    script = read("app.js")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in script, forbidden

def test_setup_controls_and_translations():
    html = read("index.html")
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    controls = set(re.findall(r'\$\("((?:setup-|wizard-)[^"]+)"\)', read("app.js")))
    assert controls <= set(ids)
    en, fr = load("en"), load("fr")
    for key in ("setup.config.title", "setup.ollama.title", "setup.gmail.title", "tab.categories"):
        assert en[key] and fr[key]
    for key in en:
        assert sorted(re.findall(r"{\w+}", en[key])) == sorted(re.findall(r"{\w+}", fr[key])), key
