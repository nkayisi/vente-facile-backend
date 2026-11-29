"""
Ce que le module fait quand la plateforme annonce un événement.

Chaque récepteur commence par `if not actif(): return` : un branchement resté
en place (un test qui n'aurait pas débranché) ne doit rien produire module
éteint. Ils ne sont connectés que par `branchement.py`, et nulle part ailleurs.
"""
import logging

from .interrupteur import actif

logger = logging.getLogger(__name__)


def sur_etablissement_cree(sender, *, organization, user, extension, source, **kwargs):
    """Un établissement vient d'être créé, DANS la transaction de sa création.

    Un refus (code inconnu, compte du réseau) remonte et annule l'inscription ;
    tout autre défaut laisse une `Anomaly` et laisse passer la création.
    """
    if not actif():
        return None
    from .attributions import rattacher_a_la_creation

    return rattacher_a_la_creation(
        organization=organization, user=user, extension=extension, source=source,
    )


def sur_paiement_confirme(sender, *, payment_id, **kwargs):
    """Un paiement Mobile Money vient d'être confirmé (après commit).

    On ne calcule rien ici : on demande une évaluation. Un courtier en panne est
    sans conséquence, le balayage périodique est la source de vérité.
    """
    if not actif():
        return None
    try:
        from .tasks import evaluer_paiement

        evaluer_paiement.delay(str(payment_id))
    except Exception:  # noqa: BLE001 - le balayage rattrapera
        logger.exception("Évaluation du paiement %s non demandée ; le balayage la fera.", payment_id)
    return None


def sur_connexion(sender, *, user, request=None, **kwargs):
    """Un compte du réseau est aiguillé vers l'espace du parrainage."""
    if not actif():
        return {}
    from .models import FieldAgent, Partner

    if Partner.objects.filter(user=user).exists():
        return {'espace': 'parrainage', 'espace_role': 'partenaire'}
    if FieldAgent.objects.filter(user=user).exists():
        return {'espace': 'parrainage', 'espace_role': 'agent'}
    return {}
