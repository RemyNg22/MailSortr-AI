"""Built-in default configuration, used by `mailsortr init` and later by the setup wizard.
Configuration par défaut intégrée, utilisée par `mailsortr init` puis par l'assistant de configuration.
"""

from __future__ import annotations

# (id, English name, English description, French name, French description, archivable)
_CATEGORIES = [
    ("BANK", "Banking", "Bank accounts, cards, transfers, statements and loans. Exclude advertising.",
     "Banque", "Comptes bancaires, cartes, virements, relevés et crédits. Hors publicité.", False),
    ("BILLS", "Bills", "All invoices including purchases, utilities, paid subscriptions and payment reminders.",
     "Factures", "Toutes les factures, y compris les achats, l’énergie, les abonnements et les relances de paiement.", False),
    ("RDV", "Appointments", "Appointment confirmations, reminders, changes and cancellations.",
     "RDV", "Confirmations, rappels, reports et annulations de rendez-vous, y compris médicaux.", False),
    ("INSURANCE", "Insurance", "Policies, certificates and claims. Exclude promotions.",
     "Assurances", "Contrats, attestations et sinistres. Hors publicité.", False),
    ("HEALTH", "Health", "Medical results, prescriptions and healthcare reimbursements.",
     "Santé", "Résultats médicaux, ordonnances et remboursements de soins.", False),
    ("JOBS", "Jobs", "Vacancies, job alerts, recruiting and applications.",
     "Emploi", "Offres d’emploi, alertes, recrutement et candidatures.", False),
    ("HOUSING", "Housing", "Rent, leases, landlords and property management.",
     "Immobilier", "Loyers, baux, propriétaires, copropriété et gestion immobilière.", False),
    ("TRAVEL", "Travel", "Transport tickets, travel and accommodation bookings.",
     "Voyages", "Billets de transport, réservations de voyages et hébergements.", False),
    ("MARKET", "Classifieds", "Peer-to-peer listings, buyer and seller messages on Leboncoin or Vinted.",
     "Petites annonces", "Annonces et échanges entre acheteurs et vendeurs sur Leboncoin, Vinted et sites similaires.", False),
    ("PERSONAL", "Personal", "Private correspondence with friends and family.",
     "Personnel", "Correspondance privée avec des amis ou la famille.", False),
    ("ORDERS", "Orders", "Purchases, receipts, parcel tracking, deliveries, returns.",
     "Commandes", "Achats, reçus, suivi de colis, livraisons, retours.", False),
    ("ADMIN", "Admin", "Taxes, government services and official documents.",
     "Administratif", "Impôts, services publics et documents officiels.", False),
    ("WORK", "Work", "Employer, colleagues, clients, business projects and training.",
     "Travail", "Employeur, collègues, clients professionnels, projets et formations.", False),
    ("ACCOUNTS", "Accounts and security", "Security alerts, verification codes, automatic tool notifications.",
     "Comptes et sécurité", "Alertes de sécurité, codes de vérification, notifications automatiques d'outils.", False),
    ("SOCIAL", "Social", "Notifications from social networks and community platforms.",
     "Réseaux sociaux", "Notifications des réseaux sociaux et des plateformes communautaires.", True),
    ("NEWS", "Newsletters", "Newsletters, press, editorial content without a commercial offer.",
     "Newsletters", "Newsletters, presse, contenus éditoriaux sans offre commerciale.", True),
    ("PROMO", "Promotions", "Sales, discounts, marketing offers, cold outreach.",
     "Promotions", "Soldes, réductions, offres commerciales, démarchage.", True),
]


def default_config(language: str = "en") -> dict:
    """Returns a ready-to-use configuration dictionary (valid for parse_config).
    Retourne un dictionnaire de configuration prêt à l'emploi (valide pour parse_config).
    """
    french = language == "fr"
    return {
        "language": "fr" if french else "en",
        "label_prefix": "AI",
        "max_mails": 50,
        "simulate": True,
        "llm": {"model": "qwen3:4b", "base_url": "http://127.0.0.1:11434", "timeout_seconds": 300},
        "categories": [
            {
                "id": cid,
                "name": name_fr if french else name_en,
                "description": desc_fr if french else desc_en,
                "archive": archive,
            }
            for cid, name_en, desc_en, name_fr, desc_fr, archive in _CATEGORIES
        ],
    }
