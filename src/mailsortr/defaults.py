"""Built-in default configuration, used by `mailsortr init` and later by the setup wizard.
Configuration par défaut intégrée, utilisée par `mailsortr init` puis par l'assistant de configuration.
"""

from __future__ import annotations

# (id, English name, English description, French name, French description, archivable)
_CATEGORIES = [
    ("BANK", "Banking", "Bank accounts, cards, transfers, statements, loans, insurance.",
     "Banque", "Comptes bancaires, cartes, virements, relevés, crédits, assurances.", False),
    ("BILLS", "Bills", "Utility, phone and internet bills, paid subscriptions.",
     "Factures", "Factures d'énergie, de téléphone et d'internet, abonnements payants.", False),
    ("ORDERS", "Orders", "Purchases, receipts, parcel tracking, deliveries, returns.",
     "Commandes", "Achats, reçus, suivi de colis, livraisons, retours.", False),
    ("ADMIN", "Admin", "Taxes, health, housing, official documents, appointments.",
     "Administratif", "Impôts, santé, logement, documents officiels, rendez-vous.", False),
    ("WORK", "Work", "Job offers, recruiters, employer, professional clients, training.",
     "Travail", "Offres d'emploi, recruteurs, employeur, clients professionnels, formations.", False),
    ("ACCOUNTS", "Accounts", "Security alerts, verification codes, automatic tool notifications.",
     "Comptes", "Alertes de sécurité, codes de vérification, notifications automatiques d'outils.", False),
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