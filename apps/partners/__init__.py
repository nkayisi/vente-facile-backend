"""
Parrainage : partenaires de terrain, agents, codes et commissions.

┌──────────────────────────────────────────────────────────────────────────────┐
│ MODULE ISOLÉ, À SENS UNIQUE.                                                 │
│                                                                              │
│ Il lit les établissements, les comptes, les paiements d'abonnement et les    │
│ ventes ; AUCUN module existant ne l'importe. Il se branche sur les points    │
│ d'accroche de `apps.core.extensions` (création d'établissement, paiement     │
│ confirmé, connexion), et seulement quand `PARTNERS_ENABLED` est vrai.        │
│ `tests/test_isolation.py` refuse tout import de ce module ailleurs.          │
└──────────────────────────────────────────────────────────────────────────────┘
"""
