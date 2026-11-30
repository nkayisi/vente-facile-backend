"""
Régler une vente de matériel par Mobile Money, depuis l'espace du réseau.

┌──────────────────────────────────────────────────────────────────────────────┐
│ TROIS VOIES DE CONFIRMATION, ET AUCUNE NE CROIT UN CORPS SUR PAROLE.         │
│                                                                              │
│ Le rappel de Moko, la sonde de l'écran (toutes les 12 s) et le rapprochement │
│ périodique finissent tous par `appliquer`, après avoir REDEMANDÉ l'état à    │
│ Moko : le jeton du rappel voyage en paramètre d'adresse (journaux d'accès),  │
│ un corps forgé ne doit pas pouvoir confirmer une vente.                      │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ L'ARGENT ENCAISSÉ PRIME. Un paiement confirmé n'est jamais défait ; une vente
déjà réglée (ou annulée) qui reçoit un SECOND paiement devient une `Anomaly` à
rembourser, jamais un refus.

⚠ AUCUN APPEL RÉSEAU SOUS UN VERROU. L'initiation écrit la tentative et rend la
main AVANT d'appeler Moko ; une réponse indéterminée (coupure, délai) laisse la
tentative EN ATTENTE, que le rapprochement tranchera.

⚠ AUCUNE FILE REDIS PARTAGÉE avec les abonnements : leur sondeur supprime toute
référence qu'il ne connaît pas. Le rapprochement du module lit la BASE.

⚠ VERROUS : la vente PUIS la tentative, toujours dans cet ordre.
"""
from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from decimal import Decimal

from celery.exceptions import SoftTimeLimitExceeded
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.core.bulk import bulk_update_rows
from apps.subscriptions.moko_client import (
    MokoConfigurationError,
    adresse_de_rappel,
    corps_en_erreur,
    extract_payment_status_v2,
    extract_transaction_id_v2,
    filtre_de_cadence,
    get_payment_status_v2,
    initiate_payment_v2,
    is_payment_failed_v2,
    is_payment_successful_v2,
    normaliser_numero,
)

from . import ventes_materiel
from .evaluation_materiel import anomalie, comptes_du_vendeur
from .evenements import signaler
from .journal import Acte, Role, consigner
from .models import OPERATEURS_MOBILE_MONEY, Anomaly, EquipmentPayment, EquipmentSale, PartnerEvent
from .refus import Refus

logger = logging.getLogger(__name__)

PREFIXE = 'vf_mat_'
CHEMIN_RAPPEL = '/api/v1/partners/moko/rappel/'
OPERATEURS = OPERATEURS_MOBILE_MONEY
#: La sonde de l'écran : courte, une vue HTTP n'attend pas 60 s (gunicorn).
DELAI_SONDE = 8
#: Au-delà, une tentative sans réponse passe ÉCHOUÉE : sinon elle bloquerait sa
#: vente pour toujours (une seule tentative en attente par vente). Le
#: rapprochement la revisite ensuite à la cadence des échecs, et la répare si
#: Moko finit par dire qu'elle est encaissée.
SANS_REPONSE = timedelta(minutes=30)
LOT = 200
TOLERANCE = Decimal('0.01')

#: (statut, âge maximal) → intervalle minimal entre deux interrogations de Moko :
#: la cadence des abonnements, qui espace sans jamais abandonner.
CADENCE = {
    EquipmentPayment.Status.PENDING: (
        (timedelta(days=1), timedelta(0)),
        (timedelta(days=7), timedelta(hours=1)),
        (None, timedelta(days=1)),
    ),
    EquipmentPayment.Status.FAILED: (
        (timedelta(days=1), timedelta(hours=1)),
        (timedelta(days=7), timedelta(days=1)),
        (None, timedelta(days=7)),
    ),
}


def peut_regler(vente: EquipmentSale, *, partenaire=None, agent=None) -> bool:
    """Le vendeur, ou le partenaire de l'agent qui a vendu."""
    return ventes_materiel.du_reseau_du_vendeur(vente, partenaire=partenaire, agent=agent)


def _montant_pour_moko(paiement: EquipmentPayment) -> str:
    return format(paiement.amount.quantize(Decimal('0.01')), 'f')


@transaction.atomic
def _preparer(vente, *, operateur, numero, par, role, partenaire, agent) -> EquipmentPayment:
    vente = ventes_materiel.verrouiller(vente)
    if not peut_regler(vente, partenaire=partenaire, agent=agent):
        raise Refus("Cette vente n'est pas l'une des vôtres.", 'vente_etrangere', statut=404)
    if vente.status == EquipmentSale.Status.CONFIRMED:
        raise Refus('Cette vente est déjà réglée.', 'vente_deja_reglee')
    if vente.status == EquipmentSale.Status.CANCELLED:
        raise Refus('Cette vente est annulée.', 'vente_annulee')
    if EquipmentPayment.objects.filter(sale=vente, status=EquipmentPayment.Status.PENDING).exists():
        raise Refus(
            'Un paiement est déjà en cours pour cette vente : confirmez-le sur le téléphone, ou attendez sa réponse.',
            'paiement_en_cours',
        )
    try:
        with transaction.atomic():
            paiement = EquipmentPayment.objects.create(
                sale=vente, reference=f'{PREFIXE}{uuid.uuid4().hex[:20]}', amount=vente.total,
                currency=vente.currency, operator=operateur, customer_number=numero,
                initiated_by=par, initiated_by_role=role,
            )
    except IntegrityError:
        raise Refus('Un paiement est déjà en cours pour cette vente.', 'paiement_en_cours') from None
    consigner(
        acteur=par, role=role, action=Acte.PAIEMENT_MATERIEL, cible_type='equipment_sale', cible=vente,
        apres={'reference': paiement.reference, 'amount': str(paiement.amount), 'currency': paiement.currency,
               'operator': operateur},
    )
    return paiement


def initier(vente, *, operateur, numero, par, role, partenaire=None, agent=None) -> tuple[EquipmentPayment, str]:
    """Demande à Moko de prélever le total de la vente ; rend ``(tentative, message)``.

    Le prélèvement se confirme sur le téléphone du payeur : la vente n'est
    RÉGLÉE qu'à la confirmation, par l'une des trois voies.
    """
    if role not in (Role.PARTENAIRE, Role.AGENT):
        raise Refus('Seul le vendeur ou son partenaire règle une vente.', 'role_invalide', statut=403)
    operateur = (operateur or '').strip().lower()
    if operateur not in OPERATEURS:
        raise Refus("Choisissez l'opérateur Mobile Money.", 'operateur_invalide')
    numero = normaliser_numero(numero)
    if len(numero) < 9:
        raise Refus('Numéro de téléphone invalide.', 'numero_invalide')

    paiement = _preparer(
        vente, operateur=operateur, numero=numero, par=par, role=role, partenaire=partenaire, agent=agent,
    )
    try:
        code, donnees = initiate_payment_v2(
            amount=_montant_pour_moko(paiement), currency=paiement.currency, phone=numero, method=operateur,
            reference=paiement.reference, callback_url=adresse_de_rappel(CHEMIN_RAPPEL),
        )
    except MokoConfigurationError:
        _echouer(paiement.pk, 'Service de paiement non configuré.', prevenir=False)
        raise Refus(
            'Le paiement Mobile Money est indisponible pour le moment.', 'paiement_indisponible', statut=503,
        ) from None
    except Exception:  # noqa: BLE001 - réponse indéterminée : Moko a peut-être reçu la demande
        logger.exception('Matériel : réponse indéterminée à l\'initiation %s.', paiement.reference)
        return paiement, (
            "Le service de paiement n'a pas répondu. Si la demande arrive sur le téléphone, confirmez-la : "
            'la vente sera réglée dès que Moko le confirme.'
        )

    if code >= 400 or corps_en_erreur(donnees):
        message = None
        if isinstance(donnees, dict):
            message = donnees.get('Comment') or donnees.get('detail') or donnees.get('message')
        _echouer(paiement.pk, str(message or donnees)[:500], prevenir=False)
        raise Refus(message or 'Le paiement a été refusé.', 'paiement_refuse')

    transaction_id = (extract_transaction_id_v2(donnees) or '')[:255]
    if transaction_id:
        bulk_update_rows(
            EquipmentPayment.objects.filter(pk=paiement.pk),
            external_id=transaction_id, external_transaction_id=transaction_id,
        )
        paiement.refresh_from_db()
    return paiement, 'Demande de paiement envoyée. Confirmez sur le téléphone.'


def _echouer(paiement_id, raison, *, prevenir=True) -> None:
    paiement = EquipmentPayment.objects.select_related('sale').get(pk=paiement_id)
    appliquer(paiement, 'Failed', raison=raison, prevenir=prevenir)


def appliquer(paiement: EquipmentPayment, statut_moko: str, *, raison='', prevenir=True) -> EquipmentPayment:
    """Le statut que Moko rapporte, appliqué sous les verrous de la vente puis
    de la tentative. Idempotent ; ne défait JAMAIS un paiement encaissé.

    ``prevenir=False`` : l'échec est déjà dit à l'écran qui vient de lancer le
    paiement (refus immédiat de Moko) ; une notification en plus le répéterait.
    """
    succes = is_payment_successful_v2(statut_moko)
    echec = is_payment_failed_v2(statut_moko)
    if not (succes or echec):
        return paiement
    a_prevenir = None
    with transaction.atomic():
        vente = ventes_materiel.verrouiller(paiement.sale_id)
        paiement = EquipmentPayment.objects.select_for_update().get(pk=paiement.pk)
        if succes and paiement.status != EquipmentPayment.Status.COMPLETED:
            paiement.status = EquipmentPayment.Status.COMPLETED
            paiement.paid_at = timezone.now()
            paiement.failure_reason = ''
            paiement.save(update_fields=['status', 'paid_at', 'failure_reason', 'updated_at'])
            if vente.status == EquipmentSale.Status.AWAITING_PAYMENT:
                ventes_materiel.confirmer(
                    vente, canal=EquipmentSale.Channel.MOBILE_MONEY, par=paiement.initiated_by,
                    reference=paiement.reference,
                )
            else:
                # Réglée en espèces entre-temps, ou annulée : l'argent est là, il
                # se rembourse. Un humain doit regarder.
                anomalie(
                    Anomaly.Kind.EQUIPMENT_DOUBLE_PAYMENT, vente.pk, payment=paiement.reference,
                    amount=str(paiement.amount), currency=paiement.currency, sale_status=vente.status,
                )
        elif echec and paiement.status == EquipmentPayment.Status.PENDING:
            paiement.status = EquipmentPayment.Status.FAILED
            paiement.failure_reason = (raison or 'Paiement refusé ou abandonné.')[:500]
            paiement.save(update_fields=['status', 'failure_reason', 'updated_at'])
            a_prevenir = vente if prevenir else None
    if a_prevenir is not None:
        for compte in comptes_du_vendeur(a_prevenir):
            signaler(
                compte, PartnerEvent.Kind.EQUIPMENT_PAYMENT_FAILED, paiement.pk,
                sale_id=str(a_prevenir.pk), number=a_prevenir.number,
            )
    return paiement


def interroger(paiement: EquipmentPayment, *, delai=60) -> EquipmentPayment:
    """Redemande l'état à Moko et l'applique ; une panne de Moko ne change rien."""
    try:
        code, donnees = get_payment_status_v2(paiement.reference, timeout=delai)
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - Moko injoignable : on réessaiera
        logger.warning('Matériel : état de %s indisponible.', paiement.reference)
        return paiement
    if code >= 400:
        return paiement
    statut = extract_payment_status_v2(donnees)
    return appliquer(paiement, statut, raison=f'Moko : {statut}' if statut else '')


def sonder(paiement: EquipmentPayment) -> EquipmentPayment:
    """La sonde de l'écran : courte, et seulement tant que la tentative attend."""
    if paiement.status == EquipmentPayment.Status.PENDING:
        return interroger(paiement, delai=DELAI_SONDE)
    return paiement


def _dus(maintenant):
    """La cadence, en SQL (AVANT le plafond de lot : sinon de vieux échecs hors
    cadence occuperaient le lot et évinceraient une tentative fraîche)."""
    return Q(last_reconciled_at__isnull=True, status__in=list(CADENCE)) | filtre_de_cadence(CADENCE, maintenant)


def rapprocher(*, limite=LOT, maintenant=None) -> dict:
    """Interroge Moko pour les tentatives en attente ET échouées, à leur cadence.

    ⚠ Le passage est enregistré AVANT l'appel réseau : un Moko en panne ne fait
    pas relancer les mêmes tentatives en boucle serrée.
    """
    maintenant = maintenant or timezone.now()
    # ⚠ NULLS FIRST, explicitement : PostgreSQL range les NULL EN DERNIER dans un
    # tri croissant, si bien qu'une tentative jamais interrogée passerait après
    # deux cents anciennes et attendrait des heures. C'est l'ordre du
    # rapprochement des abonnements (`reconcile_moko_payments`).
    lot = list(
        EquipmentPayment.objects.filter(_dus(maintenant)).select_related('sale')
        .order_by(F('last_reconciled_at').asc(nulls_first=True), 'created_at')[:limite]
    )
    bilan = {'interroges': 0, 'encaisses': 0, 'sans_reponse': 0}
    for paiement in lot:
        bulk_update_rows(
            EquipmentPayment.objects.filter(pk=paiement.pk),
            last_reconciled_at=maintenant, reconcile_attempts=paiement.reconcile_attempts + 1,
        )
        avant = paiement.status
        paiement = interroger(paiement)
        bilan['interroges'] += 1
        if paiement.status == EquipmentPayment.Status.COMPLETED and avant != paiement.status:
            bilan['encaisses'] += 1
        if paiement.status == EquipmentPayment.Status.PENDING and paiement.created_at < maintenant - SANS_REPONSE:
            appliquer(paiement, 'Failed', raison='Sans réponse de Moko : le paiement n\'a pas été confirmé.')
            bilan['sans_reponse'] += 1
    return bilan
