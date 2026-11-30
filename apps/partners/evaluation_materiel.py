"""
Les commissions d'une vente de matériel RÉGLÉE.

┌──────────────────────────────────────────────────────────────────────────────┐
│ JUGÉE AU JOUR DE LA VENTE, DUE À L'ARRIVÉE DE L'ARGENT.                      │
│                                                                              │
│ Le contrat, la fermeture et le taux se lisent au jour où la vente a été      │
│ faite (``sold_at``) : c'est le travail du vendeur qui compte (décision du    │
│ 2026-11-29). Mais aucune commission n'existe tant que l'argent n'est pas     │
│ arrivé chez Vente Facile : on n'évalue qu'une vente CONFIRMÉE.               │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ L'ARGENT ENCAISSÉ PRIME. Une évaluation qui échoue ne défait jamais la
confirmation : elle vit dans un point de sauvegarde, l'échec devient une
`Anomaly`, et le balayage périodique (`balayer`) la reprend.

⚠ `PaymentEvaluation` reste RÉSERVÉ aux abonnements : le verdict d'une vente
vit sur la vente. C'est ce qui laisse intactes les mesures qui comptent des
évaluations (boutiques qui ont payé, entonnoir, objectifs) : une boutique qui
achète une imprimante ne devient pas « une boutique qui a payé ».

⚠ LE MOIS D'UNE LIGNE est celui où elle est ÉCRITE. Elle n'est un
« rattrapage » que si elle tombe un mois APRÈS la CONFIRMATION, jamais après la
vente : une vente du 30 réglée le 2 n'a rien de rattrapé.
"""
from __future__ import annotations

import logging

from celery.exceptions import SoftTimeLimitExceeded
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import regles
from .evaluation import _partie_agent, _partie_partenaire, mois_de
from .evenements import signaler
from .models import Anomaly, CommissionLine, EquipmentSale, PartnerEvent

logger = logging.getLogger(__name__)

LOT = 200


def _avec_le_vendeur(qs):
    return qs.select_related(
        'seller_partner__user', 'seller_agent__user', 'seller_agent__partner__user',
    ).prefetch_related(
        'seller_partner__terms', 'seller_partner__closures',
        'seller_agent__terms', 'seller_agent__partner__terms', 'seller_agent__partner__closures',
    )


def vendeur_de(vente: EquipmentSale) -> regles.Vendeur:
    if vente.seller_agent_id:
        agent = vente.seller_agent
        if agent.partner_id:
            return regles.Vendeur(partenaire=_partie_partenaire(agent.partner), agent=_partie_agent(agent))
        return regles.Vendeur(agent=_partie_agent(agent))
    return regles.Vendeur(partenaire=_partie_partenaire(vente.seller_partner))


def juger(vente: EquipmentSale) -> regles.Verdict:
    return regles.evaluer_vente(
        regles.Paiement(montant=vente.total, devise=vente.currency, decimales=vente.decimals, paye_le=vente.sold_at),
        vendeur_de(vente), fuseau=timezone.get_default_timezone(),
    )


def comptes_du_vendeur(vente: EquipmentSale):
    """Le vendeur et, pour l'agent d'un partenaire, ce partenaire."""
    if vente.seller_agent_id:
        agent = vente.seller_agent
        return [agent.user] + ([agent.partner.user] if agent.partner_id else [])
    return [vente.seller_partner.user]


def evaluer(vente_id, *, maintenant=None) -> EquipmentSale | None:
    """Écrit les lignes d'une vente confirmée et pas encore évaluée. Idempotent.

    Sous le verrou de la vente : deux évaluations concurrentes (la confirmation
    et le balayage) n'écrivent qu'une fois, et les contraintes uniques de
    `CommissionLine` le garantissent en dernier.
    """
    with transaction.atomic():
        vente = (
            _avec_le_vendeur(EquipmentSale.objects.select_for_update(of=('self',)))
            .filter(pk=vente_id).first()
        )
        if vente is None or vente.status != EquipmentSale.Status.CONFIRMED or vente.evaluated_at is not None:
            return vente
        verdict = juger(vente)
        maintenant = maintenant or timezone.now()
        mois = mois_de(maintenant)
        genre = (
            CommissionLine.Kind.CATCH_UP if mois_de(vente.confirmed_at) < mois else CommissionLine.Kind.NORMAL
        )
        for ligne in verdict.lignes:
            genre_creancier, id_creancier = ligne.creancier
            CommissionLine.objects.create(
                origin=CommissionLine.Origin.EQUIPMENT, equipment_sale=vente,
                debtor_partner_id=ligne.debiteur,
                creditor_partner_id=id_creancier if genre_creancier == 'partner' else None,
                creditor_agent_id=id_creancier if genre_creancier == 'agent' else None,
                payment_amount=vente.total, basis=ligne.assiette, rate=ligne.taux,
                amount=ligne.montant, currency=vente.currency, decimals=vente.decimals,
                month=mois, kind=genre,
            )
        vente.outcome = verdict.issue
        vente.rules_version = verdict.regles_version
        vente.evaluated_at = maintenant
        vente.save(update_fields=['outcome', 'rules_version', 'evaluated_at', 'updated_at'])

    # ⚠ L'issue voyage avec l'événement : une vente réglée hors contrat, ou par
    # un vendeur sans taux matériel, ne rapporte rien, et la notification ne
    # doit pas annoncer une commission qui n'existe pas.
    #
    # ⚠ DANS SON PROPRE POINT DE SAUVEGARDE, et son échec n'en est pas un de
    # l'évaluation : les lignes sont déjà écrites. Hors de lui, une erreur de
    # base ici avorterait la transaction de la CONFIRMATION (celle d'un paiement
    # encaissé), et une autre ferait déclarer « évaluation impossible » une
    # vente bel et bien évaluée.
    try:
        with transaction.atomic():
            for compte in comptes_du_vendeur(vente):
                signaler(
                    compte, PartnerEvent.Kind.EQUIPMENT_SALE_SETTLED, vente.pk,
                    sale_id=str(vente.pk), number=vente.number, total=str(vente.total), currency=vente.currency,
                    outcome=verdict.issue,
                )
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - une notification manquée ne défait rien
        logger.exception('Notification de la vente de matériel %s impossible.', vente.pk)
    return vente


def evaluer_sans_risque(vente_id, *, maintenant=None) -> EquipmentSale | None:
    """`evaluer`, dont un échec ne remonte JAMAIS : la confirmation tient.

    ⚠ Le point de sauvegarde est celui d'`evaluer` ; l'échec devient une
    anomalie, que le balayage reprend.
    """
    try:
        return evaluer(vente_id, maintenant=maintenant)
    except SoftTimeLimitExceeded:
        raise
    except IntegrityError:
        # Un autre travailleur vient de l'évaluer : la sienne fait foi.
        return EquipmentSale.objects.filter(pk=vente_id).first()
    except Exception as exc:  # noqa: BLE001 - l'argent encaissé prime
        logger.exception('Évaluation impossible de la vente de matériel %s.', vente_id)
        anomalie(Anomaly.Kind.EQUIPMENT_EVALUATION_FAILED, vente_id, erreur=repr(exc)[:500])
        return None


def anomalie(genre, vente_id, **charge) -> None:
    """Une anomalie par vente et par genre, tant qu'elle n'est pas résolue."""
    deja = Anomaly.objects.filter(kind=genre, resolved_at__isnull=True, payload__sale_id=str(vente_id)).exists()
    if not deja:
        Anomaly.objects.create(kind=genre, payload={'sale_id': str(vente_id), **charge})


def a_evaluer(limite=LOT):
    return EquipmentSale.objects.filter(
        status=EquipmentSale.Status.CONFIRMED, evaluated_at__isnull=True,
    ).order_by('confirmed_at').values_list('pk', flat=True)[:limite]


def balayer(*, limite=LOT, maintenant=None) -> dict:
    """Évalue les ventes confirmées restées sans évaluation (annonce perdue,
    évaluation qui avait échoué) ; une vente fautive ne condamne pas les autres."""
    evaluees = echecs = 0
    for vente_id in list(a_evaluer(limite)):
        vente = evaluer_sans_risque(vente_id, maintenant=maintenant)
        if vente is not None and vente.evaluated_at is not None:
            evaluees += 1
        else:
            echecs += 1
    return {'ventes_evaluees': evaluees, 'ventes_en_echec': echecs}


def contrepasser(vente: EquipmentSale, *, maintenant=None) -> int:
    """Annule les commissions d'une vente confirmée, dans le mois COURANT.

    ⚠ À appeler sous le verrou de la vente. Les mois clos ne changent jamais :
    la contrepartie tombe ce mois-ci, et la ligne d'origine reste écrite.
    """
    mois = mois_de(maintenant or timezone.now())
    compte = 0
    for ligne in vente.commission_lines.select_for_update().exclude(kind=CommissionLine.Kind.REVERSAL):
        if CommissionLine.objects.filter(reverses=ligne).exists():
            continue
        CommissionLine.objects.create(
            origin=CommissionLine.Origin.EQUIPMENT, equipment_sale=vente,
            debtor_partner=ligne.debtor_partner, creditor_partner=ligne.creditor_partner,
            creditor_agent=ligne.creditor_agent, payment_amount=ligne.payment_amount,
            basis=ligne.basis, rate=ligne.rate, amount=-ligne.amount, currency=ligne.currency,
            decimals=ligne.decimals, month=mois, kind=CommissionLine.Kind.REVERSAL, reverses=ligne,
        )
        compte += 1
    return compte
