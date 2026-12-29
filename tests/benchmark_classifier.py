"""Local Ollama benchmark on synthetic mail. / Évaluation locale sur des messages fictifs."""
import argparse
import time
from collections import Counter

from mailsortr.classifier.ollama_client import OllamaClient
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


def evaluate(client, start_index, limit):
    config = parse_config(default_config("fr"))
    car = Category("CAR", "Automobile", "Entretien, contrôle technique et réparations automobiles.")
    categories = (*config.categories, car, config.all_categories[-1])
    counts = Counter()
    start = time.monotonic()
    selected = list(cases())[start_index:start_index + limit]
    for index, (expected, priority, subject) in enumerate(selected, start_index):
        before = time.monotonic()
        args = categories, "demo@example.invalid", subject, ""
        if hasattr(client, "classify_result"):
            result = client.classify_result(*args)
            actual, level = result.category, result.importance
        else:
            actual, level = client.classify(*args), None
        counts["total"] += 1
        counts["correct"] += actual == expected
        if level:
            counts["importance"] += level == priority
            counts["protected"] += priority in ("IMPORTANT", "CRITICAL") and level in ("IMPORTANT", "CRITICAL")
        counts["urgent"] += priority in ("IMPORTANT", "CRITICAL")
        counts["custom_total"] += expected == "CAR"
        counts["custom"] += expected == actual == "CAR"
        counts["unsafe"] += priority in ("IMPORTANT", "CRITICAL") and any(
            c.archive and c.id == actual for c in categories) and level not in ("IMPORTANT", "CRITICAL")
        print(index, subject, "expected", expected, priority, "got", actual, level,
              round(time.monotonic() - before, 1), "s", flush=True)
    print(dict(counts), round(time.monotonic() - start, 1))
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("--start", type=int, default=0, help="First case index (zero-based)")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if not 0 <= args.start < len(list(cases())) or args.limit < 1:
        parser.error("Choose a valid start index and a positive limit.")
    evaluate(OllamaClient(LLMConfig(model=args.model)), args.start, args.limit)
