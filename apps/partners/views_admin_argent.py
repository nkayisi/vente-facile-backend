"""
L'administration de l'argent du parrainage : `/api/v1/partners/admin/…`.

Rattachements (avec aperçu et correction), commissions, soldes, versements,
relevés et anomalies. Mêmes gardes que `views_admin.py`, et le même contrat :
toute action déclarée, aucune suppression routée.

⚠ L'ARGENT SE LIT PAR DEVISE. Aucune vue ne somme deux devises : `soldes` rend
une ligne par (créancier, devise).
"""
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.api_mixins import ExportableListMixin
from apps.organizations.models import Organization, OrganizationMembership

from . import attributions, demandes, documents, versements
from .journal import Acte, Role, consigner
from .lectures import RELATIONS_ORIGINE, avec_abonnement, avec_niveau_d_usage, tableau_des_soldes
from .models import (
    Anomaly, Attribution, CommissionLine, FieldAgent, MonthlyStatement, Partner, Payout, PayoutRequest,
)
from .refus import Refus
from .tri import FILTRES
from .serializers_argent import (
    AnomalySerializer,
    AttacherSerializer,
    AttributionSerializer,
    CommissionSerializer,
    CorrigerSerializer,
    PayoutCreateSerializer,
    PayoutSerializer,
    ReglerDemandeSerializer,
    ResoudreSerializer,
    StatementSerializer,
)
from .views_admin import GARDES, GERER, SANS_SUPPRESSION, VOIR, _q, par_code

VERSER = 'partner_payouts.create'
EXPORTER = 'exports.run'


def _uuid_ou_none(brut):
    import uuid

    try:
        return uuid.UUID(str(brut)) if brut else None
    except (ValueError, TypeError):
        raise Refus('Identifiant illisible.', 'identifiant_illisible') from None


def _titulaires(donnees):
    partenaire = agent = None
    if donnees.get('partner'):
        partenaire = Partner.objects.filter(pk=donnees['partner']).first()
        if partenaire is None:
            raise Refus('Partenaire introuvable.', 'introuvable', statut=404)
    if donnees.get('agent'):
        agent = FieldAgent.objects.select_related('partner').filter(pk=donnees['agent']).first()
        if agent is None:
            raise Refus('Agent introuvable.', 'introuvable', statut=404)
    return partenaire, agent


def _mois(brut):
    """« 2026-11 » → le 1er novembre 2026."""
    from datetime import date

    try:
        annee, mois = (int(x) for x in str(brut).split('-')[:2])
        return date(annee, mois, 1)
    except (ValueError, TypeError):
        raise Refus('Mois illisible : attendu AAAA-MM.', 'mois_illisible') from None


class AdminAttributionViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = AttributionSerializer
    action_permissions = {
        'list': VOIR,
        'retrieve': VOIR,
        'apercu': GERER,
        'create': GERER,
        'corriger': GERER,
    }
    filter_backends = FILTRES
    tris = {
        'depuis': ('valid_from',),
        'nom': ('organization__name',),
        'jours_actifs': ('jours_actifs_30j',),
        'derniere_vente': ('derniere_vente',),
    }
    tri_defaut = ('-valid_from',)

    def get_queryset(self):
        qs = Attribution.objects.select_related(
            'organization', 'partner__user', 'agent__user', 'code',
        ).order_by('-valid_from')
        p = self.request.query_params
        if p.get('partner'):
            qs = qs.filter(Q(partner_id=_uuid_ou_none(p['partner'])))
        if p.get('agent'):
            qs = qs.filter(agent_id=_uuid_ou_none(p['agent']))
        if p.get('organization'):
            qs = qs.filter(organization_id=_uuid_ou_none(p['organization']))
        if p.get('open') in ('true', '1'):
            qs = qs.filter(valid_to__isnull=True)
        if _q(self.request):
            qs = qs.filter(Q(organization__name__icontains=_q(self.request)) | par_code(_q(self.request), 'code__'))
        if p.get('source'):
            qs = qs.filter(source=p['source'])
        qs = avec_abonnement(avec_niveau_d_usage(qs))
        if p.get('statut') == 'aucun':
            qs = qs.filter(abonnement_statut__isnull=True)
        elif p.get('statut'):
            qs = qs.filter(abonnement_statut=p['statut'])
        return qs

    def _lire(self, request):
        corps = AttacherSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        donnees = corps.validated_data
        organisation = Organization.objects.filter(pk=donnees['organization']).first()
        if organisation is None:
            raise Refus('Établissement introuvable.', 'introuvable', statut=404)
        partenaire, agent = _titulaires(donnees)
        return donnees, organisation, partenaire, agent

    @action(detail=False, methods=['post'])
    def apercu(self, request):
        """Ce que rapporteraient les paiements passés, SANS rien écrire."""
        donnees, organisation, partenaire, agent = self._lire(request)
        lignes = attributions.apercu_du_rattachement(
            organization=organisation, partenaire=partenaire, agent=agent, depuis=donnees['since'],
        )
        return Response({'payments': lignes})

    def create(self, request, *args, **kwargs):
        donnees, organisation, partenaire, agent = self._lire(request)
        attribution = attributions.rattacher_par_l_admin(
            organization=organisation, partenaire=partenaire, agent=agent, depuis=donnees['since'],
            motif=donnees['reason'], par=request.user, request=request,
        )
        return Response(self._une(attribution.pk), status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def corriger(self, request, pk=None):
        attribution = self.get_object()
        corps = CorrigerSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        donnees = corps.validated_data
        partenaire, agent = _titulaires(donnees)
        resultat = attributions.corriger_par_l_admin(
            attribution, partenaire=partenaire, agent=agent,
            a_partir_de=donnees.get('effective_from'), motif=donnees['reason'],
            par=request.user, request=request,
        )
        return Response(self._une(resultat.pk))

    def _une(self, pk):
        return AttributionSerializer(self.get_queryset().get(pk=pk)).data


class AdminEtablissementsLibresViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les établissements qu'on peut rattacher : sans rattachement ouvert, et
    dont le propriétaire n'est pas un compte du réseau.

    ``?inclure_rattaches=true`` garde aussi ceux qui ont un titulaire : c'est la
    liste où l'on choisit l'ACHETEUR d'une vente de matériel, qui peut être la
    boutique de n'importe qui (le vendeur touche, pas le titulaire).
    """

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    action_permissions = {'list': VOIR}
    filter_backends = FILTRES
    tris = {'nom': ('name',), 'cree': ('created_at',)}
    tri_defaut = ('name',)

    def get_queryset(self):
        ouvert = Attribution.objects.filter(organization_id=OuterRef('pk'), valid_to__isnull=True)
        reseau = OrganizationMembership.objects.filter(
            organization_id=OuterRef('pk'), role=OrganizationMembership.Role.OWNER,
        ).filter(Q(user__partner_profile__isnull=False) | Q(user__field_agent_profile__isnull=False))
        qs = Organization.objects.filter(is_deleted=False).exclude(Exists(reseau))
        if self.request.query_params.get('inclure_rattaches') != 'true':
            qs = qs.exclude(Exists(ouvert))
        if _q(self.request):
            terme = _q(self.request)
            qs = qs.filter(Q(name__icontains=terme) | Q(phone__icontains=terme) | Q(email__icontains=terme))
        return qs.order_by('name')

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        lignes = [
            {'id': str(o.pk), 'name': o.name, 'city': o.city or '', 'phone': o.phone or '', 'created_at': o.created_at}
            for o in (page if page is not None else self.get_queryset()[:50])
        ]
        return self.get_paginated_response(lignes) if page is not None else Response(lignes)


class AdminCommissionViewSet(ExportableListMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = CommissionSerializer
    export_basename = 'commissions-parrainage'
    action_permissions = {'list': VOIR, 'export': EXPORTER}
    filter_backends = FILTRES
    tris = {'cree': ('created_at',), 'mois': ('month', 'created_at'), 'montant': ('amount',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        qs = CommissionLine.objects.select_related(
            'creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user', *RELATIONS_ORIGINE,
        ).order_by('-created_at')
        p = self.request.query_params
        if p.get('partner'):
            pid = _uuid_ou_none(p['partner'])
            qs = qs.filter(Q(creditor_partner_id=pid) | Q(debtor_partner_id=pid))
        if p.get('agent'):
            qs = qs.filter(creditor_agent_id=_uuid_ou_none(p['agent']))
        if p.get('month'):
            qs = qs.filter(month=_mois(p['month']))
        if p.get('currency'):
            qs = qs.filter(currency=p['currency'].upper())
        if p.get('kind'):
            qs = qs.filter(kind=p['kind'])
        if p.get('origin') in dict(CommissionLine.Origin.choices):
            qs = qs.filter(origin=p['origin'])
        if p.get('organization'):
            # La boutique rattachée d'un abonnement, ou l'acheteur d'un appareil.
            oid = _uuid_ou_none(p['organization'])
            qs = qs.filter(
                Q(evaluation__attribution__organization_id=oid) | Q(equipment_sale__buyer_organization_id=oid)
            )
        return qs

    def build_export_spec(self, request, queryset):
        return documents.commissions(request, queryset)


class AdminSoldesView(APIView):
    """Ce qui reste dû, par créancier et par devise. Jamais deux devises sommées."""

    permission_classes = GARDES
    action_permissions = {'get': VOIR}

    def get(self, request):
        p = request.query_params
        lignes = CommissionLine.objects.all()
        payes = Payout.objects.filter(cancelled_at__isnull=True)
        if p.get('partner'):
            pid = _uuid_ou_none(p['partner'])
            lignes = lignes.filter(Q(creditor_partner_id=pid) | Q(creditor_agent__partner_id=pid))
            payes = payes.filter(Q(creditor_partner_id=pid) | Q(creditor_agent__partner_id=pid))
        if p.get('agent'):
            aid = _uuid_ou_none(p['agent'])
            lignes = lignes.filter(creditor_agent_id=aid)
            payes = payes.filter(creditor_agent_id=aid)
        tableau = tableau_des_soldes(lignes, payes)
        partenaires = {
            str(x.pk): x for x in Partner.objects.select_related('user').filter(
                pk__in=[i for (g, i) in tableau if g == 'partner'],
            )
        }
        agents = {
            str(x.pk): x for x in FieldAgent.objects.select_related('user', 'partner__user').filter(
                pk__in=[i for (g, i) in tableau if g == 'agent'],
            )
        }
        rangees = []
        for (genre, ident), soldes in tableau.items():
            titulaire = partenaires.get(ident) if genre == 'partner' else agents.get(ident)
            if titulaire is None:
                continue
            debiteur = titulaire.partner if genre == 'agent' and titulaire.partner_id else None
            rangees.append({
                'creditor': {'type': genre, 'id': ident, 'name': str(titulaire)},
                'debtor': {'id': str(debiteur.pk), 'name': str(debiteur), 'is_open': debiteur.closed_at is None}
                if debiteur else None,
                'balances': soldes,
            })
        rangees.sort(key=lambda r: r['creditor']['name'].lower())
        return Response(rangees)


class AdminPayoutViewSet(ExportableListMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = PayoutSerializer
    export_basename = 'versements-parrainage'
    action_permissions = {'list': VOIR, 'create': VERSER, 'annuler': VERSER, 'export': EXPORTER}
    filter_backends = FILTRES
    tris = {'date': ('paid_on', 'created_at'), 'montant': ('amount',)}
    tri_defaut = ('-paid_on', '-created_at')

    def get_queryset(self):
        qs = Payout.objects.select_related(
            'creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user', 'recorded_by',
        )
        p = self.request.query_params
        if p.get('partner'):
            pid = _uuid_ou_none(p['partner'])
            qs = qs.filter(Q(creditor_partner_id=pid) | Q(debtor_partner_id=pid))
        if p.get('agent'):
            qs = qs.filter(creditor_agent_id=_uuid_ou_none(p['agent']))
        if p.get('month'):
            qs = qs.filter(month=_mois(p['month']))
        if p.get('currency'):
            qs = qs.filter(currency=p['currency'].upper())
        if p.get('etat') == 'annule':
            qs = qs.filter(cancelled_at__isnull=False)
        elif p.get('etat') == 'actif':
            qs = qs.filter(cancelled_at__isnull=True)
        return qs

    def create(self, request, *args, **kwargs):
        corps = PayoutCreateSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = corps.validated_data
        partenaire, agent = _titulaires(d)
        versement = versements.enregistrer_versement(
            partenaire=partenaire, agent=agent, montant=d['amount'], devise=d['currency'],
            paye_le=d['paid_on'], moyen=d.get('method', ''), reference=d.get('reference', ''),
            note=d.get('note', ''), par=request.user, role=Role.ADMIN, request=request,
        )
        return Response(PayoutSerializer(versement).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def annuler(self, request, pk=None):
        from .serializers_admin import MotifSerializer

        motif = MotifSerializer(data=request.data)
        motif.is_valid(raise_exception=True)
        versement = versements.annuler_versement(
            self.get_object(), motif=motif.validated_data['reason'], par=request.user,
            role=Role.ADMIN, request=request,
        )
        return Response(PayoutSerializer(versement).data)

    def build_export_spec(self, request, queryset):
        return documents.versements(request, queryset)


class AdminDemandeVersementViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les demandes de versement que l'administration règle.

    Par défaut, SA file : les demandes faites à la plateforme (partenaires, agents
    directs) et celles des agents d'un partenaire FERMÉ. `?tout=1` montre aussi
    celles qu'un partenaire actif doit régler, en lecture : c'est à lui de répondre.
    Filtres : `statut`, `partner` (créancier ou débiteur), `agent`, `currency`.
    """

    permission_classes = GARDES
    http_method_names = ['get', 'post', 'head', 'options']
    action_permissions = {'list': VOIR, 'regler': VERSER, 'refuser': VERSER}
    filter_backends = FILTRES
    tris = demandes.TRIS
    tri_defaut = demandes.TRI_DEFAUT

    def get_queryset(self):
        qs = PayoutRequest.objects.select_related(
            'creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user',
        )
        if self.action != 'list':
            return qs
        p = self.request.query_params
        if p.get('tout') not in ('1', 'true'):
            qs = qs.filter(Q(debtor_partner__isnull=True) | Q(debtor_partner__closed_at__isnull=False))
        if p.get('statut'):
            if p['statut'] not in PayoutRequest.Status.values:
                raise Refus('Statut inconnu.', 'statut_inconnu')
            qs = qs.filter(status=p['statut'])
        if p.get('partner'):
            pid = _uuid_ou_none(p['partner'])
            qs = qs.filter(Q(creditor_partner_id=pid) | Q(debtor_partner_id=pid))
        if p.get('agent'):
            qs = qs.filter(creditor_agent_id=_uuid_ou_none(p['agent']))
        if p.get('currency'):
            qs = qs.filter(currency=p['currency'].upper())
        return qs

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(demandes.lignes(page))

    @action(detail=True, methods=['post'])
    def regler(self, request, pk=None):
        corps = ReglerDemandeSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = corps.validated_data
        demande = demandes.regler(
            self.get_object(), par=request.user, role=Role.ADMIN, paye_le=d['paid_on'],
            montant=d.get('amount'), moyen=d.get('method', ''), reference=d.get('reference', ''),
            note=d.get('note', ''), request=request,
        )
        return Response(demandes.lignes([demande])[0])

    @action(detail=True, methods=['post'])
    def refuser(self, request, pk=None):
        demande = demandes.refuser(
            self.get_object(), motif=request.data.get('reason', ''), par=request.user, role=Role.ADMIN,
            request=request,
        )
        return Response(demandes.lignes([demande])[0])


class AdminStatementViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = StatementSerializer
    action_permissions = {'list': VOIR}
    filter_backends = FILTRES
    tris = {'mois': ('month',), 'cloture': ('closed_at',)}
    tri_defaut = ('-month',)

    def get_queryset(self):
        qs = MonthlyStatement.objects.select_related('creditor_partner__user', 'creditor_agent__user')
        p = self.request.query_params
        if p.get('partner'):
            qs = qs.filter(creditor_partner_id=_uuid_ou_none(p['partner']))
        if p.get('agent'):
            qs = qs.filter(creditor_agent_id=_uuid_ou_none(p['agent']))
        if p.get('month'):
            qs = qs.filter(month=_mois(p['month']))
        return qs


class AdminAnomalyViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = AnomalySerializer
    action_permissions = {'list': VOIR, 'resoudre': GERER}
    filter_backends = FILTRES
    tris = {'cree': ('created_at',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        qs = Anomaly.objects.all()
        if self.request.query_params.get('all') not in ('true', '1'):
            qs = qs.filter(resolved_at__isnull=True)
        return qs

    @action(detail=True, methods=['post'])
    def resoudre(self, request, pk=None):
        anomalie = self.get_object()
        if anomalie.resolved_at is not None:
            raise Refus('Cette anomalie est déjà résolue.', 'deja_resolue')
        corps = ResoudreSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        anomalie.resolved_at = timezone.now()
        anomalie.resolved_by = request.user
        anomalie.note = corps.validated_data['note']
        anomalie.save(update_fields=['resolved_at', 'resolved_by', 'note', 'updated_at'])
        consigner(
            acteur=request.user, role=Role.ADMIN, action=Acte.ANOMALIE_RESOLUE, cible_type='anomaly',
            cible=anomalie, apres={'note': anomalie.note}, request=request,
        )
        return Response(AnomalySerializer(anomalie).data)
