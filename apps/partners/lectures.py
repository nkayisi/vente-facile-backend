"""
Les lectures partagées par l'administration et par l'espace du réseau.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUE LE RÉSEAU VOIT D'UNE BOUTIQUE : SA FICHE ET SON NIVEAU D'USAGE.       │
│                                                                              │
│ Jamais un montant de vente, jamais un nombre de ventes, jamais le stock ni   │
│ les clients (décision du 2026-11-26). Le niveau d'usage est « jours actifs   │
│ sur les 30 derniers jours » et « date de la dernière vente » : il dit si la  │
│ boutique travaille, sans révéler son volume d'affaires. Un test fige les clés│
│ rendues, pour qu'aucune ne s'y glisse plus tard.                             │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from .models import CommissionLine, Payout


#: Ce qu'il faut joindre pour lire l'origine d'une ligne sans une requête par ligne.
RELATIONS_ORIGINE = ('evaluation__attribution__organization', 'equipment_sale__buyer_organization')


def origine_de(ligne: CommissionLine) -> dict:
    """D'où vient une ligne de commission : un abonnement ou une vente de matériel.

    ⚠ LE SEUL LECTEUR. Une ligne de matériel n'a ni évaluation ni rattachement :
    `ligne.evaluation.attribution` y lève. Tout écran, document ou export passe
    par ici, et rend ``organization`` à ``None`` pour l'acheteur libre d'une vente.
    """
    if ligne.origin == CommissionLine.Origin.EQUIPMENT:
        vente = ligne.equipment_sale
        organisation = vente.buyer_organization
        return {
            'origin': CommissionLine.Origin.EQUIPMENT,
            'organization': {'id': str(organisation.pk), 'name': organisation.name} if organisation else None,
            'label': organisation.name if organisation else vente.buyer_name,
            'reference': vente.number,
            'paid_at': vente.confirmed_at,
            'sale': {'id': str(vente.pk), 'number': vente.number},
        }
    evaluation = ligne.evaluation
    organisation = evaluation.attribution.organization
    return {
        'origin': CommissionLine.Origin.SUBSCRIPTION,
        'organization': {'id': str(organisation.pk), 'name': organisation.name},
        'label': organisation.name,
        'reference': evaluation.reference,
        'paid_at': evaluation.paid_at,
        'sale': None,
    }


def avec_niveau_d_usage(qs, champ_organisation='organization_id'):
    """Annote ``jours_actifs_30j`` et ``derniere_vente`` : une requête, servie
    par les index (organization, sale_date) des ventes."""
    from apps.sales.models import Sale

    fuseau = timezone.get_default_timezone()
    debut = timezone.make_aware(
        datetime.combine(timezone.localdate() - timedelta(days=29), time.min),
        fuseau,
    )
    ventes = Sale.objects.filter(organization_id=OuterRef(champ_organisation)).exclude(
        status__in=[Sale.Status.DRAFT, Sale.Status.CANCELLED],
    )
    jours = (
        ventes.filter(sale_date__gte=debut)
        .annotate(jour=TruncDate('sale_date', tzinfo=fuseau))
        .values('organization_id')
        .annotate(n=Count('jour', distinct=True))
        .values('n')
    )
    return qs.annotate(
        jours_actifs_30j=Coalesce(Subquery(jours), Value(0)),
        derniere_vente=Subquery(ventes.order_by('-sale_date').values('sale_date')[:1]),
    )


def soldes(*, partenaire=None, agent=None) -> list[dict]:
    """Ce qui est dû à UN créancier, par devise : gagné, versé, reste.

    ⚠ Par devise, jamais sommé : un franc et un dollar ne s'additionnent pas.
    """
    filtre = {'creditor_partner': partenaire} if partenaire is not None else {'creditor_agent': agent}
    return tableau_des_soldes(
        CommissionLine.objects.filter(**filtre), Payout.objects.filter(cancelled_at__isnull=True, **filtre),
    ).get(_cle(partenaire, agent), [])


def _cle(partenaire, agent):
    return ('partner', str(partenaire.pk)) if partenaire is not None else ('agent', str(agent.pk))


def tableau_des_soldes(lignes, versements) -> dict:
    """{(genre, id): [{currency, earned, paid, due}]} pour les lignes et versements donnés."""
    gagne = defaultdict(Decimal)
    verse = defaultdict(Decimal)
    for rangee in lignes.values('creditor_partner_id', 'creditor_agent_id', 'currency').annotate(t=Sum('amount')):
        gagne[(_creancier(rangee), rangee['currency'])] += rangee['t'] or Decimal('0')
    for rangee in versements.values('creditor_partner_id', 'creditor_agent_id', 'currency').annotate(t=Sum('amount')):
        verse[(_creancier(rangee), rangee['currency'])] += rangee['t'] or Decimal('0')
    resultat = defaultdict(list)
    for cle in sorted(set(gagne) | set(verse), key=lambda c: (c[0], c[1])):
        creancier, devise = cle
        resultat[creancier].append({
            'currency': devise,
            'earned': str(gagne[cle]),
            'paid': str(verse[cle]),
            'due': str(gagne[cle] - verse[cle]),
        })
    return dict(resultat)


def _creancier(rangee):
    if rangee['creditor_partner_id']:
        return ('partner', str(rangee['creditor_partner_id']))
    return ('agent', str(rangee['creditor_agent_id']))


def avec_abonnement(qs, champ_organisation='organization_id'):
    """Annote le plan, le statut et les échéances du dernier abonnement de l'établissement."""
    from apps.subscriptions.models import Subscription

    dernier = Subscription.objects.filter(organization_id=OuterRef(champ_organisation)).order_by('-created_at')
    return qs.annotate(
        abonnement_statut=Subquery(dernier.values('status')[:1]),
        abonnement_plan=Subquery(dernier.values('plan__name')[:1]),
        abonnement_fin_essai=Subquery(dernier.values('trial_end')[:1]),
        abonnement_fin_periode=Subquery(dernier.values('current_period_end')[:1]),
    )
