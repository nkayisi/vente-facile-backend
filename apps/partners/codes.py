"""
Les codes de parrainage : leur forme, leur clé, leur tirage.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN CODE SE DIT À L'ORAL, ET SE TAPE SUR UN TÉLÉPHONE.                        │
│                                                                              │
│ Un code GÉNÉRÉ ne porte ni 0/O ni 1/I/L : on ne les distingue ni à la voix   │
│ ni dans toutes les polices. Un code CHOISI peut en porter (« JEAN-LIMETE » se│
│ retient mieux), et c'est sa CLÉ qui les ramène à une seule forme : O vaut 0, │
│ I et L valent 1, espaces et tirets disparaissent. Deux codes qu'on confond à │
│ l'oreille ont donc la même clé, et la seconde est refusée à la création.     │
│                                                                              │
│ ⚠ Ce fichier est la RÉFÉRENCE : `frontend/lib/parrainage/code.ts` et         │
│ `mobile/vf-marchand/src/parrainage/code.ts` le recopient, et                 │
│ `pnpm check:parrainage` les compare à lui (alphabet et correspondances).     │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

import re
import secrets

#: Les caractères d'un code GÉNÉRÉ : chiffres 2 à 9, lettres sans I, L ni O.
ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ'
TAILLE_GENEREE = 6

#: Bornes d'un code CHOISI, comptées sur sa clé.
TAILLE_MIN = 4
TAILLE_MAX = 12

#: Les confusions qu'on ramène à une seule forme dans la CLÉ.
CORRESPONDANCES = {'O': '0', 'I': '1', 'L': '1'}

_SEPARATEURS = re.compile(r'[\s\-_.]+')
_PERMIS = re.compile(r'^[A-Z0-9]+$')


class CodeInvalide(ValueError):
    """Un code choisi qui ne respecte pas la forme ; le message se lit tel quel."""


def affichage(saisie: str) -> str:
    """La forme qu'on affiche : majuscules, séparateurs retirés."""
    return _SEPARATEURS.sub('', (saisie or '').strip()).upper()


def cle(saisie: str) -> str:
    """La clé de comparaison : celle qui décide si deux codes sont le même."""
    return ''.join(CORRESPONDANCES.get(c, c) for c in affichage(saisie))


def valider_choisi(saisie: str) -> str:
    """Rend la forme affichée d'un code choisi, ou lève ``CodeInvalide``."""
    forme = affichage(saisie)
    if not _PERMIS.match(forme or '-'):
        raise CodeInvalide('Un code ne porte que des lettres et des chiffres.')
    if not TAILLE_MIN <= len(forme) <= TAILLE_MAX:
        raise CodeInvalide(
            f'Un code compte de {TAILLE_MIN} à {TAILLE_MAX} caractères.'
        )
    if not any(c.isalpha() for c in forme):
        # Un code tout en chiffres se confond avec un numéro de téléphone ou de
        # reçu, et on le dicte mal.
        raise CodeInvalide('Un code porte au moins une lettre.')
    return forme


def tirer(est_pris) -> str:
    """Un code GÉNÉRÉ que ``est_pris(cle)`` dit libre.

    31 caractères sur 6 positions : près de 900 millions de codes, donc le
    retirage est rarissime ; la boucle est bornée pour qu'un défaut de
    ``est_pris`` (qui dirait tout pris) ne tourne pas sans fin.
    """
    for _ in range(50):
        candidat = ''.join(secrets.choice(ALPHABET) for _ in range(TAILLE_GENEREE))
        if not est_pris(cle(candidat)):
            return candidat
    raise RuntimeError('Aucun code libre après 50 tirages.')
