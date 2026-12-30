"""Subject clues and priority checks. / Indices de classement et contrôle de priorité."""
import re
import unicodedata

from .prompt import Decision, PROTECTED, standard_category


def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.casefold())
                   if not unicodedata.combining(c)).replace("’", "'")


# Defaults saved before the category update. / Anciennes descriptions standard.
_LEGACY = {
    ("BANK", "Banking", "Bank accounts, cards, transfers, statements, loans, insurance."),
    ("BANK", "Banque", "Comptes bancaires, cartes, virements, relevés, crédits, assurances."),
    ("BILLS", "Bills", "Utility, phone and internet bills, paid subscriptions."),
    ("BILLS", "Factures", "Factures d'énergie, de téléphone et d'internet, abonnements payants."),
    ("ADMIN", "Admin", "Taxes, health, housing, official documents, appointments."),
    ("ADMIN", "Administratif", "Impôts, santé, logement, documents officiels, rendez-vous."),
    ("WORK", "Work", "Job offers, recruiters, employer, professional clients, training."),
    ("WORK", "Travail", "Offres d'emploi, recruteurs, employeur, clients professionnels, formations."),
    ("ACCOUNTS", "Accounts", "Security alerts, verification codes, automatic tool notifications."),
    ("ACCOUNTS", "Comptes", "Alertes de sécurité, codes de vérification, notifications automatiques d'outils."),
}

_CLEAR_SUBJECTS = {
    "RDV": r"confirmation de votre (?:rdv|rendez[ -]vous)|(?:your )?appointment (?:is )?confirmed",
    "BILLS": r"(?:votre )?facture(?: (?:edf|amazon|orange|sfr|free|apple))? (?:est )?disponible|(?:your )?invoice (?:is )?(?:ready|available)",
    "ORDERS": r"votre (?:commande|colis) (?:a ete |est )?expediee?|your (?:order|parcel) has shipped",
}


def direct_decision(categories, subject, body, hint, unsubscribe, examples):
    """Only routine confirmations. / Uniquement les confirmations sans ambiguïté."""
    if examples or unsubscribe or (hint or "").upper() not in {
        "", "NONE", "PRIMARY", "UPDATES", "CATEGORY_PERSONAL", "CATEGORY_UPDATES"
    }:
        return None
    text = normalize(subject or "").strip().rstrip(".!")
    key = next((k for k, pattern in _CLEAR_SUBJECTS.items() if re.fullmatch(pattern, text)), None)
    if not key:
        return None
    # A separate instruction or deadline needs context. / Une échéance nécessite le contexte.
    content = normalize(body or "").strip().rstrip(".!")
    if content and content != text:
        return None
    for c in categories:
        legacy = (c.id, c.name, c.description) in _LEGACY and not (c.include or c.exclude)
        if c.id != "UNSURE" and not (standard_category(c) or legacy):
            return None
    if any(c.id == key and not c.archive for c in categories):
        return Decision(key)
    return None


def candidate(sender, subject, hint, unsubscribe):
    text = normalize(subject)
    if re.search(r"\b(factures?|invoices?)\b", text) and not re.search(
            r"reduisez|economisez|save on|offre commerciale", text):
        return "BILLS"
    if re.search(r"\b(rdv|rendez[ -]vous|appointment)\b", text) and not re.search(
            r"prenez (un |votre )?rdv|offre exclusive|book (an|your) appointment", text):
        return "RDV"
    if re.search(r"\b(emploi|vacanc(?:y|ies)|job alert|job offer|recrutement)\b", text):
        return "JOBS"
    if re.search(r"\b(promo(?:tion)?s?|soldes|reductions?|flash sale|discount|"
                 r"offre exclusive|mois offerts?|save \d+)\b|[-–]\d+\s*%", text):
        return "PROMO"
    if re.search(r"\b(leboncoin|vinted)\b", sender.lower() + " " + text):
        return "MARKET"
    if "PROMOTIONS" in (hint or "").upper() and unsubscribe and not re.search(
            r"fraud|suspecte|intrusion|unauthorized|compromised|security alert", text):
        return "PROMO"
    return None


def resolve_conflict(decision, clue, categories, subject):
    # Only resolve specific overlaps. / Limiter les corrections aux confusions connues.
    by_id = {c.id: c for c in categories}
    if clue not in by_id or decision.category not in by_id:
        return decision
    current, target = by_id[decision.category], by_id[clue]
    if current.include or current.exclude or target.include or target.exclude:
        return decision
    text = normalize(subject)
    if clue == "RDV" and current.id in {"ADMIN", "HEALTH"} and re.search(
            r"confirm|rappel|reminder|annul|cancel|report de", text):
        return Decision(clue, decision.importance)
    if clue == "BILLS" and current.id == "ORDERS" and not re.search(
            r"expedie|shipped|livraison|tracking|colis|delivery|suivi", text):
        return Decision(clue, decision.importance)
    if clue == "MARKET" and current.id == "WORK" and re.search(
            r"acheteur|vendeur|annonce|buyer|seller|listing", text):
        return Decision(clue, decision.importance)
    if clue == "PROMO" and current.id in {"BANK", "INSURANCE"} and re.search(
            r"reduction|discount|[-–]\d+\s*%|mois offerts?|offre exclusive|save \d+", text
    ) and not re.search(r"fraud|alerte|warning|solde|balance|sinistre|claim", text):
        return Decision(clue, decision.importance)
    return decision


def guard(decision, subject):
    text = normalize(subject)
    level = decision.importance
    if re.search(r"connexion (suspecte|inhabituelle)|intrusion confirmee|acces frauduleux|"
                 r"unauthorized login|account has been compromised", text):
        level = "CRITICAL"
    elif level not in PROTECTED and re.search(
            r"facture (a payer|impayee|a regler)|invoice overdue|payment due|"
            r"(?:rdv|rendez[ -]vous|appointment).*(?:demain|aujourd'hui|today|tomorrow)", text):
        level = "IMPORTANT"
    return Decision(decision.category, level)
