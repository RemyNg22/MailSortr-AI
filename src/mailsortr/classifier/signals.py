"""Subject clues and priority checks. / Indices de classement et contrôle de priorité."""
import re
import unicodedata

from .prompt import Decision, PROTECTED


def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.casefold())
                   if not unicodedata.combining(c)).replace("’", "'")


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
