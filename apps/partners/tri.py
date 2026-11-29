"""
Le tri des listes du module : par le SERVEUR, et seulement sur des clés NOMMÉES.

┌──────────────────────────────────────────────────────────────────────────────┐
│ ON TRIE TOUTE LA LISTE, PAS LA PAGE AFFICHÉE.                                │
│                                                                              │
│ Trier dans le navigateur ne rangerait que les vingt lignes reçues : un      │
│ « du plus ancien » sur la page 1 ne montrerait pas le plus ancien. Le client │
│ envoie `?tri=cle` (ou `-cle` pour l'ordre inverse) ; chaque vue déclare les  │
│ clés qu'elle accepte (`tris`) et son ordre par défaut (`tri_defaut`).        │
│                                                                              │
│ ⚠ `TriNomme` REMPLACE les filtres globaux de DRF (`OrderingFilter`,          │
│ `SearchFilter`) sur les vues du module. L'`OrderingFilter` acceptait tout    │
│ champ du sérialiseur : un agent pouvait trier ses commissions sur `basis` ou │
│ `rate`, des valeurs qu'il ne voit pas. Une clé inconnue retombe ici sur      │
│ l'ordre par défaut, sans erreur ni effet.                                    │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

from django.db.models import F
from rest_framework.filters import BaseFilterBackend


def _expression(champ: str, inverse: bool):
    descendant = champ.startswith('-') != inverse
    expression = F(champ.lstrip('-'))
    # Une valeur absente (aucune vente, aucun contrat) va toujours en fin de
    # liste, dans un sens comme dans l'autre : elle ne dit rien du classement.
    return expression.desc(nulls_last=True) if descendant else expression.asc(nulls_last=True)


def ordres(demande: str, tris: dict, defaut) -> list:
    """Les expressions d'ordre pour `?tri=` ; l'ordre par défaut si la clé est inconnue."""
    cle = (demande or '').strip()
    inverse = cle.startswith('-')
    champs = tris.get(cle.lstrip('-')) if cle else None
    if not champs:
        champs, inverse = tuple(defaut), False
    # La clé primaire départage : sans elle, deux lignes à égalité changent de
    # page d'une requête à l'autre, et l'une se voit deux fois quand l'autre disparaît.
    return [_expression(c, inverse) for c in champs] + [F('pk').asc()]


def trier(queryset, request, tris: dict, defaut):
    """Le tri d'une liste qui n'est pas une vue générique (les boutiques de l'espace)."""
    return queryset.order_by(*ordres(request.query_params.get('tri', ''), tris, defaut))


class TriNomme(BaseFilterBackend):
    """Le seul filtre des listes du module : `?tri=` sur les clés de `view.tris`."""

    def filter_queryset(self, request, queryset, view):
        return trier(queryset, request, getattr(view, 'tris', {}), getattr(view, 'tri_defaut', ('-created_at',)))


#: À poser sur chaque liste du module (`filter_backends = FILTRES`).
FILTRES = [TriNomme]
