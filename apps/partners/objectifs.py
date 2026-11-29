"""
Les objectifs mensuels : combien de boutiques inscrire, combien de payantes.

┌──────────────────────────────────────────────────────────────────────────────┐
│ QUI FIXE QUOI.                                                               │
│                                                                              │
│ L'administration fixe l'objectif d'un partenaire et d'un agent DIRECT. Un    │
│ partenaire fixe celui de SES agents. Un agent ne fixe rien, il lit le sien.  │
│ L'administration ne fixe pas l'objectif de l'agent d'un partenaire : c'est   │
│ le partenaire qui pilote son équipe, et deux chefs pour un agent finissent   │
│ par se contredire.                                                           │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Le RÉALISÉ se compte avec les règles du tableau de bord, jamais autrement :
une inscription selon `pilotage.inscriptions_creditees`, une payante comme une
boutique au moins une fois payée dans le mois (évaluation non contrepassée).
Deux comptes pour la même chose finiraient par diverger, et l'objectif se
lirait atteint sur une carte et manqué sur l'autre.

⚠ Un mois PASSÉ est figé : on juge un mois sur l'objectif qu'il avait.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time
from typing import Iterable

from django.db import transaction
from django.db.models import Count, Q
from django.db.models.functions import TruncMonth
from django.utils import timezone

from .journal import Acte, Role, consigner, ecart
from .models import Attribution, FieldAgent, MonthlyObjective, Partner, PaymentEvaluation
from .refus import Refus

PLAFOND = 10_000


def mois_courant(aujourdhui: date | None = None) -> date:
    return (aujourdhui or timezone.localdate()).replace(day=1)


def _mois_suivant(mois: date) -> date:
    return date(mois.year + mois.month // 12, mois.month % 12 + 1, 1)


def _bornes(mois: date):
    fuseau = timezone.get_default_timezone()
    return (
        timezone.make_aware(datetime.combine(mois, time.min), fuseau),
        timezone.make_aware(datetime.combine(_mois_suivant(mois), time.min), fuseau),
    )


def lire_mois(brut) -> date | None:
    """« 2026-12 » ou « 2026-12-01 » devient le 1er du mois ; illisible : ``None``."""
    if isinstance(brut, date):
        return brut.replace(day=1)
    try:
        annee, mois = (int(x) for x in str(brut or '').strip().split('-')[:2])
        return date(annee, mois, 1)
    except (TypeError, ValueError):
        return None


def _cible(valeur, champ) -> int:
    try:
        n = int(valeur)
    except (TypeError, ValueError):
        raise Refus('Un objectif est un nombre de boutiques.', 'objectif_illisible', field=champ) from None
    if n < 0 or n > PLAFOND:
        raise Refus(f'Un objectif va de 0 à {PLAFOND} boutiques.', 'objectif_illisible', field=champ)
    return n


@transaction.atomic
def fixer_objectif(
    *, partenaire: Partner | None = None, agent: FieldAgent | None = None, mois, inscrites, payantes,
    par, role: str, request=None,
) -> MonthlyObjective:
    """Pose (ou remplace) l'objectif d'un mois. ``role`` dit QUI le fixe."""
    if (partenaire is None) == (agent is None):
        raise ValueError('Un objectif vise un partenaire OU un agent.')
    mois = lire_mois(mois)
    if mois is None:
        raise Refus("Choisissez le mois de l'objectif (AAAA-MM).", 'mois_requis')
    if mois < mois_courant():
        raise Refus("Un mois passé est figé : on le juge sur l'objectif qu'il avait.", 'mois_passe')
    inscrites = _cible(inscrites, 'shops_registered')
    payantes = _cible(payantes, 'shops_paying')

    # Le sujet est relu sous verrou : un objet en mémoire peut dater d'avant sa
    # fermeture ou sa désactivation.
    if partenaire is not None:
        partenaire = Partner.objects.select_for_update().get(pk=partenaire.pk)
    else:
        agent = FieldAgent.objects.select_for_update().get(pk=agent.pk)
    if partenaire is not None:
        if role != Role.ADMIN:
            raise Refus("Seule l'administration fixe l'objectif d'un partenaire.", 'objectif_interdit', statut=403)
        if partenaire.closed_at is not None:
            raise Refus('Ce partenaire est fermé.', 'partenaire_ferme')
        cible, sujet = {'partner': partenaire}, partenaire
    else:
        if role == Role.ADMIN and agent.partner_id is not None:
            raise Refus(
                "Cet agent travaille pour un partenaire : c'est lui qui fixe son objectif.",
                'objectif_du_partenaire', statut=403,
            )
        if role == Role.AGENT:
            raise Refus('Un agent ne fixe pas son propre objectif.', 'objectif_interdit', statut=403)
        if not agent.is_active:
            raise Refus('Cet agent est désactivé.', 'agent_desactive')
        cible, sujet = {'agent': agent}, agent

    objectif = MonthlyObjective.objects.select_for_update().filter(month=mois, **cible).first()
    avant = (
        {'shops_registered': objectif.shops_registered, 'shops_paying': objectif.shops_paying}
        if objectif else {}
    )
    if objectif is None:
        objectif = MonthlyObjective(month=mois, **cible)
    objectif.shops_registered = inscrites
    objectif.shops_paying = payantes
    objectif.set_by = par
    objectif.set_by_role = role
    objectif.save()
    a, b = ecart(avant, {'shops_registered': inscrites, 'shops_paying': payantes})
    consigner(
        acteur=par, role=role, action=Acte.OBJECTIF, cible_type='objective', cible=sujet,
        avant={'month': mois.isoformat(), **a}, apres={'month': mois.isoformat(), **b}, request=request,
    )
    return objectif


def realises(*, partenaires: Iterable = (), agents: Iterable = (), premier: date, dernier: date) -> dict:
    """Le réalisé de chaque sujet, mois par mois, entre deux mois inclus.

    Rend ``{(genre, ident, mois): (inscrites, payantes)}`` où ``genre`` vaut
    ``'partner'`` ou ``'agent'``. DEUX requêtes, quels que soient le nombre de
    sujets et de mois : une liste d'objectifs de tous les mois se chiffre d'un
    coup. Une boutique d'un agent compte aussi pour son partenaire.
    """
    from .pilotage import inscriptions_creditees

    partenaires, agents = {str(p) for p in partenaires}, {str(a) for a in agents}
    if not partenaires and not agents:
        return {}
    fuseau = timezone.get_default_timezone()
    debut, _ = _bornes(premier)
    _, fin = _bornes(dernier)
    rattachements = Attribution.objects.filter(Q(partner_id__in=partenaires) | Q(agent_id__in=agents))
    comptes: dict = defaultdict(lambda: [0, set()])

    def sujets(partenaire_id, agent_id):
        if partenaire_id is not None and str(partenaire_id) in partenaires:
            yield ('partner', str(partenaire_id))
        if agent_id is not None and str(agent_id) in agents:
            yield ('agent', str(agent_id))

    inscrites = (
        inscriptions_creditees(rattachements)
        .filter(valid_from__gte=debut, valid_from__lt=fin)
        .annotate(m=TruncMonth('valid_from', tzinfo=fuseau))
        .values_list('partner_id', 'agent_id', 'm')
        .annotate(n=Count('id'))
        .order_by()
    )
    for partenaire_id, agent_id, m, n in inscrites:
        for genre, ident in sujets(partenaire_id, agent_id):
            comptes[(genre, ident, _jour(m))][0] += n
    payes = (
        PaymentEvaluation.objects.filter(
            reversed_at__isnull=True, attribution__in=rattachements, paid_at__gte=debut, paid_at__lt=fin,
        )
        .annotate(m=TruncMonth('paid_at', tzinfo=fuseau))
        .values_list('attribution__partner_id', 'attribution__agent_id', 'm', 'attribution__organization_id')
        .order_by()
        .distinct()
    )
    for partenaire_id, agent_id, m, org in payes:
        for genre, ident in sujets(partenaire_id, agent_id):
            comptes[(genre, ident, _jour(m))][1].add(org)
    return {cle: (v[0], len(v[1])) for cle, v in comptes.items()}


def _jour(valeur) -> date:
    return valeur.date() if isinstance(valeur, datetime) else valeur


def _lisible(objectif: MonthlyObjective | None, mois: date, inscrites: int, payantes: int) -> dict | None:
    """``None`` quand il n'y a pas d'objectif : deux cibles à zéro n'en sont pas un."""
    if objectif is None or not (objectif.shops_registered or objectif.shops_paying):
        return None
    return {
        'month': mois.isoformat(),
        'target': {'shops_registered': objectif.shops_registered, 'shops_paying': objectif.shops_paying},
        'done': {'shops_registered': inscrites, 'shops_paying': payantes},
        'set_by_role': objectif.set_by_role,
    }


def progression(*, partenaire: Partner | None = None, agent: FieldAgent | None = None, mois: date | None = None) -> dict | None:
    """L'objectif d'un mois et ce qui en est fait. Trois requêtes au plus."""
    mois = mois or mois_courant()
    sujet = partenaire or agent
    genre = 'partner' if partenaire is not None else 'agent'
    objectif = MonthlyObjective.objects.filter(month=mois, **{genre: sujet}).first()
    if objectif is None or not (objectif.shops_registered or objectif.shops_paying):
        return None
    faits = realises(
        partenaires=[sujet.pk] if partenaire is not None else (), agents=[sujet.pk] if agent is not None else (),
        premier=mois, dernier=mois,
    )
    return _lisible(objectif, mois, *faits.get((genre, str(sujet.pk), mois), (0, 0)))


def progressions_des_agents(agents: Iterable[FieldAgent], mois: date | None = None) -> dict[str, dict | None]:
    """L'objectif de chaque agent, en requêtes CONSTANTES quel que soit leur nombre."""
    mois = mois or mois_courant()
    ids = [a.pk for a in agents]
    objectifs = {o.agent_id: o for o in MonthlyObjective.objects.filter(agent_id__in=ids, month=mois)}
    if not any(o.shops_registered or o.shops_paying for o in objectifs.values()):
        return {str(i): None for i in ids}
    faits = realises(agents=ids, premier=mois, dernier=mois)
    return {str(i): _lisible(objectifs.get(i), mois, *faits.get(('agent', str(i), mois), (0, 0))) for i in ids}


def realise_de(objectifs: list[MonthlyObjective]) -> dict[str, dict]:
    """Pour une LISTE d'objectifs (une page) : ce qui est fait pour chacun, en deux requêtes."""
    if not objectifs:
        return {}
    faits = realises(
        partenaires=[o.partner_id for o in objectifs if o.partner_id],
        agents=[o.agent_id for o in objectifs if o.agent_id],
        premier=min(o.month for o in objectifs), dernier=max(o.month for o in objectifs),
    )
    sortie = {}
    for o in objectifs:
        genre, ident = ('partner', str(o.partner_id)) if o.partner_id else ('agent', str(o.agent_id))
        inscrites, payantes = faits.get((genre, ident, o.month), (0, 0))
        sortie[str(o.pk)] = {'shops_registered': inscrites, 'shops_paying': payantes}
    return sortie


def _sujet(o: MonthlyObjective) -> dict:
    if o.partner_id:
        return {'type': 'partner', 'id': str(o.partner_id), 'name': str(o.partner)}
    return {'type': 'agent', 'id': str(o.agent_id), 'name': str(o.agent)}


def lignes(objectifs: list[MonthlyObjective]) -> list[dict]:
    """Une page d'objectifs, chacun avec ce qui en est fait (deux requêtes de plus)."""
    faits = realise_de(objectifs)
    return [
        {
            'id': str(o.pk),
            'month': o.month.isoformat(),
            'subject': _sujet(o),
            'target': {'shops_registered': o.shops_registered, 'shops_paying': o.shops_paying},
            'done': faits[str(o.pk)],
            'set_by_role': o.set_by_role,
            'updated_at': o.updated_at,
        }
        for o in objectifs
    ]


#: Les tris d'une liste d'objectifs.
TRIS = {'mois': ('month',), 'modifie': ('updated_at',)}
TRI_DEFAUT = ('-month', '-updated_at')
