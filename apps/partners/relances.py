"""
Les boutiques à RELANCER : celles où un passage ou un appel change quelque chose.

┌──────────────────────────────────────────────────────────────────────────────┐
│ TROIS RAISONS, ET UNE BOUTIQUE PEUT EN AVOIR PLUSIEURS.                      │
│                                                                              │
│ ``trial_ending`` : son essai se termine dans les 3 jours (aujourd'hui        │
│ compris). C'est le moment de passer : une boutique qui paie à la fin de son  │
│ essai est une commission, une qui laisse filer est perdue.                   │
│ ``past_due`` : son abonnement est en retard de paiement.                     │
│ ``inactive`` : AUCUNE vente depuis 14 jours ou plus. Une boutique qui n'a    │
│ jamais vendu compte depuis son rattachement : inscrite il y a 14 jours sans  │
│ une vente, elle n'a pas démarré.                                             │
│                                                                              │
│ ⚠ Les jours sont ceux de KINSHASA : 23 h 30 UTC est déjà demain là-bas.     │
│ ⚠ Jamais un montant : la raison et l'usage disent quoi faire, pas combien la │
│ boutique vend.                                                               │
│                                                                              │
│ Les conditions sont posées UNE fois, en SQL : le filtre, le classement et la │
│ raison affichée lisent les mêmes annotations, ils ne peuvent pas diverger.   │
└──────────────────────────────────────────────────────────────────────────────┘

Ordre d'urgence : les essais qui finissent le plus tôt, puis les retards, puis
l'inactivité la plus longue.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.db.models import BooleanField, Case, DateTimeField, ExpressionWrapper, F, IntegerField, Q, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from .lectures import avec_abonnement, avec_niveau_d_usage

JOURS_ESSAI = 3
JOURS_INACTIVITE = 14

ESSAI, RETARD, INACTIVE = 'trial_ending', 'past_due', 'inactive'
RAISONS = (ESSAI, RETARD, INACTIVE)
#: L'annotation qui porte chaque raison (pour filtrer une seule raison).
CHAMP_DE_RAISON = {ESSAI: 'relance_essai', RETARD: 'relance_retard', INACTIVE: 'relance_inactif'}

#: L'urgence par défaut, et les autres ordres qu'un écran peut demander.
TRIS = {
    'urgence': ('rang_relance', 'cle_essai', 'cle_inactivite'),
    'nom': ('organization__name',),
    'depuis': ('valid_from',),
}
TRI_DEFAUT = TRIS['urgence']


def _debut(jour: date):
    return timezone.make_aware(datetime.combine(jour, time.min), timezone.get_default_timezone())


def annoter(rattachements, aujourdhui: date | None = None):
    """Les rattachements OUVERTS de ``rattachements``, annotés et réduits à ceux à relancer."""
    aujourdhui = aujourdhui or timezone.localdate()
    # Un essai finit « dans les 3 jours » s'il finit d'ici la fin du 3e jour qui suit.
    fin_fenetre = _debut(aujourdhui + timedelta(days=JOURS_ESSAI + 1))
    # 14 jours sans vente : la dernière vente date du jour J-14 ou d'avant.
    seuil = _debut(aujourdhui - timedelta(days=JOURS_INACTIVITE - 1))

    essai = Q(abonnement_statut='trial', abonnement_fin_essai__gte=_debut(aujourdhui), abonnement_fin_essai__lt=fin_fenetre)
    retard = Q(abonnement_statut='past_due')
    inactif = Q(derniere_vente__lt=seuil) | Q(derniere_vente__isnull=True, valid_from__lt=seuil)

    qs = avec_abonnement(avec_niveau_d_usage(rattachements.filter(valid_to__isnull=True)))
    return qs.annotate(
        relance_essai=ExpressionWrapper(essai, output_field=BooleanField()),
        relance_retard=ExpressionWrapper(retard, output_field=BooleanField()),
        relance_inactif=ExpressionWrapper(inactif, output_field=BooleanField()),
        rang_relance=Case(When(essai, then=Value(0)), When(retard, then=Value(1)), default=Value(2), output_field=IntegerField()),
        cle_essai=Case(When(essai, then=F('abonnement_fin_essai')), default=Value(None), output_field=DateTimeField()),
        cle_inactivite=Coalesce('derniere_vente', 'valid_from'),
    ).filter(essai | retard | inactif)


def raisons(rattachement) -> list[str]:
    return [r for r, oui in (
        (ESSAI, rattachement.relance_essai), (RETARD, rattachement.relance_retard), (INACTIVE, rattachement.relance_inactif),
    ) if oui]


def jours_sans_vente(rattachement, aujourdhui: date | None = None) -> int | None:
    """Les jours depuis la dernière vente (ou depuis le rattachement, si aucune vente)."""
    aujourdhui = aujourdhui or timezone.localdate()
    repere = rattachement.derniere_vente or rattachement.valid_from
    if repere is None:
        return None
    return (aujourdhui - timezone.localtime(repere).date()).days


def ligne(rattachement, *, avec_titulaire: bool, avec_agent: bool, aujourdhui: date | None = None) -> dict:
    """Une boutique à relancer, sans aucun montant."""
    o = rattachement.organization
    rangee = {
        'id': str(rattachement.pk),
        'organization': {'id': str(o.pk), 'name': o.name, 'city': o.city or '', 'phone': o.phone or ''},
        'since': rattachement.valid_from,
        'reasons': raisons(rattachement),
        'trial_end': rattachement.abonnement_fin_essai if rattachement.relance_essai else None,
        'days_without_sale': jours_sans_vente(rattachement, aujourdhui),
        'subscription': {'status': rattachement.abonnement_statut, 'plan': rattachement.abonnement_plan}
        if rattachement.abonnement_statut else None,
        'usage': {'active_days_30': rattachement.jours_actifs_30j, 'last_sale': rattachement.derniere_vente},
    }
    if avec_agent:
        rangee['agent'] = {'id': str(rattachement.agent_id), 'name': str(rattachement.agent)} if rattachement.agent_id else None
    if avec_titulaire:
        rangee['partner'] = (
            {'id': str(rattachement.partner_id), 'name': str(rattachement.partner)} if rattachement.partner_id else None
        )
    return rangee


def resume(
    rattachements, *, avec_agent: bool, avec_titulaire: bool = False, aujourdhui: date | None = None, combien: int = 3,
) -> dict:
    """Pour un tableau de bord : combien, et les plus urgentes."""
    qs = annoter(rattachements, aujourdhui).select_related('organization', 'agent__user', 'partner__user').order_by(
        *[F(c).asc(nulls_last=True) for c in TRI_DEFAUT], 'pk',
    )
    return {
        'count': qs.count(),
        'top': [ligne(a, avec_titulaire=avec_titulaire, avec_agent=avec_agent, aujourdhui=aujourdhui) for a in qs[:combien]],
    }
