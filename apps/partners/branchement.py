"""
Le SEUL fichier du module qui se branche aux points d'accroche.

`brancher()` est appelé par `PartnersConfig.ready()` quand le module est allumé,
et par les tests (`AvecParrainage`) qui l'allument le temps d'un cas.
`debrancher()` est son exact inverse. Les `dispatch_uid` rendent les deux
idempotents : brancher deux fois ne fait pas recevoir deux fois.
"""
from django.contrib.auth import get_user_model

from apps.core.extensions import (
    etablissement_cree,
    paiement_abonnement_confirme,
    profil_de_connexion,
)

from . import recepteurs

_BRANCHEMENTS = (
    (etablissement_cree, recepteurs.sur_etablissement_cree, 'partners.etablissement_cree'),
    (paiement_abonnement_confirme, recepteurs.sur_paiement_confirme, 'partners.paiement_confirme'),
    (profil_de_connexion, recepteurs.sur_connexion, 'partners.profil_de_connexion'),
)


def _expediteurs():
    from apps.organizations.models import Organization
    from apps.subscriptions.models import SubscriptionPayment

    return {
        etablissement_cree: Organization,
        paiement_abonnement_confirme: SubscriptionPayment,
        profil_de_connexion: get_user_model(),
    }


def brancher() -> None:
    expediteurs = _expediteurs()
    for signal, recepteur, uid in _BRANCHEMENTS:
        signal.connect(recepteur, sender=expediteurs[signal], dispatch_uid=uid, weak=False)


def debrancher() -> None:
    expediteurs = _expediteurs()
    for signal, recepteur, uid in _BRANCHEMENTS:
        signal.disconnect(recepteur, sender=expediteurs[signal], dispatch_uid=uid)
