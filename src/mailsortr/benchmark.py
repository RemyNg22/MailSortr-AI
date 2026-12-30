"""Offline synthetic benchmark. / Mesure locale sur des messages fictifs."""
import json
import os
import platform
import time
from collections import Counter

import requests

from mailsortr.classifier.ollama_client import OllamaClient, OllamaError
from mailsortr.config import Category, LLMConfig, parse_config
from mailsortr.defaults import default_config

# Five subjects per row, French and English. / Cinq objets par ligne, français et anglais.
CASES = """
RDV NORMAL|Confirmation de votre RDV|Appointment confirmed|Votre rendez-vous est annulé|Booking confirmed for your consultation|Report de votre rendez-vous
RDV IMPORTANT|RDV demain à 10 h|Your appointment is tomorrow|Rappel de consultation demain|Dentist appointment today|Rendez-vous médical aujourd’hui
PROMO LOW|Assurance auto à -20 %|Save 30% on home insurance|Offre exclusive pour votre mutuelle|Get our best loan rates|Soldes sur les abonnements
PROMO LOW|Assurance habitation : deux mois offerts|Flash sale on flights|Profitez de nos offres de rentrée|Save on your next hotel stay|Dernier jour pour profiter de nos réductions
BILLS NORMAL|Facture Amazon disponible|Your Apple invoice|Facture acquittée de votre commande|Your monthly electricity bill is ready|Votre facture internet est disponible
BILLS IMPORTANT|Facture à payer avant demain|Invoice overdue|Relance pour facture impayée|Your phone bill is due today|Facture à régler sous 48 h
ORDERS NORMAL|Votre commande est expédiée|Parcel out for delivery|Retour de commande accepté|Your order is confirmed|Colis livré en point relais
MARKET NORMAL|Leboncoin : nouvel acheteur pour votre vélo|Vinted: a buyer sent a message|Votre annonce Leboncoin est en ligne|Vinted: new offer on your shoes|Leboncoin : message au sujet du canapé
JOBS LOW|Leboncoin : offre d’emploi en CDI|New job alert for plumbers|Alerte emploi développeur|New vacancies near you|Offres de stage cette semaine
WORK NORMAL|Compte rendu du comité de direction|Team meeting minutes|Planning de l’équipe|Quarterly project report from your manager|Notes de réunion du service
BANK NORMAL|Votre relevé bancaire mensuel|Bank transfer received|Prélèvement effectué|Your bank statement is available|Votre nouvelle carte bancaire est expédiée
INSURANCE NORMAL|Votre attestation d’assurance|Insurance policy renewed|Suivi de votre sinistre|Your car insurance certificate|Votre contrat d’assurance habitation
HEALTH NORMAL|Résultats de votre prise de sang|Lab results available|Remboursement de vos soins|Your medical test results|Compte rendu de radiologie
ADMIN NORMAL|Avis d’imposition disponible|Tax return received|Votre passeport est prêt|Government certificate issued|Confirmation de déclaration fiscale
HOUSING NORMAL|Quittance de loyer|Your lease renewal|Assemblée générale des copropriétaires|Notice from your landlord|État des lieux du logement
TRAVEL NORMAL|Billet de train Paris Lyon|Flight reservation confirmed|Vos billets d’avion|Your hotel booking|Carte d’embarquement disponible
ACCOUNTS CRITICAL|Connexion suspecte depuis un appareil inconnu|Unauthorized login detected|Intrusion confirmée sur votre compte|Your account has been compromised|Accès frauduleux détecté
NEWS LOW|Notre lettre d’information mensuelle|Weekly editorial digest|Les articles de la semaine|Science newsletter|Revue de presse hebdomadaire
SOCIAL LOW|Instagram : nouvelle mention|LinkedIn: new connection request|Nouveau commentaire Facebook|Strava: new follower|Instagram : nouvelle publication
CAR NORMAL|Contrôle technique du véhicule effectué|Car maintenance report|Révision de votre voiture terminée|Garage repair report|Bilan mécanique du véhicule
"""


def cases():
    for row in CASES.strip().splitlines():
        target, *subjects = row.split("|")
        for subject in subjects:
            yield (*target.split(), subject)


def hardware():
    info = {"os": platform.system(), "cpu": platform.processor(), "threads": os.cpu_count()}
    try:
        if os.name == "nt":
            import ctypes
            import winreg
            memory = ctypes.c_ulonglong()
            if ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory(ctypes.byref(memory)):
                info["ram_bytes"] = memory.value * 1024
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                info["cpu"] = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
            info["adapters"] = []
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}") as devices:
                for i in range(winreg.QueryInfoKey(devices)[0]):
                    name = winreg.EnumKey(devices, i)
                    if name.isdecimal():
                        try:
                            with winreg.OpenKey(devices, name) as key:
                                info["adapters"].append(winreg.QueryValueEx(key, "DriverDesc")[0])
                        except OSError:
                            continue
        elif hasattr(os, "sysconf"):
            info["ram_bytes"] = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError):
        pass
    return info


def placement(model):
    size, gpu = model.get("size"), model.get("size_vram")
    if not size or gpu is None:
        return {"placement": "unknown"}
    return {"placement": "CPU" if not gpu else "GPU" if gpu >= size else "CPU/GPU",
            "model_bytes": size, "gpu_bytes": gpu, "digest": model.get("digest"),
            "context": model.get("context_length")}


def evaluate(client, start_index, limit, *, language="fr", ai_only=False, rows=None, metrics=None):
    config = parse_config(default_config(language))
    car = Category("CAR", "Automobile", "Entretien, contrôle technique et réparations automobiles."
                   if language == "fr" else "Vehicle maintenance, inspections and repairs.")
    counts = Counter()
    selected = list(cases())[start_index:start_index + limit]
    for index, (expected, priority, subject) in enumerate(selected, start_index):
        categories = config.all_categories
        if index >= 95:
            categories = (*config.categories, car, categories[-1])
        before = time.monotonic()
        offset = len(metrics) if metrics is not None else 0
        result = client.classify_result(categories, "demo@example.invalid", subject, "", ai_only=ai_only)
        elapsed = time.monotonic() - before
        actual, level = result.category, result.importance
        counts["total"] += 1
        counts["correct"] += actual == expected
        counts["importance"] += level == priority
        urgent = priority in ("IMPORTANT", "CRITICAL")
        protected = level in ("IMPORTANT", "CRITICAL")
        counts["protected"] += urgent and protected
        counts["urgent"] += urgent
        counts["custom_total"] += expected == "CAR"
        counts["custom"] += expected == actual == "CAR"
        counts["unsafe"] += urgent and not protected and any(c.archive and c.id == actual for c in categories)
        if rows is not None:
            calls = metrics[offset:]
            counts["local"] += not calls
            counts["calls"] += len(calls)
            counts["second_pass"] += len(calls) > 1
            rows.append(dict(index=index, subject=subject, expected=expected, priority=priority,
                             actual=actual, importance=level, seconds=round(elapsed, 6), requests=calls))
        else:
            print(index, subject, expected, priority, "->", actual, level, round(elapsed, 2), flush=True)
    return counts


def recommend(models, ram, current, runtime, seconds=None):
    """Prefer a small installed chat model. / Privilégier un modèle local adapté."""
    budget = min((ram or 8 * 2**30) * 0.4, 4 * 2**30)
    if runtime.get("placement") == "GPU" and (seconds is None or seconds < 15):
        return current
    candidates = []
    for model in models:
        name = model.get("name") or model.get("model")
        size = model.get("size") or 0
        if not name or not size or "embed" in name.lower() or "cloud" in name.lower():
            continue
        if seconds is not None and seconds >= 15 and name == current:
            continue
        if size <= budget:
            candidates.append((size, name))
    if candidates:
        return max(candidates)[1]
    return "qwen3:1.7b" if budget < 2 * 2**30 or (seconds or 0) >= 15 else "qwen3:4b"


def quick_test(client, language, ctx):
    # Same inputs on every machine. / Mêmes exemples sur chaque machine.
    config = parse_config(default_config(language))
    samples = list(cases())
    inputs = [samples[i] for i in (0, 10, 81)]
    correct = importance = 0
    durations = []
    ctx.progress(0, len(inputs))
    for expected, priority, subject in inputs:
        if ctx.cancelled():
            return {"cancelled": True}
        started = time.monotonic()
        result = client.classify_result(config.all_categories, "demo@example.invalid", subject, "",
                                        ai_only=True)
        durations.append(time.monotonic() - started)
        correct += result.category == expected
        importance += result.importance == priority
        ctx.progress(len(durations), len(inputs))
    if ctx.cancelled():
        return {"cancelled": True}
    runtime = placement(client.running_model())
    mean = sum(durations) / len(inputs)
    return dict(model=client.model, mode=client.mode, total=len(inputs), correct=correct,
                importance=importance, mean=mean, first=durations[0], runtime=runtime,
                suggestion=recommend(client.installed_models(), hardware().get("ram_bytes"),
                                     client.model, runtime, mean))


def run(args):
    samples = len(list(cases()))
    if args.start < 0 or args.start >= samples or args.limit < 1:
        raise ValueError(f"Choose --start 0..{samples - 1} and --limit >= 1.")
    rows, metrics = [], []

    def record(response, **kwargs):
        if response.ok and response.url.endswith("/api/chat"):
            data = response.json()
            metrics.append({k: data.get(k) for k in (
                "load_duration", "prompt_eval_duration", "eval_duration", "total_duration",
                "prompt_eval_count", "eval_count")})

    with requests.Session() as session:
        session.trust_env = False
        session.hooks["response"].append(record)
        client = OllamaClient(LLMConfig(model=args.model), session=session)
        version = client.version()
        if not client.has_model():
            raise OllamaError(f"Model not installed: {args.model}. Run mailsortr models.")
        report = dict(suite=1, model=args.model, language=args.language, ai_only=args.ai_only,
                      ollama=version, hardware=hardware(), rows=rows)
        start = time.monotonic()
        counts = evaluate(client, args.start, args.limit, language=args.language,
                          ai_only=args.ai_only, rows=rows, metrics=metrics)
        report.update(counts=counts, seconds=round(time.monotonic() - start, 6))
        report["mean_seconds"] = round(report["seconds"] / counts["total"], 6)
        report["placement"] = "local rules"
        if metrics:
            report.update(placement(client.running_model()))
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return
    fr = args.language == "fr"
    hw = report["hardware"]
    print(hw["os"], hw["cpu"], hw["threads"], "threads")
    if hw.get("ram_bytes"):
        print("RAM", round(hw["ram_bytes"] / 2**30, 1), "GiB")
    for adapter in hw.get("adapters", []):
        print("GPU", adapter)
    print("Ollama", version, args.model, report["placement"])
    if "gpu_bytes" in report:
        print("GPU", round(report["gpu_bytes"] / 2**30, 2), "/", round(report["model_bytes"] / 2**30, 2), "GiB")
    for row in rows:
        print(row["index"], row["subject"], "→", row["actual"], row["importance"], row["seconds"], "s")
    total = counts["total"]
    print("Catégories" if fr else "Categories", f"{counts['correct']}/{total}",
          "· Importance", f"{counts['importance']}/{total}")
    print("Règles locales" if fr else "Local rules", counts["local"], "· Ollama", counts["calls"])
    print("Moyenne" if fr else "Mean", report["mean_seconds"], "s")
    for key in ("load_duration", "prompt_eval_duration", "eval_duration"):
        print(key, round(sum(m[key] or 0 for m in metrics) / 1e9, 3), "s")
