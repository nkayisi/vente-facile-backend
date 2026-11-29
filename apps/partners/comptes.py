"""
Les comptes du réseau : création avec mot de passe provisoire, fermeture.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN MOT DE PASSE PROVISOIRE SE DICTE, ET SE CHANGE À LA PREMIÈRE CONNEXION.   │
│                                                                              │
│ Même forme que celui que l'administration dicte au téléphone                 │
│ (`frontend/lib/admin/mot-de-passe.ts`) : trois groupes de quatre, minuscules │
│ et chiffres, sans 0/o ni 1/l/i. Le compte porte `must_change_password` : le  │
│ serveur refuse tout le reste tant que le titulaire ne l'a pas changé, sur le │
│ web comme sur le terminal. Celui qui le remet n'en garde aucun usage.        │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

import secrets

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction

User = get_user_model()

ALPHABET_MOT_DE_PASSE = 'abcdefghjkmnpqrstuvwxyz23456789'
GROUPES, TAILLE_GROUPE = 3, 4


def _conforme(candidat: str) -> bool:
    nu = candidat.replace('-', '')
    return (
        sum(c.isdigit() for c in nu) >= 2
        and sum(c.isalpha() for c in nu) >= 2
    )


def mot_de_passe_provisoire(pour=None) -> str:
    """Un mot de passe à dicter, que les validateurs du serveur acceptent.

    ⚠ Validé CONTRE LE COMPTE VISÉ quand il est connu : le validateur de
    ressemblance compare au nom et à l'e-mail du titulaire.
    """
    for _ in range(50):
        candidat = '-'.join(
            ''.join(secrets.choice(ALPHABET_MOT_DE_PASSE) for _ in range(TAILLE_GROUPE))
            for _ in range(GROUPES)
        )
        if not _conforme(candidat):
            continue
        try:
            validate_password(candidat, user=pour)
        except ValidationError:
            continue
        return candidat
    raise RuntimeError('Aucun mot de passe provisoire conforme après 50 tirages.')


def creer_compte_du_reseau(*, email, first_name, last_name, phone='') -> tuple:
    """Un compte dédié au parrainage, à mot de passe provisoire ; rend (compte, mot)."""
    compte = User(
        email=User.objects.normalize_email(email),
        first_name=first_name,
        last_name=last_name,
        phone=phone or '',
        must_change_password=True,
    )
    mot = mot_de_passe_provisoire(pour=compte)
    compte.set_password(mot)
    compte.save()
    return compte, mot


@transaction.atomic
def fermer_compte(compte) -> None:
    """Ferme un compte du réseau : plus de connexion, plus de jeton valable.

    `is_active` à faux suffit à refuser chaque requête (simplejwt vérifie le
    compte à chaque appel) ; on met en plus sur liste noire les jetons de
    rafraîchissement en cours, pour qu'aucun ne survive à une réactivation.
    """
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

    compte = User.objects.select_for_update().get(pk=compte.pk)
    if compte.is_active:
        compte.is_active = False
        compte.save(update_fields=['is_active', 'updated_at'])
    for jeton in OutstandingToken.objects.filter(user=compte):
        BlacklistedToken.objects.get_or_create(token=jeton)


@transaction.atomic
def rouvrir_compte(compte) -> None:
    compte = User.objects.select_for_update().get(pk=compte.pk)
    if not compte.is_active:
        compte.is_active = True
        compte.save(update_fields=['is_active', 'updated_at'])
