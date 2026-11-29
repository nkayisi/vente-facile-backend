"""
L'estimation des gains À VENIR : ce que rapporteraient les renouvellements des
30 prochains jours, si les boutiques renouvellent.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE ESTIMATION, JAMAIS UN DÛ.                                                │
│                                                                              │
│ Rien n'est écrit : on rejoue les règles du module (`regles.evaluer`) sur un  │
│ paiement HYPOTHÉTIQUE, à la date de fin de la période en cours, au prix      │
│ actuel du cycle. La règle est donc la vraie : un contrat qui finit avant le  │
│ renouvellement ne rapporte rien, un partenaire fermé non plus, un agent      │
│ désactivé laisse sa part au partenaire.                                      │
│                                                                              │
│ Ce qui n'est retenu : l'abonnement doit être ACTIF, ne pas être programmé    │
│ pour s'arrêter (`cancel_at_period_end`), et finir sa période dans les        │
│ 30 jours. Les essais ne sont pas estimés : on ne sait pas s'ils paieront.    │
│                                                                              │
│ Chaque devise a sa ligne, jamais sommée.                                     │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import OuterRef, Subquery
from django.utils import timezone

from apps.core.exports import currency_decimals
from apps.subscriptions.services import montant_du_cycle

from . import regles
from .evaluation import periode_de

HORIZON_JOURS = 30


def _rangees(par_devise: dict) -> list[dict]:
    return [{'currency': d, 'amount': str(m)} for d, m in sorted(par_devise.items()) if m]


def estimer(rattachements, *, maintenant: datetime | None = None, horizon: int = HORIZON_JOURS):
    """Les renouvellements à venir et leurs lignes de commission hypothétiques.

    Rend ``(renouvellements, encaisse, lignes)`` : le nombre de boutiques qui
    renouvellent dans l'horizon, ce que Vente Facile encaisserait par devise,
    et les lignes (``regles.Ligne`` plus la devise). Requêtes en nombre CONSTANT.
    """
    from apps.subscriptions.models import Subscription

    maintenant = maintenant or timezone.now()
    limite = maintenant + timedelta(days=horizon)
    dernier = Subscription.objects.filter(organization_id=OuterRef('organization_id')).order_by('-created_at')
    ouverts = list(
        rattachements.filter(valid_to__isnull=True)
        .annotate(dernier_abonnement=Subquery(dernier.values('pk')[:1]))
        .select_related('partner', 'agent')
        .prefetch_related('partner__terms', 'partner__closures', 'agent__terms')
    )
    abonnements = {
        a.pk: a
        for a in Subscription.objects.filter(
            pk__in=[r.dernier_abonnement for r in ouverts if r.dernier_abonnement],
            status=Subscription.Status.ACTIVE,
            cancel_at_period_end=False,
            current_period_end__gte=maintenant,
            current_period_end__lt=limite,
        ).select_related('plan__currency')
    }
    fuseau = timezone.get_default_timezone()
    # Une lecture par DEVISE, pas par boutique : le coût ne suit pas le nombre de renouvellements.
    decimales: dict[str, int] = {}
    renouvellements = 0
    encaisse: dict[str, Decimal] = defaultdict(Decimal)
    lignes: list[tuple[regles.Ligne, str]] = []
    for rattachement in ouverts:
        abonnement = abonnements.get(rattachement.dernier_abonnement)
        if abonnement is None:
            continue
        # La devise du PLAN, comme le paiement Mobile Money (`moko_initiate`) : celle
        # de l'abonnement peut être celle de la boutique, où le prix n'est pas libellé.
        devise = abonnement.plan.currency.code if abonnement.plan.currency_id else abonnement.currency
        montant = montant_du_cycle(abonnement.plan, abonnement.billing_cycle)
        if not devise or not montant:
            continue
        renouvellements += 1
        encaisse[devise] += montant
        if devise not in decimales:
            decimales[devise] = currency_decimals(devise)
        paiement = regles.Paiement(
            montant=montant, devise=devise, paye_le=abonnement.current_period_end,
            decimales=decimales[devise],
        )
        verdict = regles.evaluer(paiement, periode_de(rattachement), fuseau=fuseau)
        lignes.extend((ligne, devise) for ligne in verdict.lignes)
    return renouvellements, dict(encaisse), lignes


def _somme(lignes, garder) -> list[dict]:
    par_devise: dict[str, Decimal] = defaultdict(Decimal)
    for ligne, devise in lignes:
        if garder(ligne):
            par_devise[devise] += ligne.montant
    return _rangees(par_devise)


def pour_l_admin(rattachements, **kw) -> dict:
    renouvellements, encaisse, lignes = estimer(rattachements, **kw)
    return {
        'is_estimate': True,
        'horizon_days': kw.get('horizon', HORIZON_JOURS),
        'renewals': renouvellements,
        'collected': _rangees(encaisse),
        'commissions': _somme(lignes, lambda _l: True),
    }


def pour_le_partenaire(partenaire, rattachements, **kw) -> dict:
    renouvellements, _encaisse, lignes = estimer(rattachements, **kw)
    ident = str(partenaire.pk)
    return {
        'is_estimate': True,
        'horizon_days': kw.get('horizon', HORIZON_JOURS),
        'renewals': renouvellements,
        'earned': _somme(lignes, lambda l: l.creancier == ('partner', ident)),
        'owed_to_agents': _somme(lignes, lambda l: l.debiteur == ident),
    }


def pour_l_agent(agent, rattachements, **kw) -> dict:
    """⚠ Ce que l'agent gagnerait, et rien d'autre : ni encaissé, ni part du partenaire."""
    renouvellements, _encaisse, lignes = estimer(rattachements, **kw)
    ident = str(agent.pk)
    return {
        'is_estimate': True,
        'horizon_days': kw.get('horizon', HORIZON_JOURS),
        'renewals': renouvellements,
        'earned': _somme(lignes, lambda l: l.creancier == ('agent', ident)),
    }
