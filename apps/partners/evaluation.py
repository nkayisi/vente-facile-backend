"""
De la base au moteur de règles, et du verdict aux lignes de commission.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN PAIEMENT S'ÉVALUE UNE FOIS PAR RATTACHEMENT, ET LE BALAYAGE EST LA SOURCE │
│ DE VÉRITÉ.                                                                   │
│                                                                              │
│ L'annonce d'un paiement confirmé (`paiement_abonnement_confirme`) ne fait    │
│ qu'accélérer : elle peut se perdre (courtier en panne, travailleur arrêté)   │
│ sans rien coûter, parce que le balayage périodique retrouve tout paiement    │
│ candidat sans évaluation. L'unicité (paiement, rattachement) en base rend    │
│ deux évaluations concurrentes inoffensives : la seconde se tait.             │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ CE QUI EST UN PAIEMENT « CONFIRMÉ PAR L'OPÉRATEUR » (décision : Mobile Money
seulement). `payment_method` seul ne suffit pas : l'administration peut saisir
un paiement manuel marqué « mobile money » avec une référence libre, et l'action
« marquer payé » de l'admin Django ne crée pas de facture. Le seul chemin de
l'opérateur, `complete_pending_moko_payment`, laisse TOUJOURS : la référence
`vf_sub_` que seul `moko_initiate` fabrique, les métadonnées du paiement
(`plan_id`), une facture et une date d'encaissement.
"""
from __future__ import annotations

import logging
from datetime import date, datetime

from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from apps.core.exports import currency_decimals
from apps.subscriptions.models import SubscriptionPayment

from . import regles
from .evenements import destinataires, signaler
from .models import (
    Anomaly,
    Attribution,
    CommissionLine,
    FieldAgent,
    Partner,
    PartnerEvent,
    PaymentEvaluation,
)

logger = logging.getLogger(__name__)

LOT = 200


def paiements_operateur():
    """Les paiements d'abonnement confirmés par l'opérateur Mobile Money."""
    return SubscriptionPayment.objects.filter(
        status=SubscriptionPayment.Status.COMPLETED,
        payment_method=SubscriptionPayment.PaymentMethod.MOBILE_MONEY,
        reference__startswith='vf_sub_',
        metadata__has_key='plan_id',
        invoice__isnull=False,
        paid_at__isnull=False,
    )


def _couvrant(organization_ref, instant_ref):
    """Le rattachement qui couvre un établissement à un instant (sous-requête)."""
    return (
        Attribution.objects.filter(organization_id=organization_ref, valid_from__lte=instant_ref)
        .filter(Q(valid_to__isnull=True) | Q(valid_to__gt=instant_ref))
        .order_by('-valid_from')
        .values('id')[:1]
    )


def candidats(limite=LOT, organization_id=None):
    """Les paiements couverts par un rattachement et pas encore évalués pour lui."""
    qs = paiements_operateur().annotate(
        attr_id=Subquery(_couvrant(OuterRef('organization_id'), OuterRef('paid_at'))),
    ).filter(attr_id__isnull=False)
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)
    deja = PaymentEvaluation.objects.filter(payment_id=OuterRef('pk'), attribution_id=OuterRef('attr_id'))
    return qs.exclude(Exists(deja)).order_by('paid_at')[:limite]


def mois_de(instant: datetime) -> date:
    """Le premier jour du mois, à Kinshasa."""
    jour = timezone.localtime(instant).date()
    return jour.replace(day=1)


def _partie_partenaire(partenaire: Partner) -> regles.Partenaire:
    return regles.Partenaire(
        id=str(partenaire.pk),
        conditions=tuple(
            regles.Conditions(t.valid_from, t.rate, t.contract_start, t.contract_end, t.equipment_rate)
            for t in partenaire.terms.all()
        ),
        fermetures=tuple(
            regles.Fermeture(f.closed_at, f.reopened_at) for f in partenaire.closures.all()
        ),
    )


def _partie_agent(agent: FieldAgent) -> regles.Agent:
    return regles.Agent(
        id=str(agent.pk),
        cree_le=agent.created_at,
        conditions=tuple(
            regles.Conditions(t.valid_from, t.rate, t.contract_start, t.contract_end, t.equipment_rate)
            for t in agent.terms.all()
        ),
        desactive_le=agent.deactivated_at,
    )


def periode_de(attribution: Attribution) -> regles.Periode:
    return regles.Periode(
        depuis=attribution.valid_from,
        jusqu_a=attribution.valid_to,
        partenaire=_partie_partenaire(attribution.partner) if attribution.partner_id else None,
        agent=_partie_agent(attribution.agent) if attribution.agent_id else None,
    )


def paiement_de(paiement: SubscriptionPayment) -> regles.Paiement:
    return regles.Paiement(
        montant=paiement.amount,
        devise=paiement.currency,
        decimales=currency_decimals(paiement.currency),
        paye_le=paiement.paid_at,
    )


def juger(paiement: SubscriptionPayment, attribution: Attribution) -> regles.Verdict:
    return regles.evaluer(
        paiement_de(paiement), periode_de(attribution), fuseau=timezone.get_default_timezone(),
    )


def _rattachement_couvrant(paiement: SubscriptionPayment):
    pk = _couvrant(paiement.organization_id, paiement.paid_at).first()
    if pk is None:
        return None
    return Attribution.objects.select_related('partner__user', 'agent__user', 'agent__partner').get(pk=pk['id'])


@transaction.atomic
def evaluer_paiement(payment_id, *, maintenant=None):
    """Évalue un paiement pour le rattachement qui le couvre ; rend l'évaluation.

    `None` quand le paiement n'est pas candidat (pas confirmé par l'opérateur,
    ou établissement non rattaché à cet instant). Idempotent.
    """
    paiement = paiements_operateur().filter(pk=payment_id).select_related('organization').first()
    if paiement is None:
        return None
    attribution = _rattachement_couvrant(paiement)
    if attribution is None:
        return None
    existante = PaymentEvaluation.objects.filter(payment=paiement, attribution=attribution).first()
    if existante is not None:
        return existante

    verdict = juger(paiement, attribution)
    if verdict.issue == regles.Issue.HORS_PERIODE:
        return None

    maintenant = maintenant or timezone.now()
    mois = mois_de(maintenant)
    genre = CommissionLine.Kind.CATCH_UP if mois_de(paiement.paid_at) < mois else CommissionLine.Kind.NORMAL
    decimales = currency_decimals(paiement.currency)
    try:
        with transaction.atomic():
            evaluation = PaymentEvaluation.objects.create(
                payment=paiement, attribution=attribution, outcome=verdict.issue,
                rules_version=verdict.regles_version, amount=paiement.amount,
                currency=paiement.currency, decimals=decimales, paid_at=paiement.paid_at,
                reference=paiement.reference,
            )
            for ligne in verdict.lignes:
                genre_creancier, id_creancier = ligne.creancier
                CommissionLine.objects.create(
                    evaluation=evaluation,
                    debtor_partner_id=ligne.debiteur,
                    creditor_partner_id=id_creancier if genre_creancier == 'partner' else None,
                    creditor_agent_id=id_creancier if genre_creancier == 'agent' else None,
                    payment_amount=paiement.amount, basis=ligne.assiette, rate=ligne.taux,
                    amount=ligne.montant, currency=paiement.currency, decimals=decimales,
                    month=mois, kind=genre,
                )
    except IntegrityError:
        # Un autre travailleur vient de l'évaluer : la sienne fait foi.
        return PaymentEvaluation.objects.filter(payment=paiement, attribution=attribution).first()

    for compte in destinataires(partenaire=attribution.partner, agent=attribution.agent):
        charge = {'organization_id': str(paiement.organization_id), 'organization': paiement.organization.name}
        # ⚠ LE MONTANT DU PAIEMENT EST L'ASSIETTE de la commission : un agent qui
        # le lirait à côté de sa commission en déduirait son taux, qu'il ne voit
        # jamais. Il ne va qu'au partenaire.
        if attribution.agent is None or compte.pk != attribution.agent.user_id:
            charge.update(amount=str(paiement.amount), currency=paiement.currency)
        signaler(compte, PartnerEvent.Kind.FIRST_PAYMENT, paiement.organization_id, **charge)
    return evaluation


def balayer(*, limite=LOT, maintenant=None) -> dict:
    """Évalue les paiements candidats ; une erreur n'arrête pas le lot."""
    evalues = echecs = 0
    for paiement in list(candidats(limite)):
        try:
            if evaluer_paiement(paiement.pk, maintenant=maintenant) is not None:
                evalues += 1
        except Exception as exc:  # noqa: BLE001 - une ligne fautive ne condamne pas les autres
            echecs += 1
            logger.exception('Évaluation impossible du paiement %s.', paiement.pk)
            _anomalie(Anomaly.Kind.EVALUATION_FAILED, paiement.pk, erreur=repr(exc)[:500])
    signales = _signaler_les_paiements_defaits()
    return {'evalues': evalues, 'echecs': echecs, 'paiements_defaits': signales}


def _anomalie(genre, payment_id, **charge):
    deja = Anomaly.objects.filter(
        kind=genre, resolved_at__isnull=True, payload__payment_id=str(payment_id),
    ).exists()
    if not deja:
        Anomaly.objects.create(kind=genre, payload={'payment_id': str(payment_id), **charge})


def _signaler_les_paiements_defaits() -> int:
    """Un paiement évalué qui ne serait plus encaissé : signalé, jamais contrepassé
    d'office. Aucun code de la plateforme ne défait un paiement aujourd'hui ; si
    cela arrive, un humain doit regarder."""
    defaits = (
        PaymentEvaluation.objects.filter(reversed_at__isnull=True)
        .exclude(payment__status=SubscriptionPayment.Status.COMPLETED)
        .values_list('payment_id', flat=True)
        .distinct()
    )
    compte = 0
    for payment_id in defaits:
        _anomalie(Anomaly.Kind.PAYMENT_NO_LONGER_COMPLETED, payment_id)
        compte += 1
    return compte
