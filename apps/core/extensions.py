"""
Points d'accroche nommés : ce que le reste de la plateforme ANNONCE, sans savoir
qui écoute.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN MODULE BRANCHÉ ICI N'EST IMPORTÉ PAR PERSONNE.                            │
│                                                                              │
│ Le parrainage (`apps.partners`) doit pouvoir évoluer, ou être coupé, sans    │
│ qu'une ligne de l'inscription, de la connexion ou du paiement ne change. Ces │
│ trois modules envoient donc un signal ; le parrainage s'y branche s'il est   │
│ allumé. Ce fichier n'importe aucune application du projet, et c'est tenu par │
│ `apps/partners/tests/test_isolation.py`.                                     │
└──────────────────────────────────────────────────────────────────────────────┘

Trois points, et pas un de plus sans le nommer ici (`POINTS_D_EXTENSION`) :

| Signal | Envoyé par | Ce qu'un récepteur peut faire |
| --- | --- | --- |
| `etablissement_cree` | fin de `OrganizationService.create_organization`, DANS sa transaction | refuser par une `ValidationError` (tout est annulé) ; toute autre erreur est journalisée et la création passe |
| `paiement_abonnement_confirme` | `complete_pending_moko_payment`, APRÈS commit, sur la vraie transition | rien qui puisse défaire le paiement : il est déjà écrit |
| `profil_de_connexion` | les deux portes de connexion | ajouter des clés au profil rendu, jamais en remplacer |

⚠ L'ARGENT ENCAISSÉ PRIME, ET L'INSCRIPTION AUSSI. Un récepteur défaillant ne
doit faire perdre ni un paiement confirmé, ni une inscription, ni une connexion.
Seul un REFUS voulu (une `ValidationError`) remonte, et seulement depuis
`etablissement_cree`, où il annule ce qu'il doit annuler.
"""
from __future__ import annotations

import logging

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.dispatch import Signal
from rest_framework.exceptions import ValidationError as DRFValidationError

logger = logging.getLogger(__name__)


#: Un établissement vient d'être créé. Arguments : ``organization``, ``user``
#: (le propriétaire), ``extension`` (les champs que le formulaire ne déclare pas,
#: jamais le mot de passe) et ``source`` (d'où vient la création).
etablissement_cree = Signal()

#: Un paiement d'abonnement Mobile Money vient d'être confirmé par l'opérateur.
#: Argument : ``payment_id``. Envoyé après le commit : le paiement est acquis.
paiement_abonnement_confirme = Signal()

#: Un compte se connecte. Arguments : ``user``, ``request``. Un récepteur rend un
#: dictionnaire de clés à ajouter au profil rendu par la connexion.
profil_de_connexion = Signal()

POINTS_D_EXTENSION = (
    etablissement_cree,
    paiement_abonnement_confirme,
    profil_de_connexion,
)


def diffuser_protege(signal: Signal, sender, **kwargs):
    """Envoie ``signal`` dans un point de sauvegarde.

    Un REFUS voulu (``ValidationError`` de DRF ou de Django) remonte : la
    transaction de l'appelant l'annule, et c'est ce qu'on attend d'un refus.
    Toute autre erreur est journalisée, le point de sauvegarde est annulé, et
    l'acte continue : un défaut d'un module branché ne fait pas échouer une
    inscription.

    ⚠ Le point de sauvegarde n'est pas une précaution de style : une erreur de
    base levée par un récepteur laisserait sinon la transaction de l'appelant
    inutilisable, et la création échouerait au premier `save` suivant.
    """
    if not signal.has_listeners(sender):
        return []
    try:
        with transaction.atomic():
            return signal.send(sender, **kwargs)
    except (DRFValidationError, DjangoValidationError):
        raise
    except Exception:  # noqa: BLE001 - c'est précisément l'objet de cette fonction
        logger.exception("Un récepteur de %s a échoué ; l'acte continue.", _nom(signal))
        return []


def diffuser_apres_commit(signal: Signal, sender, **kwargs) -> None:
    """Envoie ``signal`` une fois la transaction courante validée.

    Hors transaction, l'envoi part tout de suite (règle de
    ``transaction.on_commit``). Chaque récepteur est isolé (``send_robust``) et
    l'envoi lui-même est ``robust`` : une erreur n'atteint jamais l'acte qui l'a
    déclenché, ni le gestionnaire du journal de synchronisation qui l'entoure.
    """
    if not signal.has_listeners(sender):
        return

    def envoyer():
        for recepteur, resultat in signal.send_robust(sender, **kwargs):
            if isinstance(resultat, Exception):
                logger.error(
                    'Le récepteur %r de %s a échoué.', recepteur, _nom(signal),
                    exc_info=resultat,
                )

    transaction.on_commit(envoyer, robust=True)


#: Ce qu'un module branché ne pose JAMAIS dans un profil, même absent.
#:
#: ⚠ « Ne rien remplacer » ne suffisait pas, et le test l'a montré : la porte du
#: terminal ne porte pas `is_staff`, donc un module pouvait l'y AJOUTER. Une clé
#: qui décide d'un droit ou d'une identité n'appartient qu'à la plateforme.
CLES_RESERVEES = frozenset({
    'id', 'email', 'is_staff', 'is_superuser', 'is_active',
    'must_change_password', 'role', 'permissions',
})


def contributions(signal: Signal, sender, *, deja, **kwargs) -> dict:
    """Rassemble les clés que les récepteurs ajoutent, sans écraser ``deja``.

    Une clé déjà présente (ou déjà apportée par un autre récepteur), ou RÉSERVÉE
    (`CLES_RESERVEES`), est ignorée et journalisée : un module branché n'a pas le
    droit de réécrire ce que le profil dit, ni de décider d'un droit. Un
    récepteur défaillant est ignoré.
    """
    if not signal.has_listeners(sender):
        return {}
    ajouts: dict = {}
    for recepteur, resultat in signal.send_robust(sender, **kwargs):
        if isinstance(resultat, Exception):
            logger.error(
                'Le récepteur %r de %s a échoué.', recepteur, _nom(signal),
                exc_info=resultat,
            )
            continue
        if not isinstance(resultat, dict):
            continue
        for cle, valeur in resultat.items():
            if cle in deja or cle in ajouts or cle in CLES_RESERVEES:
                logger.warning('Clé %r déjà présente : ignorée (%r).', cle, recepteur)
                continue
            ajouts[cle] = valeur
    return ajouts


def _nom(signal: Signal) -> str:
    for nom, valeur in globals().items():
        if valeur is signal:
            return nom
    return repr(signal)
