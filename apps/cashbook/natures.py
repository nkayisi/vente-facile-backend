"""
La NATURE d'une catégorie de dépense.

┌──────────────────────────────────────────────────────────────────────────────┐
│ ⚠ DEPUIS LE 2026-12-20, LA NATURE NE DÉCIDE PLUS DE RIEN.                    │
│                                                                              │
│ Il n'existe plus de bénéfice net : aucune dépense, de quelque nature qu'elle │
│ soit, ne réduit le bénéfice (`apps/reports/benefice.py`). Le champ et ce     │
│ module restent en base, dormants : les retirer est un lot à part (client     │
│ d'abord, serveur ensuite, car le terminal tire cette colonne).               │
│                                                                              │
│ Ce qui suit décrit l'ancienne règle, gardée pour l'historique.               │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ (ANCIENNE RÈGLE) SEULE UNE CHARGE RÉDUISAIT LE BÉNÉFICE NET.                 │
│                                                                              │
│ Toute dépense payée était retirée du bénéfice net, quelle que soit sa        │
│ catégorie. Or les marchands saisissent en dépense :                          │
│                                                                              │
│ - l'achat de la marchandise qu'ils revendent, dont le coût est DÉJÀ dans le  │
│   coût des articles vendus : il était retiré deux fois ;                     │
│ - l'argent que le propriétaire prend pour lui, qui n'est pas une perte de    │
│   la boutique ;                                                              │
│ - un équipement (terminal, frigo), qui est un investissement.                │
│                                                                              │
│ La nature se lit AU JOUR DU RAPPORT : reclasser une catégorie réécrit        │
│ l'historique du bénéfice net, et c'est voulu (le marchand corrige un         │
│ classement, pas une écriture).                                               │
└──────────────────────────────────────────────────────────────────────────────┘

Module PUR (bibliothèque standard seule) : la migration de données recopie
l'heuristique au lieu de l'importer, et un test vérifie que les deux disent la
même chose.
"""
from __future__ import annotations

import unicodedata
from typing import Optional

CHARGE = 'charge'
ACHAT_MARCHANDISES = 'goods_purchase'
RETRAIT_PROPRIETAIRE = 'owner_withdrawal'
EQUIPEMENT = 'equipment'

#: Dans l'ordre d'affichage. Les valeurs sont celles de la colonne.
CHOIX = (
    (CHARGE, 'Charge'),
    (ACHAT_MARCHANDISES, 'Achat de marchandises'),
    (RETRAIT_PROPRIETAIRE, 'Retrait du propriétaire'),
    (EQUIPEMENT, 'Équipement'),
)
LIBELLES = dict(CHOIX)

#: Les catégories que tout établissement reçoit, en plus des charges d'origine.
#: Elles donnent au marchand l'endroit où ranger ce qui n'est pas une charge.
CATEGORIES_PAR_DEFAUT = (
    ('Achat de marchandises', 'GOODS_PURCHASE', ACHAT_MARCHANDISES),
    ('Retrait du propriétaire', 'OWNER_WITHDRAWAL', RETRAIT_PROPRIETAIRE),
    ('Équipement', 'EQUIPMENT', EQUIPEMENT),
)

# ┌──────────────────────────────────────────────────────────────────────────┐
# │ UNE PROPOSITION, JAMAIS UNE DÉCISION.                                    │
# │                                                                          │
# │ Le nom d'une catégorie vient du marchand : « Achat » peut être celui de  │
# │ fournitures de bureau, « Retrait » des frais de mobile money. Classer    │
# │ d'office retirerait une vraie charge du bénéfice sans que personne l'ait │
# │ décidé. On PROPOSE, le propriétaire confirme d'un geste.                 │
# │                                                                          │
# │ ⚠ « Fournitures » N'EST JAMAIS UN ACHAT DE MARCHANDISES : c'est une      │
# │ catégorie d'origine, et une charge (papier, sacs, encre). L'exclusion    │
# │ passe AVANT tout le reste.                                               │
# │                                                                          │
# │ L'ordre compte : « Achat de matériel » est un équipement, pas un achat   │
# │ de marchandises.                                                         │
# └──────────────────────────────────────────────────────────────────────────┘
_JAMAIS = ('fourniture',)
_MOTS = (
    (EQUIPEMENT, ('equipement', 'materiel', 'investissement', 'mobilier', 'immobilisation', 'outillage')),
    (RETRAIT_PROPRIETAIRE, ('retrait', 'prelevement', 'proprietaire', 'patron', 'dividende')),
    (ACHAT_MARCHANDISES, ('marchandise', 'approvision', 'reassort', 'ravitaill', 'grossiste', 'fournisseur', 'stock', 'achat')),
)


def normaliser(nom: str) -> str:
    """Minuscules, sans accent : « Électricité » et « electricite » se valent."""
    decompose = unicodedata.normalize('NFKD', nom or '')
    return ''.join(c for c in decompose if not unicodedata.combining(c)).lower()


def proposer_nature(nom: str) -> Optional[str]:
    """
    La nature que le nom évoque, ou None quand il évoque une charge (le défaut).

    Ne rend jamais `CHARGE` : une proposition qui confirmerait le défaut n'a
    rien à demander au propriétaire.
    """
    texte = normaliser(nom)
    if not texte or any(mot in texte for mot in _JAMAIS):
        return None
    for nature, mots in _MOTS:
        if any(mot in texte for mot in mots):
            return nature
    return None
