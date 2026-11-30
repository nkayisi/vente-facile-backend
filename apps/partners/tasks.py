"""
Les tâches du module. Chacune se tait quand le module est éteint.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LE BALAYAGE EST LA SOURCE DE VÉRITÉ, LA TÂCHE À LA DEMANDE N'EST QU'UN       │
│ RACCOURCI.                                                                   │
│                                                                              │
│ `evaluer_paiement` part dès qu'un paiement est confirmé ; si le courtier est │
│ en panne ou le travailleur arrêté, rien n'est perdu : `balayer_paiements`    │
│ retrouve, toutes les dix minutes, tout paiement candidat sans évaluation.    │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Planifiées par la migration `0002_planifier_taches`, dans le fuseau de
CELERY_TIMEZONE (Africa/Kinshasa). Un module éteint n'enlève pas les lignes de
planification : il fait rendre la main aux tâches, sans une requête.
"""
import logging

from celery import shared_task

from .interrupteur import actif

logger = logging.getLogger(__name__)


@shared_task(soft_time_limit=60, time_limit=90, ignore_result=True)
def evaluer_paiement(payment_id):
    if not actif():
        return None
    from .evaluation import evaluer_paiement as evaluer

    evaluation = evaluer(payment_id)
    return str(evaluation.pk) if evaluation is not None else None


@shared_task(soft_time_limit=240, time_limit=300, ignore_result=True)
def balayer_paiements():
    if not actif():
        return None
    from .evaluation import balayer
    from .evaluation_materiel import balayer as balayer_ventes

    bilan = {**balayer(), **balayer_ventes()}
    if bilan['evalues'] or bilan['echecs'] or bilan['ventes_evaluees'] or bilan['ventes_en_echec']:
        logger.info('Parrainage : %s.', bilan)
    return bilan


@shared_task(soft_time_limit=240, time_limit=300, ignore_result=True)
def clore_les_mois():
    if not actif():
        return None
    from .versements import clore_les_mois_revolus

    return clore_les_mois_revolus()


@shared_task(soft_time_limit=240, time_limit=300, ignore_result=True)
def evenements_du_jour():
    if not actif():
        return None
    from .evenements import essais_qui_expirent

    return essais_qui_expirent()


@shared_task(soft_time_limit=240, time_limit=300, ignore_result=True)
def rapprocher_paiements_materiel():
    """Interroge Moko pour les paiements de matériel en attente ou échoués, à leur
    cadence : la troisième voie, quand ni le rappel ni la sonde n'ont tranché."""
    if not actif():
        return None
    from .paiements_materiel import rapprocher

    bilan = rapprocher()
    if bilan['interroges']:
        logger.info('Parrainage, matériel : %s.', bilan)
    return bilan
