"""
Les vues de l'administration du parrainage : `/api/v1/partners/admin/…`.

┌──────────────────────────────────────────────────────────────────────────────┐
│ MÊMES GARDES QUE L'ADMINISTRATION DE LA PLATEFORME, MONTÉES ICI.             │
│                                                                              │
│ Le module garde ses propres routes (l'isolation l'exige) mais emprunte les   │
│ gardes de `apps.platform_admin` : `IsPlatformAdmin` et `HasPlatformPermission`│
│ avec sa table `action_permissions`. Une action non déclarée est refusée ;    │
│ `tests/test_contrat_permissions.py` exige qu'aucune ne le soit. Aucune       │
│ suppression n'est routée : un partenaire se ferme, un agent se désactive.    │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from datetime import date, timedelta

from django.db.models import Count, DateField, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.http import FileResponse, Http404
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.platform_admin.permissions import HasPlatformPermission, IsPlatformAdmin

from . import services
from .codes import cle
from .journal import Acte, Role, consigner
from .models import AgentTerms, Attribution, FieldAgent, JournalEntry, Partner, PartnersSettings, PartnerTerms
from .permissions import ModuleActif
from .refus import Refus
from .tri import FILTRES
from .serializers_admin import (
    AgentBrefSerializer,
    AgentCreateSerializer,
    AgentDetailSerializer,
    AgentUpdateSerializer,
    CodeSerializer,
    ConditionsSerializer,
    JournalSerializer,
    MotifSerializer,
    PartnerCreateSerializer,
    PartnerDetailSerializer,
    PartnerListSerializer,
    PartnerUpdateSerializer,
    ReglagesSerializer,
)

#: ⚠ `ModuleActif` EN TÊTE : module éteint, la route n'existe pour personne,
#: administrateurs compris (404, jamais 401 ni 403).
GARDES = [ModuleActif, IsAuthenticated, IsPlatformAdmin, HasPlatformPermission]
SANS_SUPPRESSION = ['get', 'post', 'patch', 'head', 'options']

VOIR = 'partners.view'
GERER = 'partners.manage'

#: Une pièce d'identité : un PDF ou une image, 5 Mo au plus.
TYPES_PIECE = {'application/pdf', 'image/jpeg', 'image/png'}
TAILLE_PIECE = 5 * 1024 * 1024


def _taux_demandes(donnees):
    """Les taux que la demande NOMME : une clé absente garde le taux en vigueur."""
    return {c: donnees[c] for c in ('rate', 'equipment_rate') if c in donnees}


def _q(request):
    return (request.query_params.get('q') or '').strip()


def _boutiques_ouvertes(champ):
    """Le nombre d'établissements rattachés en ce moment, en sous-requête."""
    return (
        Attribution.objects.filter(**{champ: OuterRef('pk')}, valid_to__isnull=True)
        .order_by().values(champ).annotate(n=Count('pk')).values('n')
    )


def par_code(terme, prefixe='codes__'):
    """Un code se cherche par sa forme affichée ET par sa clé.

    La forme affichée ignore déjà la casse (``icontains``) ; la clé rattrape ce
    qu'on tape autrement : « awa-2026 » (séparateur), « J0HN » pour « JOHN »
    (O tapé 0). Une recherche sur le seul affichage ne les trouvait pas.
    """
    filtre = Q(**{f'{prefixe}code__icontains': terme})
    cle_cherchee = cle(terme)
    if cle_cherchee:
        filtre |= Q(**{f'{prefixe}key__contains': cle_cherchee})
    return filtre


class AdminPartnerViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
    mixins.UpdateModelMixin, viewsets.GenericViewSet,
):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    action_permissions = {
        'list': VOIR,
        'retrieve': VOIR,
        'piece': VOIR,
        'create': GERER,
        'partial_update': GERER,
        'conditions': GERER,
        'fermer': GERER,
        'rouvrir': GERER,
        'code': GERER,
        'deposer_piece': GERER,
    }
    filter_backends = FILTRES
    tris = {
        'nom': ('user__last_name', 'user__first_name'),
        'cree': ('created_at',),
        'agents': ('agents_count',),
        'boutiques': ('boutiques_count',),
        # Un contrat sans fin est « le plus lointain » : dernier quand on trie par la
        # fin la plus proche, premier dans l'autre sens. Laissé nul, il serait
        # toujours en fin de liste, dans un sens comme dans l'autre.
        'fin_contrat': ('fin_contrat_tri',),
    }
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        qs = services.precharger_codes_et_conditions(Partner.objects.select_related('user'), PartnerTerms).annotate(
            agents_count=Count('agents', distinct=True),
            # En sous-requête et non en `Count` : deux jointures multiplieraient les lignes.
            boutiques_count=Coalesce(Subquery(_boutiques_ouvertes('partner')), Value(0)),
            fin_contrat=Subquery(
                PartnerTerms.objects.filter(partner=OuterRef('pk')).order_by('-valid_from').values('contract_end')[:1],
            ),
        ).annotate(
            fin_contrat_tri=Coalesce('fin_contrat', Value(date.max), output_field=DateField()),
        )
        if self.action == 'retrieve':
            qs = qs.prefetch_related('closures', Prefetch('agents', queryset=services.precharger_codes_et_conditions(
                FieldAgent.objects.select_related('user', 'partner__user'), AgentTerms,
            )))
        terme = _q(self.request)
        if terme:
            qs = qs.filter(
                Q(user__first_name__icontains=terme) | Q(user__last_name__icontains=terme)
                | Q(user__email__icontains=terme) | Q(zone__icontains=terme)
                | (Q(codes__retired_at__isnull=True) & par_code(terme))
            ).distinct()
        etat = self.request.query_params.get('etat')
        if etat == 'ferme':
            qs = qs.filter(closed_at__isnull=False)
        elif etat == 'ouvert':
            qs = qs.filter(closed_at__isnull=True)
        contrat = self.request.query_params.get('contrat')
        aujourdhui = timezone.localdate()
        if contrat == 'actif':
            # ⚠ Un contrat sans fin est en cours : `fin >= aujourd'hui` seul l'écarterait.
            qs = qs.filter(Q(fin_contrat__isnull=True) | Q(fin_contrat__gte=aujourdhui))
        elif contrat == 'sans_fin':
            qs = qs.filter(fin_contrat__isnull=True)
        elif contrat == 'echu':
            qs = qs.filter(fin_contrat__lt=aujourdhui)
        elif contrat == 'bientot':
            qs = qs.filter(fin_contrat__gte=aujourdhui, fin_contrat__lte=aujourdhui + timedelta(days=30))
        return qs.order_by('-created_at')

    def get_serializer_class(self):
        return PartnerDetailSerializer if self.action == 'retrieve' else PartnerListSerializer

    def _detail(self, partenaire, **extra):
        partenaire = self.get_queryset().get(pk=partenaire.pk) if self.action != 'list' else partenaire
        donnees = PartnerDetailSerializer(partenaire, context={'request': self.request}).data
        donnees.update(extra)
        return donnees

    def create(self, request, *args, **kwargs):
        s = PartnerCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        partenaire, mot = services.creer_partenaire(
            par=request.user, request=request, email=d['email'], first_name=d['first_name'],
            last_name=d['last_name'], phone=d['phone'], zone=d['zone'], id_number=d['id_number'],
            rate=d['rate'], equipment_rate=d['equipment_rate'],
            contract_start=d['contract_start'], contract_end=d['contract_end'],
            code=d['code'], versement=s.versement(),
        )
        self.action = 'retrieve'
        # ⚠ Le mot de passe provisoire n'est rendu QU'ICI, une fois.
        return Response(self._detail(partenaire, temporary_password=mot), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        partenaire = self.get_object()
        s = PartnerUpdateSerializer(partenaire, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        donnees = dict(s.validated_data)
        services.modifier_partenaire(partenaire, donnees, par=request.user, request=request)
        self.action = 'retrieve'
        return Response(self._detail(partenaire))

    @action(detail=True, methods=['post'])
    def conditions(self, request, pk=None):
        partenaire = self.get_object()
        s = ConditionsSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.nouvelles_conditions_partenaire(
            partenaire, **_taux_demandes(s.validated_data),
            contract_start=s.validated_data['contract_start'],
            contract_end=s.validated_data['contract_end'],
            motif=s.validated_data['reason'], par=request.user, request=request,
        )
        self.action = 'retrieve'
        return Response(self._detail(partenaire))

    @action(detail=True, methods=['post'])
    def fermer(self, request, pk=None):
        partenaire = self.get_object()
        s = MotifSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.fermer_partenaire(partenaire, motif=s.validated_data['reason'], par=request.user, request=request)
        self.action = 'retrieve'
        return Response(self._detail(partenaire))

    @action(detail=True, methods=['post'])
    def rouvrir(self, request, pk=None):
        partenaire = self.get_object()
        s = MotifSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.rouvrir_partenaire(partenaire, motif=s.validated_data['reason'], par=request.user, request=request)
        self.action = 'retrieve'
        return Response(self._detail(partenaire))

    @action(detail=True, methods=['post'])
    def code(self, request, pk=None):
        partenaire = self.get_object()
        s = CodeSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.poser_code(
            partenaire=partenaire, saisie=s.validated_data['code'], par=request.user,
            role=Role.ADMIN, request=request,
        )
        self.action = 'retrieve'
        return Response(self._detail(partenaire))

    @action(detail=True, methods=['get'])
    def piece(self, request, pk=None):
        """La pièce d'identité. Chaque consultation est journalisée."""
        partenaire = self.get_object()
        if not partenaire.id_document:
            raise Http404
        consigner(
            acteur=request.user, role=Role.ADMIN, action=Acte.PIECE_CONSULTEE,
            cible_type='partner', cible=partenaire, request=request,
        )
        return FileResponse(partenaire.id_document.open('rb'), as_attachment=False)

    @action(detail=True, methods=['post'], url_path='deposer-piece')
    def deposer_piece(self, request, pk=None):
        partenaire = self.get_object()
        fichier = request.FILES.get('document')
        if fichier is None:
            raise Refus('Joignez le document (PDF, JPEG ou PNG).', 'piece_absente')
        if fichier.content_type not in TYPES_PIECE:
            raise Refus('Le document doit être un PDF, un JPEG ou un PNG.', 'piece_format')
        if fichier.size > TAILLE_PIECE:
            raise Refus('Le document dépasse 5 Mo.', 'piece_taille')
        ancien = partenaire.id_document.name if partenaire.id_document else None
        partenaire.id_document.save(fichier.name, fichier, save=False)
        partenaire.save(update_fields=['id_document', 'updated_at'])
        if ancien:
            partenaire.id_document.storage.delete(ancien)
        consigner(
            acteur=request.user, role=Role.ADMIN, action=Acte.PIECE_DEPOSEE,
            cible_type='partner', cible=partenaire, request=request,
        )
        self.action = 'retrieve'
        return Response(self._detail(partenaire))


class AdminAgentViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
    mixins.UpdateModelMixin, viewsets.GenericViewSet,
):
    """Tous les agents (lecture) ; les agents DIRECTS de la plateforme (gestion).

    ⚠ La fiche et le taux d'un agent de partenaire restent l'affaire de son
    partenaire : l'administration ne peut que le DÉSACTIVER (fraude).
    """

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    action_permissions = {
        'list': VOIR,
        'retrieve': VOIR,
        'create': GERER,
        'partial_update': GERER,
        'conditions': GERER,
        'code': GERER,
        'desactiver': GERER,
    }

    filter_backends = FILTRES
    tris = {
        'nom': ('user__last_name', 'user__first_name'),
        'cree': ('created_at',),
        'partenaire': ('partner__user__last_name', 'user__last_name'),
        'boutiques': ('boutiques_count',),
    }
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        qs = services.precharger_codes_et_conditions(
            FieldAgent.objects.select_related('user', 'partner__user'), AgentTerms,
        ).annotate(boutiques_count=Coalesce(Subquery(_boutiques_ouvertes('agent')), Value(0)))
        partenaire = self.request.query_params.get('partenaire')
        if partenaire:
            qs = qs.filter(partner_id=partenaire)
        genre = self.request.query_params.get('type')
        if genre == 'direct':
            qs = qs.filter(partner__isnull=True)
        elif genre == 'partenaire':
            qs = qs.filter(partner__isnull=False)
        etat = self.request.query_params.get('etat')
        if etat == 'actif':
            qs = qs.filter(deactivated_at__isnull=True, suspended_with_partner=False)
        elif etat == 'inactif':
            qs = qs.filter(Q(deactivated_at__isnull=False) | Q(suspended_with_partner=True))
        terme = _q(self.request)
        if terme:
            qs = qs.filter(
                Q(user__first_name__icontains=terme) | Q(user__last_name__icontains=terme)
                | Q(user__email__icontains=terme) | Q(zone__icontains=terme)
                | (Q(codes__retired_at__isnull=True) & par_code(terme))
            ).distinct()
        return qs.order_by('-created_at')

    def get_serializer_class(self):
        return AgentDetailSerializer if self.action == 'retrieve' else AgentBrefSerializer

    def _detail(self, agent, **extra):
        donnees = AgentDetailSerializer(
            FieldAgent.objects.select_related('user', 'partner__user').get(pk=agent.pk),
        ).data
        donnees.update(extra)
        return donnees

    def _direct(self, agent):
        if not agent.is_direct:
            raise Refus(
                "La fiche et le taux d'un agent de partenaire restent à ce partenaire. "
                "L'administration peut seulement le désactiver.",
                'agent_du_partenaire', statut=status.HTTP_403_FORBIDDEN,
            )
        return agent

    def create(self, request, *args, **kwargs):
        s = AgentCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        agent, mot = services.creer_agent(
            partenaire=None, par=request.user, role=Role.ADMIN, request=request,
            email=d['email'], first_name=d['first_name'], last_name=d['last_name'],
            phone=d['phone'], zone=d['zone'], rate=d['rate'], equipment_rate=d['equipment_rate'],
            contract_start=d['contract_start'], contract_end=d['contract_end'],
            code=d['code'], versement=s.versement(),
        )
        return Response(self._detail(agent, temporary_password=mot), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        agent = self._direct(self.get_object())
        s = AgentUpdateSerializer(agent, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        services.modifier_agent(agent, dict(s.validated_data), par=request.user, role=Role.ADMIN, request=request)
        return Response(self._detail(agent))

    @action(detail=True, methods=['post'])
    def conditions(self, request, pk=None):
        agent = self._direct(self.get_object())
        s = ConditionsSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.nouvelles_conditions_agent(
            agent, **_taux_demandes(s.validated_data), contract_start=s.validated_data['contract_start'],
            contract_end=s.validated_data['contract_end'], motif=s.validated_data['reason'],
            par=request.user, role=Role.ADMIN, request=request,
        )
        return Response(self._detail(agent))

    @action(detail=True, methods=['post'])
    def code(self, request, pk=None):
        agent = self._direct(self.get_object())
        s = CodeSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.poser_code(agent=agent, saisie=s.validated_data['code'], par=request.user, role=Role.ADMIN, request=request)
        return Response(self._detail(agent))

    @action(detail=True, methods=['post'])
    def desactiver(self, request, pk=None):
        agent = self.get_object()
        s = MotifSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        services.desactiver_agent(agent, motif=s.validated_data['reason'], par=request.user, role=Role.ADMIN, request=request)
        return Response(self._detail(agent))


class AdminReglagesView(APIView):
    """`GET|PATCH /partners/admin/reglages/` : l'ouverture des nouveaux parrainages."""

    permission_classes = GARDES
    action_permissions = {'get': VOIR, 'patch': GERER}

    def get(self, request):
        return Response(ReglagesSerializer(PartnersSettings.courants()).data)

    def patch(self, request):
        s = ReglagesSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        reglages = services.modifier_reglages(
            new_referrals_open=s.validated_data['new_referrals_open'], par=request.user, request=request,
        )
        return Response(ReglagesSerializer(reglages).data)


class AdminJournalViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = ['get', 'head', 'options']
    action_permissions = {'list': VOIR}
    serializer_class = JournalSerializer
    filter_backends = FILTRES
    tris = {'cree': ('created_at',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        qs = JournalEntry.objects.all()
        for parametre, champ in (('target_type', 'target_type'), ('target_id', 'target_id'), ('action', 'action')):
            valeur = self.request.query_params.get(parametre)
            if valeur:
                qs = qs.filter(**{champ: valeur})
        return qs.order_by('-created_at')
