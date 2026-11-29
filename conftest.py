"""
Ce que la suite garantit, quel que soit le `.env` du poste qui la lance.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LE PARRAINAGE EST ÉTEINT PAR DÉFAUT DANS LES TESTS.                          │
│                                                                              │
│ Les réglages de test sont ceux de l'application (`app.settings`), qui lisent │
│ le `.env`. Un développeur qui y allume `PARTNERS_ENABLED` pour voir le module│
│ au navigateur ferait brancher ses récepteurs AU DÉMARRAGE (`ready()`), donc  │
│ pour TOUS les tests : ceux qui éprouvent « module éteint » (un code ignoré à │
│ l'inscription, aucun récepteur, les budgets de requêtes) tomberaient pour    │
│ une raison qui n'est pas la leur. Mesuré le 2026-11-26 : une suite lancée    │
│ ainsi échouait dès les gardes de `apps/core`.                                │
│                                                                              │
│ Les tests du module l'allument cas par cas (`AvecParrainage`), qui rebranche │
│ puis débranche : ils ne dépendent pas de cet état de départ.                 │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Ce fichier vit hors de `apps/` : la garde d'isolation du module (rien hors de
lui ne l'importe) balaie `apps/` et `app/`, et c'est voulu. Ceci n'est pas du
code de l'application, c'est l'état de départ de la suite.
"""
import pytest


@pytest.fixture(autouse=True, scope='session')
def _parrainage_eteint_par_defaut():
    from django.test import override_settings

    from apps.partners.branchement import debrancher

    reglage = override_settings(PARTNERS_ENABLED=False)
    reglage.enable()
    debrancher()
    yield
    reglage.disable()
