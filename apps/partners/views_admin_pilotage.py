"""
`GET /partners/admin/tableau-de-bord/` : le tableau de bord du parrainage, pour
l'administration.

Sans paramètre, il porte sur tout le module ; avec `?partner=` ou `?agent=`, il
porte sur ce titulaire seul (c'est la « Vue d'ensemble » de sa fiche). La
période se choisit par `?periode=30j|3m|12m` (30 jours par défaut).

⚠ Une période inconnue, un identifiant illisible ou les deux titulaires à la
fois sont REFUSÉS (400), jamais ignorés : un écran qui annoncerait « 12 mois »
au-dessus des chiffres de 30 jours ne se corrigerait par personne.
"""
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.platform_admin.permissions import HasPlatformPermission, IsPlatformAdmin

from . import objectifs, periodes, pilotage, relances
from .journal import Role
from .models import Attribution, FieldAgent, MonthlyObjective, Partner
from .permissions import ModuleActif
from .refus import Refus
from .tri import FILTRES
from .views_admin_argent import _uuid_ou_none

GARDES = [ModuleActif, IsAuthenticated, IsPlatformAdmin, HasPlatformPermission]


def periode_demandee(request) -> periodes.Periode:
    cle = periodes.lire_cle(request.query_params.get('periode'))
    if cle is None:
        raise Refus(
            f"Période inconnue. Choisissez parmi : {', '.join(periodes.CLES)}.", 'periode_inconnue',
        )
    return periodes.bornes(cle, timezone.localdate())


class AdminTableauDeBordView(APIView):
    permission_classes = GARDES
    action_permissions = {'get': 'partners.view'}

    def get(self, request):
        p = request.query_params
        if p.get('partner') and p.get('agent'):
            raise Refus('Un tableau de bord porte sur un partenaire OU un agent, pas les deux.', 'portee_double')
        partenaire = agent = None
        if p.get('partner'):
            partenaire = Partner.objects.select_related('user').filter(pk=_uuid_ou_none(p['partner'])).first()
            if partenaire is None:
                raise Refus('Partenaire introuvable.', 'introuvable', statut=404)
        if p.get('agent'):
            agent = FieldAgent.objects.select_related('user', 'partner__user').filter(pk=_uuid_ou_none(p['agent'])).first()
            if agent is None:
                raise Refus('Agent introuvable.', 'introuvable', statut=404)
        return Response(
            pilotage.tableau_admin(periode_demandee(request), timezone.localdate(), partenaire=partenaire, agent=agent)
        )


class AdminARelancerViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les boutiques rattachées à relancer, toutes ou celles d'un titulaire (`?partner=`, `?agent=`).

    `?raison=trial_ending|past_due|inactive` n'en garde qu'une ; l'ordre par défaut
    est l'urgence. ⚠ Pas de montant de vente, comme partout dans le module.
    """

    permission_classes = GARDES
    action_permissions = {'list': 'partners.view'}
    filter_backends = FILTRES
    tris = relances.TRIS
    tri_defaut = relances.TRI_DEFAUT

    def get_queryset(self):
        p = self.request.query_params
        base = Attribution.objects.all()
        if p.get('partner'):
            base = base.filter(partner_id=_uuid_ou_none(p['partner']))
        if p.get('agent'):
            base = base.filter(agent_id=_uuid_ou_none(p['agent']))
        raison = p.get('raison')
        if raison and raison not in relances.RAISONS:
            raise Refus(f"Raison inconnue. Choisissez parmi : {', '.join(relances.RAISONS)}.", 'raison_inconnue')
        qs = relances.annoter(base).select_related('organization', 'agent__user', 'partner__user')
        if raison:
            qs = qs.filter(**{relances.CHAMP_DE_RAISON[raison]: True})
        return qs

    def list(self, request, *args, **kwargs):
        aujourdhui = timezone.localdate()
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response([
            relances.ligne(a, avec_titulaire=True, avec_agent=True, aujourdhui=aujourdhui) for a in page
        ])


class AdminObjectifViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les objectifs mensuels : les lire (`?partner=`, `?agent=`, `?month=AAAA-MM`), les fixer.

    ⚠ L'administration fixe l'objectif d'un partenaire ou d'un agent DIRECT ;
    celui de l'agent d'un partenaire est refusé (`objectifs.fixer_objectif`).
    """

    permission_classes = GARDES
    http_method_names = ['get', 'post', 'head', 'options']
    action_permissions = {'list': 'partners.view', 'create': 'partners.manage'}
    filter_backends = FILTRES
    tris = objectifs.TRIS
    tri_defaut = objectifs.TRI_DEFAUT

    def get_queryset(self):
        p = self.request.query_params
        qs = MonthlyObjective.objects.select_related('partner__user', 'agent__user')
        if p.get('partner'):
            qs = qs.filter(partner_id=_uuid_ou_none(p['partner']))
        if p.get('agent'):
            qs = qs.filter(agent_id=_uuid_ou_none(p['agent']))
        if p.get('month'):
            mois = objectifs.lire_mois(p['month'])
            if mois is None:
                raise Refus('Mois illisible (AAAA-MM).', 'mois_illisible')
            qs = qs.filter(month=mois)
        return qs

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(objectifs.lignes(list(page)))

    def create(self, request, *args, **kwargs):
        d = request.data
        if bool(d.get('partner')) == bool(d.get('agent')):
            raise Refus('Un objectif vise un partenaire OU un agent.', 'sujet_requis')
        partenaire = agent = None
        if d.get('partner'):
            partenaire = Partner.objects.select_related('user').filter(pk=_uuid_ou_none(d['partner'])).first()
            if partenaire is None:
                raise Refus('Partenaire introuvable.', 'introuvable', statut=404)
        else:
            agent = FieldAgent.objects.select_related('user').filter(pk=_uuid_ou_none(d['agent'])).first()
            if agent is None:
                raise Refus('Agent introuvable.', 'introuvable', statut=404)
        objectif = objectifs.fixer_objectif(
            partenaire=partenaire, agent=agent, mois=d.get('month'), inscrites=d.get('shops_registered', 0),
            payantes=d.get('shops_paying', 0), par=request.user, role=Role.ADMIN, request=request,
        )
        return Response(objectifs.lignes([objectif])[0], status=status.HTTP_201_CREATED)
