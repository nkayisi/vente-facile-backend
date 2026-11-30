"""
Les tableaux de bord du parrainage : l'administration (globale, ou bornée à un
partenaire ou à un agent), le partenaire, l'agent.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE REQUÊTE PAR MESURE, SUR LES DEUX PÉRIODES À LA FOIS.                     │
│                                                                              │
│ Chaque mesure lit `[début de la précédente, fin]` en une requête, agrégée    │
│ par jour en SQL, puis repliée en Python en « période », « précédente » et     │
│ seaux. Le nombre de requêtes ne dépend donc ni de la période, ni du nombre de │
│ boutiques : `test_budgets` le tient (deux lignes puis douze, même compte).    │
└──────────────────────────────────────────────────────────────────────────────┘

Les définitions, à ne pas changer sans changer l'écran qui les lit :

- **Inscription** : un rattachement CRÉDITÉ (`inscriptions_creditees`) dont le
  début tombe dans la période. Un rattachement par l'administration d'une
  boutique déjà inscrite n'est pas une inscription.
- **Boutique payante** : une boutique dont au moins un paiement confirmé
  (évaluation non contrepassée) tombe dans la période.
- **Premier paiement** : le tout premier paiement confirmé de la boutique.
- **Conversion** : parmi les boutiques inscrites dans la période, la part qui a
  payé au moins une fois depuis (jusqu'à aujourd'hui).
- **Gains** : les lignes de commission ENREGISTRÉES dans la période, toutes
  natures, contrepassations déduites : c'est ce qui fait bouger un solde.
- **Versements** : les versements non annulés, à leur date de paiement.
- **Encaissé** (administration seule) : le montant des paiements confirmés.
- **Boutique active** : au moins un jour de vente sur les 30 derniers jours,
  quelle que soit la période choisie (c'est un état, pas un flux).

⚠ CHAQUE DEVISE A SA LIGNE, partout : un franc et un dollar ne s'additionnent
pas, ni dans un total, ni dans un seau de graphique.
⚠ L'AGENT ne reçoit ni taux, ni assiette, ni part, ni encaissé : un test balaie
récursivement les clés de sa réponse.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, F, Min, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from . import estimations, objectifs, periodes, prospects, relances, services
from .lectures import avec_abonnement, avec_niveau_d_usage, tableau_des_soldes
from .models import (
    AgentTerms,
    Anomaly,
    Attribution,
    CommissionLine,
    EquipmentHolding,
    EquipmentPrice,
    EquipmentSale,
    FieldAgent,
    Partner,
    PartnersSettings,
    PartnerTerms,
    PaymentEvaluation,
    Payout,
)

SOURCES_INSCRIPTION = (
    Attribution.Source.REGISTRATION,
    Attribution.Source.AGENT_REGISTRATION,
    Attribution.Source.PARTNER_REGISTRATION,
)

STATUTS_PERDUS = ('expired', 'cancelled', 'suspended')
TAILLE_CLASSEMENT = 5


def _fuseau():
    return timezone.get_default_timezone()


def _instant(jour: date) -> datetime:
    return timezone.make_aware(datetime.combine(jour, time.min), _fuseau())


def inscriptions_creditees(rattachements):
    """Les rattachements qui comptent comme une INSCRIPTION, et pour qui.

    - une inscription avec un code, par un agent ou par un partenaire compte
      pour son titulaire ;
    - sauf si elle a été annulée DÈS LE PREMIER JOUR (période de longueur
      nulle) : c'est alors la correction qui la remplace qui reprend le crédit ;
    - un rattachement par l'administration d'une boutique déjà inscrite n'est
      jamais une inscription.
    """
    nulle = Q(valid_to=F('valid_from'))
    return rattachements.filter(
        (Q(source__in=SOURCES_INSCRIPTION) & (Q(valid_to__isnull=True) | ~nulle))
        | Q(
            source=Attribution.Source.ADMIN_CORRECTION,
            replaces__source__in=SOURCES_INSCRIPTION,
            replaces__valid_to=F('replaces__valid_from'),
        )
    )


@dataclass(frozen=True)
class Portee:
    """Sur quoi porte un tableau de bord : tout, un partenaire, ou un agent."""

    partenaire: Partner | None = None
    agent: FieldAgent | None = None

    @property
    def genre(self) -> str:
        if self.partenaire is not None:
            return 'partner'
        if self.agent is not None:
            return 'agent'
        return 'global'

    def rattachements(self):
        qs = Attribution.objects.all()
        if self.partenaire is not None:
            return qs.filter(partner=self.partenaire)
        if self.agent is not None:
            return qs.filter(agent=self.agent)
        return qs

    def evaluations(self):
        qs = PaymentEvaluation.objects.filter(reversed_at__isnull=True)
        if self.partenaire is not None:
            return qs.filter(attribution__partner=self.partenaire)
        if self.agent is not None:
            return qs.filter(attribution__agent=self.agent)
        return qs

    def gains(self):
        """Les lignes que le titulaire GAGNE (toutes, pour la vue globale)."""
        qs = CommissionLine.objects.all()
        if self.partenaire is not None:
            return qs.filter(creditor_partner=self.partenaire)
        if self.agent is not None:
            return qs.filter(creditor_agent=self.agent)
        return qs

    def ventes(self):
        """Les ventes de matériel du titulaire (celles de ses agents, pour un partenaire)."""
        qs = EquipmentSale.objects.all()
        if self.partenaire is not None:
            return qs.filter(Q(seller_partner=self.partenaire) | Q(seller_agent__partner=self.partenaire))
        if self.agent is not None:
            return qs.filter(seller_agent=self.agent)
        return qs

    def stock_confie(self):
        qs = EquipmentHolding.objects.filter(units__gt=0)
        if self.partenaire is not None:
            return qs.filter(Q(holder_partner=self.partenaire) | Q(holder_agent__partner=self.partenaire))
        if self.agent is not None:
            return qs.filter(holder_agent=self.agent)
        return qs

    def versements_recus(self):
        qs = Payout.objects.filter(cancelled_at__isnull=True)
        if self.partenaire is not None:
            return qs.filter(creditor_partner=self.partenaire)
        if self.agent is not None:
            return qs.filter(creditor_agent=self.agent)
        return qs


# ── Repli d'une série datée en « période », « précédente » et seaux ─────────────


def _replier_comptes(jours_et_nombres, periode: periodes.Periode):
    """[(jour, n)] → (total, total précédent, [n par seau])."""
    serie = [0] * len(periode.seaux)
    total = precedent = 0
    for jour, n in jours_et_nombres:
        rang = periode.seau_de(jour)
        if rang is not None:
            serie[rang] += n
            total += n
        elif periode.dans_la_precedente(jour):
            precedent += n
    return total, precedent, serie


def _replier_montants(rangees, periode: periodes.Periode):
    """[(jour, devise, montant)] → {devise: {value, previous, series}}."""
    actuel = defaultdict(Decimal)
    avant = defaultdict(Decimal)
    series: dict[str, list[Decimal]] = {}
    for jour, devise, montant in rangees:
        montant = montant or Decimal('0')
        rang = periode.seau_de(jour)
        if rang is not None:
            series.setdefault(devise, [Decimal('0')] * len(periode.seaux))[rang] += montant
            actuel[devise] += montant
        elif periode.dans_la_precedente(jour):
            avant[devise] += montant
    devises = sorted(set(actuel) | set(avant))
    return {
        d: {
            'value': actuel[d],
            'previous': avant[d],
            'series': series.get(d, [Decimal('0')] * len(periode.seaux)),
        }
        for d in devises
    }


def _montants_lisibles(replie: dict) -> list[dict]:
    return [
        {
            'currency': d,
            'value': str(v['value']),
            'previous': str(v['previous']),
            'variation': periodes.variation(v['value'], v['previous']),
        }
        for d, v in replie.items()
    ]


def _series_lisibles(replie: dict) -> dict:
    return {d: [str(x) for x in v['series']] for d, v in replie.items()}


def _compte_lisible(total, precedent) -> dict:
    return {'value': total, 'previous': precedent, 'variation': periodes.variation(total, precedent)}


# ── Les mesures ─────────────────────────────────────────────────────────────────


def _bornes_sql(periode):
    return _instant(periode.debut_precedent), _instant(periode.fin + timedelta(days=1))


def mesures_de_boutiques(portee: Portee, periode: periodes.Periode) -> dict:
    """Inscriptions, boutiques payantes, premiers paiements, conversion, actives."""
    debut, fin = _bornes_sql(periode)
    fuseau = _fuseau()

    inscrites = list(
        inscriptions_creditees(portee.rattachements())
        .filter(valid_from__gte=debut, valid_from__lt=fin)
        .values_list('organization_id', 'valid_from')
    )
    jours_inscription = [(timezone.localtime(v, fuseau).date(), 1) for _, v in inscrites]
    n_inscrites, n_inscrites_avant, serie_inscrites = _replier_comptes(jours_inscription, periode)
    orgs_periode = {o for o, v in inscrites if periode.seau_de(timezone.localtime(v, fuseau).date()) is not None}
    orgs_avant = {o for o, v in inscrites if periode.dans_la_precedente(timezone.localtime(v, fuseau).date())}

    # Une rangée par (jour, boutique) : le compte DISTINCT par seau se fait ici.
    payes = (
        portee.evaluations()
        .filter(paid_at__gte=debut, paid_at__lt=fin)
        .annotate(jour=TruncDate('paid_at', tzinfo=fuseau))
        .values_list('jour', 'attribution__organization_id')
        .order_by()
        .distinct()
    )
    par_seau: list[set] = [set() for _ in periode.seaux]
    payantes, payantes_avant = set(), set()
    for jour, org in payes:
        rang = periode.seau_de(jour)
        if rang is not None:
            par_seau[rang].add(org)
            payantes.add(org)
        elif periode.dans_la_precedente(jour):
            payantes_avant.add(org)

    premiers = (
        portee.evaluations()
        .values('attribution__organization_id')
        .annotate(premier=Min('paid_at'))
        .filter(premier__gte=debut, premier__lt=fin)
        .order_by()
        .values_list('premier', flat=True)
    )
    n_premiers, n_premiers_avant, _ = _replier_comptes(
        [(timezone.localtime(p, fuseau).date(), 1) for p in premiers], periode,
    )

    # La conversion : parmi les inscrites, celles qui ont payé au moins une fois.
    converties = set(
        portee.evaluations()
        .filter(attribution__organization_id__in=orgs_periode | orgs_avant)
        .values_list('attribution__organization_id', flat=True)
        .order_by()
        .distinct()
    )
    conversion = periodes.taux(len(orgs_periode & converties), len(orgs_periode))
    conversion_avant = periodes.taux(len(orgs_avant & converties), len(orgs_avant))

    ouverts = portee.rattachements().filter(valid_to__isnull=True)
    n_ouverts = ouverts.count()
    n_actives = avec_niveau_d_usage(ouverts).filter(jours_actifs_30j__gt=0).count()

    return {
        'kpis': {
            'shops_registered': _compte_lisible(n_inscrites, n_inscrites_avant),
            'shops_paying': _compte_lisible(len(payantes), len(payantes_avant)),
            'first_payments': _compte_lisible(n_premiers, n_premiers_avant),
            'conversion': {
                'value': conversion,
                'previous': conversion_avant,
                'points': periodes.ecart_points(conversion, conversion_avant),
                'registered': len(orgs_periode),
                'converted': len(orgs_periode & converties),
            },
            'active_shops': {'value': n_actives, 'open': n_ouverts},
        },
        'series': {
            'shops_registered': serie_inscrites,
            'shops_paying': [len(s) for s in par_seau],
        },
    }


def _par_jour(qs, champ_date, periode, *, champ_montant='amount'):
    """[(jour, devise, montant)] agrégés par jour en SQL, sur les deux périodes."""
    if champ_date == 'paid_on':
        qs = qs.filter(**{f'{champ_date}__gte': periode.debut_precedent, f'{champ_date}__lte': periode.fin})
        return qs.values_list(champ_date, 'currency').annotate(t=Sum(champ_montant)).order_by()
    debut, fin = _bornes_sql(periode)
    qs = qs.filter(**{f'{champ_date}__gte': debut, f'{champ_date}__lt': fin})
    return (
        qs.annotate(jour=TruncDate(champ_date, tzinfo=_fuseau()))
        .values_list('jour', 'currency')
        .annotate(t=Sum(champ_montant))
        .order_by()
    )


def mesures_d_argent(qs, champ_date, periode, *, champ_montant='amount') -> dict:
    return _replier_montants(_par_jour(qs, champ_date, periode, champ_montant=champ_montant), periode)


def gains_par_source(portee: Portee, periode: periodes.Periode) -> dict:
    """Les commissions gagnées, ventilées par SOURCE (abonnements, matériel).

    ⚠ Le total ``earned`` / ``commissions`` reste la somme des deux sources, par
    devise : ce sont les mêmes lignes, vues autrement.
    """
    return {
        origine: _montants_lisibles(
            mesures_d_argent(portee.gains().filter(origin=origine), 'created_at', periode)
        )
        for origine in CommissionLine.Origin.values
    }


#: Une vente déclarée et non réglée depuis plus de ce nombre de jours se signale.
JOURS_SANS_REGLEMENT = 7


def materiel(portee: Portee, periode: periodes.Periode) -> dict:
    """Le matériel du titulaire : ventes réglées (par devise), ventes à régler,
    appareils confiés et leur valeur au catalogue (par devise, jamais sommée).

    ⚠ Ce sont SES ventes : l'agent en connaît le total, c'est le prix qu'il a
    annoncé. Ni taux ni assiette ici.
    """
    ventes = portee.ventes()
    reglees = ventes.filter(status=EquipmentSale.Status.CONFIRMED)
    montants = mesures_d_argent(reglees, 'confirmed_at', periode, champ_montant='total')
    debut, fin = _instant(periode.debut), _instant(periode.fin + timedelta(days=1))
    limite = timezone.now() - timedelta(days=JOURS_SANS_REGLEMENT)
    attente = ventes.filter(status=EquipmentSale.Status.AWAITING_PAYMENT).aggregate(
        n=Count('id'), anciennes=Count('id', filter=Q(sold_at__lt=limite)),
    )
    detenus = dict(portee.stock_confie().values_list('item_id').annotate(u=Sum('units')).order_by())
    valeur = defaultdict(Decimal)
    for item_id, devise, montant in EquipmentPrice.objects.filter(item_id__in=detenus).values_list(
        'item_id', 'currency', 'amount',
    ):
        valeur[devise] += montant * detenus[item_id]
    return {
        'sales_settled': _montants_lisibles(montants),
        'sales_settled_count': reglees.filter(confirmed_at__gte=debut, confirmed_at__lt=fin).count(),
        'awaiting_payment': attente['n'],
        'awaiting_over_7_days': attente['anciennes'],
        'units_held': sum(detenus.values()),
        'stock_value': [{'currency': d, 'amount': str(v)} for d, v in sorted(valeur.items())],
    }


def entonnoir(portee: Portee) -> dict:
    """Les boutiques rattachées EN CE MOMENT, par statut de leur dernier abonnement."""
    ouverts = portee.rattachements().filter(valid_to__isnull=True)
    statuts = dict(
        avec_abonnement(ouverts).values_list('abonnement_statut').annotate(n=Count('id')).order_by()
    )
    deja_payees = (
        portee.evaluations().filter(attribution__valid_to__isnull=True)
        .values('attribution__organization_id').order_by().distinct().count()
    )
    return {
        'open': sum(statuts.values()),
        'ever_paid': deja_payees,
        'trial': statuts.get('trial', 0),
        'active': statuts.get('active', 0),
        'past_due': statuts.get('past_due', 0),
        'lapsed': sum(statuts.get(s, 0) for s in STATUTS_PERDUS),
        'none': statuts.get(None, 0),
    }


def _dus_par_devise(lignes, versements) -> list[dict]:
    """Le reste dû, sommé PAR DEVISE sur tous les créanciers des lignes données."""
    total = defaultdict(Decimal)
    for soldes_d_un in tableau_des_soldes(lignes, versements).values():
        for s in soldes_d_un:
            total[s['currency']] += Decimal(s['due'])
    return [{'currency': d, 'amount': str(total[d])} for d in sorted(total)]


def _somme_par_devise(*listes) -> list[dict]:
    total = defaultdict(Decimal)
    for liste in listes:
        for x in liste:
            total[x['currency']] += Decimal(x['amount'])
    return [{'currency': d, 'amount': str(total[d])} for d in sorted(total)]


def dus_globaux() -> dict:
    """Ce que la plateforme doit, et ce que les partenaires OUVERTS doivent à leurs agents.

    L'agent d'un partenaire fermé est payé par l'administration « pour le
    compte » : son dû compte côté plateforme, comme l'écran Argent le range.
    """
    lignes = CommissionLine.objects.all()
    versements = Payout.objects.filter(cancelled_at__isnull=True)
    chez_un_partenaire_ouvert = Q(creditor_agent__partner__isnull=False, creditor_agent__partner__closed_at__isnull=True)
    return {
        'platform': _dus_par_devise(lignes.exclude(chez_un_partenaire_ouvert), versements.exclude(chez_un_partenaire_ouvert)),
        'partners': _dus_par_devise(lignes.filter(chez_un_partenaire_ouvert), versements.filter(chez_un_partenaire_ouvert)),
    }


def classement(periode: periodes.Periode) -> dict:
    """Les cinq partenaires et les cinq agents qui ont le plus de boutiques payantes."""
    debut, fin = _instant(periode.debut), _instant(periode.fin + timedelta(days=1))
    evaluations = PaymentEvaluation.objects.filter(reversed_at__isnull=True, paid_at__gte=debut, paid_at__lt=fin)
    inscrites = inscriptions_creditees(Attribution.objects.all()).filter(valid_from__gte=debut, valid_from__lt=fin)
    lignes = CommissionLine.objects.filter(created_at__gte=debut, created_at__lt=fin)

    def rangs(champ, champ_ligne):
        payantes = dict(
            evaluations.filter(**{f'attribution__{champ}__isnull': False})
            .values_list(f'attribution__{champ}')
            .annotate(n=Count('attribution__organization_id', distinct=True))
            .order_by()
        )
        nouvelles = dict(
            inscrites.filter(**{f'{champ}__isnull': False}).values_list(champ).annotate(n=Count('id')).order_by()
        )
        ids = sorted(
            set(payantes) | set(nouvelles),
            key=lambda i: (-payantes.get(i, 0), -nouvelles.get(i, 0), str(i)),
        )[:TAILLE_CLASSEMENT]
        gains = defaultdict(list)
        for ident, devise, t in (
            lignes.filter(**{f'{champ_ligne}__in': ids}).values_list(champ_ligne, 'currency').annotate(t=Sum('amount')).order_by()
        ):
            gains[ident].append({'currency': devise, 'amount': str(t)})
        return ids, payantes, nouvelles, gains

    ids_p, payantes_p, nouvelles_p, gains_p = rangs('partner_id', 'creditor_partner_id')
    ids_a, payantes_a, nouvelles_a, gains_a = rangs('agent_id', 'creditor_agent_id')
    partenaires = {p.pk: p for p in Partner.objects.select_related('user').filter(pk__in=ids_p)}
    agents = {a.pk: a for a in FieldAgent.objects.select_related('user', 'partner__user').filter(pk__in=ids_a)}
    return {
        'partners': [
            {
                'id': str(i), 'name': str(partenaires[i]),
                'shops_paying': payantes_p.get(i, 0), 'shops_registered': nouvelles_p.get(i, 0),
                'earned': sorted(gains_p.get(i, []), key=lambda x: x['currency']),
            }
            for i in ids_p if i in partenaires
        ],
        'agents': [
            {
                'id': str(i), 'name': str(agents[i]),
                'partner_name': str(agents[i].partner) if agents[i].partner_id else None,
                'shops_paying': payantes_a.get(i, 0), 'shops_registered': nouvelles_a.get(i, 0),
                'earned': sorted(gains_a.get(i, []), key=lambda x: x['currency']),
            }
            for i in ids_a if i in agents
        ],
    }


def contrats_qui_finissent(aujourdhui: date, *, jours=30) -> list[dict]:
    """Les partenaires ouverts et les agents directs dont le contrat finit sous ``jours``."""
    from django.db.models import OuterRef, Subquery

    limite = aujourdhui + timedelta(days=jours)
    fin_p = Subquery(PartnerTerms.objects.filter(partner=OuterRef('pk')).order_by('-valid_from').values('contract_end')[:1])
    fin_a = Subquery(AgentTerms.objects.filter(agent=OuterRef('pk')).order_by('-valid_from').values('contract_end')[:1])
    resultat = []
    for p in (
        Partner.objects.filter(closed_at__isnull=True).select_related('user').annotate(fin=fin_p)
        .filter(fin__gte=aujourdhui, fin__lte=limite).order_by('fin')
    ):
        resultat.append({'type': 'partner', 'id': str(p.pk), 'name': str(p), 'end': p.fin.isoformat(), 'days_left': (p.fin - aujourdhui).days})
    for a in (
        FieldAgent.objects.filter(partner__isnull=True, deactivated_at__isnull=True).select_related('user')
        .annotate(fin=fin_a).filter(fin__gte=aujourdhui, fin__lte=limite).order_by('fin')
    ):
        resultat.append({'type': 'agent', 'id': str(a.pk), 'name': str(a), 'end': a.fin.isoformat(), 'days_left': (a.fin - aujourdhui).days})
    return sorted(resultat, key=lambda x: (x['days_left'], x['name'].lower()))


# ── Les trois publics ───────────────────────────────────────────────────────────


def _commun(portee: Portee, periode: periodes.Periode) -> tuple[dict, dict, dict]:
    boutiques = mesures_de_boutiques(portee, periode)
    gagne = mesures_d_argent(portee.gains(), 'created_at', periode)
    recu = mesures_d_argent(portee.versements_recus(), 'paid_on', periode)
    return boutiques, gagne, recu


def tableau_admin(periode: periodes.Periode, aujourdhui: date, *, partenaire=None, agent=None) -> dict:
    portee = Portee(partenaire=partenaire, agent=agent)
    boutiques, gagne, verse = _commun(portee, periode)
    encaisse = mesures_d_argent(portee.evaluations(), 'paid_at', periode)
    reponse = {
        'period': periode.comme_dict(),
        'scope': _portee_lisible(portee),
        'kpis': boutiques['kpis'],
        'money': {
            'commissions': _montants_lisibles(gagne),
            'commissions_by_origin': gains_par_source(portee, periode),
            'payouts': _montants_lisibles(verse),
            'collected': _montants_lisibles(encaisse),
        },
        'equipment': materiel(portee, periode),
        'series': {
            'buckets': [s.isoformat() for s in periode.seaux],
            **boutiques['series'],
            'commissions': _series_lisibles(gagne),
            'payouts': _series_lisibles(verse),
            'collected': _series_lisibles(encaisse),
        },
        'funnel': entonnoir(portee),
        'relances': relances.resume(
            portee.rattachements(), avec_agent=portee.genre != 'agent', avec_titulaire=portee.genre == 'global',
            aujourdhui=aujourdhui,
        ),
        'estimate': estimations.pour_l_admin(portee.rattachements()),
        # ⚠ Des COMPTES seulement : l'administration ne lit pas le carnet d'un partenaire.
        'prospects': prospects.comptes(
            _prospects_de(portee),
            depuis=_instant(periode.debut), jusqu_a=_instant(periode.fin + timedelta(days=1)),
        ),
    }
    if portee.genre == 'global':
        reponse['referrals_open'] = PartnersSettings.courants().new_referrals_open
        reponse['money']['due_now'] = dus_globaux()
        reponse['leaderboard'] = classement(periode)
        reponse['attention'] = {
            'anomalies_open': Anomaly.objects.filter(resolved_at__isnull=True).count(),
            'contracts_ending': contrats_qui_finissent(aujourdhui),
        }
    elif portee.genre == 'partner':
        propre = _propre_au_partenaire(partenaire, periode, aujourdhui)
        reponse['money'].update(propre['money_partner'])
        reponse['team'] = propre['team']
        reponse['contract'] = propre['contract']
        reponse['objective'] = objectifs.progression(partenaire=partenaire, mois=aujourdhui.replace(day=1))
    else:
        reponse['money']['due_now'] = {'to_me': _dus_par_devise(portee.gains(), portee.versements_recus())}
        reponse['objective'] = objectifs.progression(agent=agent, mois=aujourdhui.replace(day=1))
    return reponse


def _prospects_de(portee: Portee):
    from .models import Prospect

    if portee.genre == 'partner':
        return Prospect.objects.filter(Q(partner=portee.partenaire) | Q(agent__partner=portee.partenaire))
    if portee.genre == 'agent':
        return Prospect.objects.filter(agent=portee.agent)
    return Prospect.objects.all()


def _a_rappeler(qs) -> dict:
    """Pour l'espace : combien de prospects ouverts, et combien sont à revoir aujourd'hui."""
    c = qs.aggregate(
        ouverts=Count('id', filter=Q(status__in=prospects.OUVERTS)),
        a_revoir=Count('id', filter=Q(
            status__in=prospects.OUVERTS, follow_up_on__isnull=False, follow_up_on__lte=timezone.localdate(),
        )),
    )
    return {'open': c['ouverts'], 'to_follow_up': c['a_revoir']}


def _portee_lisible(portee: Portee) -> dict:
    if portee.genre == 'global':
        return {'type': 'global'}
    titulaire = portee.partenaire or portee.agent
    return {'type': portee.genre, 'id': str(titulaire.pk), 'name': str(titulaire)}


def _propre_au_partenaire(partenaire, periode, aujourdhui) -> dict:
    """Ce qu'il doit à ses agents, ce qu'il leur a versé, son équipe, son contrat."""
    portee = Portee(partenaire=partenaire)
    lignes_agents = CommissionLine.objects.filter(debtor_partner=partenaire)
    versements_agents = Payout.objects.filter(cancelled_at__isnull=True, debtor_partner=partenaire)
    doit = mesures_d_argent(lignes_agents, 'created_at', periode)
    a_verse = mesures_d_argent(versements_agents, 'paid_on', periode)
    conditions = services.conditions_courantes(partenaire)
    fin = conditions.contract_end if conditions else None
    return {
        'money_partner': {
            'owed_to_agents': _montants_lisibles(doit),
            'paid_to_agents': _montants_lisibles(a_verse),
            'due_to_me': _dus_par_devise(portee.gains(), portee.versements_recus()),
            'due_to_agents': _dus_par_devise(
                CommissionLine.objects.filter(creditor_agent__partner=partenaire),
                Payout.objects.filter(cancelled_at__isnull=True, creditor_agent__partner=partenaire),
            ),
        },
        'team': equipe(partenaire, periode),
        'contract': {
            'end': fin.isoformat() if fin else None,
            'days_left': (fin - aujourdhui).days if fin else None,
            'ended': bool(fin and fin < aujourdhui),
        },
    }


def equipe(partenaire, periode: periodes.Periode) -> list[dict]:
    """Les agents d'un partenaire, avec ce qu'ils ont fait dans la période.

    ⚠ Ni taux ni part : le partenaire les règle sur la fiche de l'agent, pas ici.
    """
    debut, fin = _instant(periode.debut), _instant(periode.fin + timedelta(days=1))
    agents = list(
        services.precharger_codes_et_conditions(
            FieldAgent.objects.filter(partner=partenaire).select_related('user'), AgentTerms,
        ).order_by('user__last_name', 'user__first_name')
    )
    ids = [a.pk for a in agents]
    nouvelles = dict(
        inscriptions_creditees(Attribution.objects.filter(agent_id__in=ids))
        .filter(valid_from__gte=debut, valid_from__lt=fin)
        .values_list('agent_id').annotate(n=Count('id')).order_by()
    )
    payantes = dict(
        PaymentEvaluation.objects.filter(
            reversed_at__isnull=True, attribution__agent_id__in=ids, paid_at__gte=debut, paid_at__lt=fin,
        )
        .values_list('attribution__agent_id')
        .annotate(n=Count('attribution__organization_id', distinct=True))
        .order_by()
    )
    ouvertes = dict(
        Attribution.objects.filter(agent_id__in=ids, valid_to__isnull=True)
        .values_list('agent_id').annotate(n=Count('id')).order_by()
    )
    soldes = tableau_des_soldes(
        CommissionLine.objects.filter(creditor_agent_id__in=ids),
        Payout.objects.filter(cancelled_at__isnull=True, creditor_agent_id__in=ids),
    )
    cibles = objectifs.progressions_des_agents(agents)
    rangees = []
    for a in agents:
        code = services.code_lu(a, agent=a)
        rangees.append({
            'id': str(a.pk),
            'name': str(a),
            'code': code.code if code else None,
            'is_active': a.is_active,
            'shops_open': ouvertes.get(a.pk, 0),
            'shops_registered': nouvelles.get(a.pk, 0),
            'shops_paying': payantes.get(a.pk, 0),
            'due': [{'currency': s['currency'], 'amount': s['due']} for s in soldes.get(('agent', str(a.pk)), [])],
            'objective': cibles.get(str(a.pk)),
        })
    return rangees


def tableau_partenaire(partenaire, periode: periodes.Periode, aujourdhui: date) -> dict:
    """L'accueil du partenaire : ses boutiques, ses gains, son équipe, son contrat."""
    portee = Portee(partenaire=partenaire)
    boutiques, gagne, recu = _commun(portee, periode)
    propre = _propre_au_partenaire(partenaire, periode, aujourdhui)
    return {
        'period': periode.comme_dict(),
        'kpis': boutiques['kpis'],
        'money': {
            'earned': _montants_lisibles(gagne),
            'earned_by_origin': gains_par_source(portee, periode),
            'received': _montants_lisibles(recu),
            **propre['money_partner'],
        },
        'equipment': materiel(portee, periode),
        'series': {
            'buckets': [s.isoformat() for s in periode.seaux],
            **boutiques['series'],
            'earned': _series_lisibles(gagne),
            'received': _series_lisibles(recu),
        },
        'funnel': entonnoir(portee),
        'relances': relances.resume(portee.rattachements(), avec_agent=True, aujourdhui=aujourdhui),
        'estimate': estimations.pour_le_partenaire(partenaire, portee.rattachements()),
        'objective': objectifs.progression(partenaire=partenaire, mois=aujourdhui.replace(day=1)),
        # Ses prospects à lui, pas ceux de ses agents : c'est sa liste d'appels.
        'prospects': _a_rappeler(_prospects_de(Portee(partenaire=partenaire)).filter(partner=partenaire)),
        'team': propre['team'],
        'contract': propre['contract'],
    }


def tableau_agent(agent, periode: periodes.Periode) -> dict:
    """L'accueil de l'agent : ses boutiques, ce qu'il a gagné et reçu, ce qu'on lui doit.

    ⚠ Clés FIGÉES par un test : ni taux, ni assiette, ni part, ni encaissé.
    """
    portee = Portee(agent=agent)
    boutiques, gagne, recu = _commun(portee, periode)
    return {
        'period': periode.comme_dict(),
        'kpis': boutiques['kpis'],
        'money': {
            'earned': _montants_lisibles(gagne),
            'earned_by_origin': gains_par_source(portee, periode),
            'received': _montants_lisibles(recu),
            'due_to_me': _dus_par_devise(portee.gains(), portee.versements_recus()),
        },
        'equipment': materiel(portee, periode),
        'series': {
            'buckets': [s.isoformat() for s in periode.seaux],
            **boutiques['series'],
            'earned': _series_lisibles(gagne),
            'received': _series_lisibles(recu),
        },
        'funnel': entonnoir(portee),
        'relances': relances.resume(portee.rattachements(), avec_agent=False),
        'estimate': estimations.pour_l_agent(agent, portee.rattachements()),
        # L'objectif est celui du MOIS CALENDAIRE, quelle que soit la période choisie.
        'objective': objectifs.progression(agent=agent),
        'prospects': _a_rappeler(_prospects_de(portee)),
    }
