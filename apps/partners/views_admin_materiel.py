"""
L'administration du matériel : `/api/v1/partners/admin/materiel/…`.

Catalogue et prix, stock confié (remettre, reprendre, ajuster), ventes
(enregistrer, encaisser, annuler, lier l'acheteur). Mêmes gardes que
`views_admin.py`, et le même contrat : toute action déclarée, aucune suppression.

⚠ DROITS (décision du 2026-11-29) : le support LIT tout (``partners.view``) ;
le catalogue et le stock (``equipment.manage``), l'encaissement et l'annulation
(``equipment_sales.record``) sont au super-administrateur, qui peut les
accorder un par un à un compte du support.
"""
from django.db.models import Prefetch, Q, Sum
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.organizations.models import Organization

from . import catalogue, paiements_materiel, stock, ventes_materiel
from .journal import Role
from .models import (
    CommissionLine, EquipmentHolding, EquipmentItem, EquipmentPayment, EquipmentSale, EquipmentStockMovement,
)
from .refus import Refus
from .serializers_materiel import (
    AnnulerVenteSerializer,
    ApercuSerializer,
    ArticleCreateSerializer,
    ArticleSerializer,
    ArticleUpdateSerializer,
    DetentionSerializer,
    EncaisserSerializer,
    LierAcheteurSerializer,
    MouvementSerializer,
    MouvementStockSerializer,
    PrixSerializer,
    VenteAdminSerializer,
    VenteDetailSerializer,
    VenteSerializer,
)
from .tri import FILTRES
from .versements import en_devise
from .views_admin import GARDES, SANS_SUPPRESSION, VOIR, _q
from .views_admin_argent import _titulaires, _uuid_ou_none

MATERIEL = 'equipment.manage'
VENTES = 'equipment_sales.record'
#: Au plus tant de tentatives interrogées par « Vérifier le paiement ».
VERIFICATIONS_MAX = 5


def _article(pk) -> EquipmentItem:
    article = EquipmentItem.objects.filter(pk=_uuid_ou_none(pk)).first()
    if article is None:
        raise Refus('Article introuvable.', 'introuvable', statut=404)
    return article


def _avec_le_vendeur(qs):
    return qs.select_related(
        'seller_partner__user', 'seller_agent__user', 'seller_agent__partner__user', 'buyer_organization',
    )


def _filtrer_detenteur(qs, p, prefixe):
    """``?partner=`` (lui ET ses agents) et ``?agent=``."""
    if p.get('partner'):
        pid = _uuid_ou_none(p['partner'])
        qs = qs.filter(Q(**{f'{prefixe}_partner_id': pid}) | Q(**{f'{prefixe}_agent__partner_id': pid}))
    if p.get('agent'):
        qs = qs.filter(**{f'{prefixe}_agent_id': _uuid_ou_none(p['agent'])})
    return qs


class AdminArticleViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
    mixins.UpdateModelMixin, viewsets.GenericViewSet,
):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = ArticleSerializer
    action_permissions = {
        'list': VOIR, 'retrieve': VOIR, 'create': MATERIEL, 'partial_update': MATERIEL, 'prix': MATERIEL,
    }
    filter_backends = FILTRES
    tris = {'nom': ('name',), 'genre': ('kind', 'name'), 'cree': ('created_at',)}
    tri_defaut = ('name',)

    def get_queryset(self):
        qs = EquipmentItem.objects.prefetch_related('prices').annotate(
            confie=Sum('holdings__units'),
        )
        p = self.request.query_params
        if _q(self.request):
            qs = qs.filter(name__icontains=_q(self.request))
        if p.get('is_active') in ('true', 'false'):
            qs = qs.filter(is_active=p['is_active'] == 'true')
        if p.get('kind'):
            qs = qs.filter(kind=p['kind'])
        return qs

    def create(self, request, *args, **kwargs):
        s = ArticleCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        article = catalogue.creer_article(
            nom=d['name'], genre=d['kind'], description=d['description'],
            prix={'USD': d['price_usd'], 'CDF': d['price_cdf']}, par=request.user, request=request,
        )
        return Response(ArticleSerializer(self.get_queryset().get(pk=article.pk)).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        s = ArticleUpdateSerializer(data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        champs = {'name': 'nom', 'kind': 'genre', 'description': 'description', 'is_active': 'actif'}
        article = catalogue.modifier_article(
            self.get_object(), **{champs[c]: v for c, v in s.validated_data.items()},
            par=request.user, request=request,
        )
        return Response(ArticleSerializer(self.get_queryset().get(pk=article.pk)).data)

    @action(detail=True, methods=['post'])
    def prix(self, request, pk=None):
        s = PrixSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        catalogue.poser_prix(
            self.get_object(), devise=s.validated_data['currency'], montant=s.validated_data['amount'],
            par=request.user, request=request,
        )
        return Response(ArticleSerializer(self.get_queryset().get(pk=pk)).data)


class AdminStockViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Ce que détient chaque partenaire et chaque agent ; et les gestes du stock.

    ⚠ La liste montre aussi ce que détiennent des comptes FERMÉS ou désactivés
    (``?ferme=true``) : ce sont précisément les appareils à reprendre.
    """

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = DetentionSerializer
    action_permissions = {'list': VOIR, 'remettre': MATERIEL, 'reprendre': MATERIEL, 'ajuster': MATERIEL}
    filter_backends = FILTRES
    tris = {'article': ('item__name',), 'nombre': ('units', 'item__name'), 'maj': ('updated_at',)}
    tri_defaut = ('item__name',)

    def get_queryset(self):
        qs = EquipmentHolding.objects.filter(units__gt=0).select_related(
            'item', 'holder_partner__user', 'holder_agent__user', 'holder_agent__partner__user',
        ).prefetch_related('item__prices')
        p = self.request.query_params
        if p.get('partner') and p.get('seul') in ('true', '1'):
            # ⚠ Le partenaire SEUL, sans ses agents : seul ce qu'il détient lui-même
            # se vend en son nom (« Enregistrer une vente »).
            qs = qs.filter(holder_partner_id=_uuid_ou_none(p['partner']))
        else:
            qs = _filtrer_detenteur(qs, p, 'holder')
        if _q(self.request):
            qs = qs.filter(item__name__icontains=_q(self.request))
        if p.get('item'):
            qs = qs.filter(item_id=_uuid_ou_none(p['item']))
        if p.get('ferme') == 'true':
            qs = qs.filter(
                Q(holder_partner__closed_at__isnull=False)
                | Q(holder_agent__deactivated_at__isnull=False)
                | Q(holder_agent__suspended_with_partner=True)
            )
        return qs

    def _geste(self, request, fonction, **extra):
        s = MouvementStockSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        partenaire, agent = _titulaires(d)
        mouvement = fonction(
            _article(d['item']), partenaire=partenaire, agent=agent, unites=d['units'],
            motif=d['reason'], par=request.user, request=request, **extra,
        )
        return Response(MouvementSerializer(mouvement).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    def remettre(self, request):
        return self._geste(request, stock.remettre)

    @action(detail=False, methods=['post'])
    def reprendre(self, request):
        return self._geste(request, stock.reprendre)

    @action(detail=False, methods=['post'])
    def ajuster(self, request):
        return self._geste(request, stock.ajuster)


class AdminMouvementViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = MouvementSerializer
    action_permissions = {'list': VOIR}
    filter_backends = FILTRES
    tris = {'cree': ('created_at',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        qs = EquipmentStockMovement.objects.select_related(
            'item', 'holder_partner__user', 'holder_agent__user', 'holder_agent__partner__user', 'sale',
            'recorded_by',
        )
        p = self.request.query_params
        qs = _filtrer_detenteur(qs, p, 'holder')
        if p.get('item'):
            qs = qs.filter(item_id=_uuid_ou_none(p['item']))
        if p.get('kind'):
            qs = qs.filter(kind=p['kind'])
        return qs


class AdminVenteViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet,
):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = VenteSerializer
    action_permissions = {
        'list': VOIR, 'retrieve': VOIR, 'apercu': VOIR, 'create': VENTES, 'encaisser': VENTES,
        'annuler': VENTES, 'lier_acheteur': VENTES, 'verifier_paiement': VENTES,
    }
    filter_backends = FILTRES
    tris = {'vendue': ('sold_at',), 'total': ('currency', 'total'), 'numero': ('number',)}
    tri_defaut = ('-sold_at',)

    def get_queryset(self):
        qs = _avec_le_vendeur(EquipmentSale.objects.annotate(nombre_appareils=Sum('lines__units')))
        if self.action == 'retrieve':
            qs = qs.prefetch_related(
                'lines__item', 'payments',
                Prefetch('commission_lines', queryset=_commissions()),
            )
        p = self.request.query_params
        qs = _filtrer_detenteur(qs, p, 'seller')
        for cle, champ in (('status', 'status'), ('currency', 'currency'), ('channel', 'channel')):
            if p.get(cle):
                qs = qs.filter(**{champ: p[cle]})
        if p.get('organization'):
            qs = qs.filter(buyer_organization_id=_uuid_ou_none(p['organization']))
        if _q(self.request):
            terme = _q(self.request)
            qs = qs.filter(
                Q(number__icontains=terme) | Q(buyer_name__icontains=terme)
                | Q(buyer_organization__name__icontains=terme) | Q(buyer_phone__icontains=terme)
            )
        if p.get('non_reglees_depuis'):
            # Les ventes déclarées et non réglées depuis plus de N jours (Suivi).
            from datetime import timedelta

            from django.utils import timezone

            try:
                limite = timezone.now() - timedelta(days=int(p['non_reglees_depuis']))
            except (ValueError, OverflowError):
                # Un nombre de jours démesuré déborde `timedelta` : un refus nommé, pas un 500.
                raise Refus('Nombre de jours illisible.', 'nombre_illisible') from None
            qs = qs.filter(status=EquipmentSale.Status.AWAITING_PAYMENT, sold_at__lt=limite)
        return qs

    def retrieve(self, request, *args, **kwargs):
        return Response(VenteDetailSerializer(self.get_object()).data)

    def _detail(self, vente):
        qs = self.get_queryset().prefetch_related(
            'lines__item', 'payments', Prefetch('commission_lines', queryset=_commissions()),
        )
        return VenteDetailSerializer(qs.get(pk=vente.pk)).data

    def create(self, request, *args, **kwargs):
        """Enregistre d'un geste une vente faite hors de l'espace, dont l'argent est remis."""
        s = VenteAdminSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        partenaire, agent = _titulaires(d)
        vente = ventes_materiel.enregistrer(
            partenaire=partenaire, agent=agent, lignes=s.lignes(), devise=d['currency'],
            organisation_id=d.get('organization'), nom=d['buyer_name'], telephone=d['buyer_phone'],
            vendu_le=d.get('sold_on'), reference=d['reference'], note=d['note'], par=request.user,
            request=request,
        )
        return Response(self._detail(vente), status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    def apercu(self, request):
        """Ce que la vente rapporterait, avant de l'enregistrer. N'écrit rien."""
        s = ApercuSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        partenaire, agent = _titulaires(d)
        total, verdict = ventes_materiel.apercu(
            partenaire=partenaire, agent=agent, lignes=s.lignes(), devise=d['currency'], vendu_le=d.get('sold_on'),
        )
        # Les créanciers possibles d'une vente : le vendeur, et le partenaire de l'agent.
        noms = {}
        if partenaire is not None:
            noms[('partner', str(partenaire.pk))] = str(partenaire)
        if agent is not None:
            noms[('agent', str(agent.pk))] = str(agent)
            if agent.partner_id:
                noms[('partner', str(agent.partner_id))] = str(agent.partner)
        return Response({
            'currency': d['currency'],
            'total': en_devise(total, d['currency']),
            'outcome': verdict.issue,
            'lines': [
                {
                    'creditor': ligne.creancier[0], 'creditor_id': ligne.creancier[1],
                    'creditor_name': noms.get((ligne.creancier[0], str(ligne.creancier[1])), ''),
                    'debtor_id': ligne.debiteur, 'rate': str(ligne.taux),
                    'amount': en_devise(ligne.montant, d['currency']),
                }
                for ligne in verdict.lignes
            ],
        })

    @action(detail=True, methods=['post'])
    def encaisser(self, request, pk=None):
        s = EncaisserSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        vente = ventes_materiel.encaisser(
            self.get_object(), reference=s.validated_data['reference'], note=s.validated_data['note'],
            par=request.user, request=request,
        )
        return Response(self._detail(vente))

    @action(detail=True, methods=['post'])
    def annuler(self, request, pk=None):
        s = AnnulerVenteSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        vente = ventes_materiel.annuler(
            self.get_object(), motif=s.validated_data['reason'], par=request.user, role=Role.ADMIN,
            request=request,
        )
        return Response(self._detail(vente))

    @action(detail=True, methods=['post'], url_path='lier-acheteur')
    def lier_acheteur(self, request, pk=None):
        s = LierAcheteurSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        organisation = None
        if s.validated_data['organization']:
            organisation = Organization.objects.filter(pk=s.validated_data['organization']).first()
            if organisation is None:
                raise Refus('Établissement introuvable.', 'introuvable', statut=404)
        vente = ventes_materiel.lier_acheteur(self.get_object(), organisation=organisation, par=request.user,
                                              request=request)
        return Response(self._detail(vente))

    @action(detail=True, methods=['post'], url_path='verifier-paiement')
    def verifier_paiement(self, request, pk=None):
        """Interroger l'opérateur pour les tentatives de cette vente (en attente ou
        échouées) : la voie de secours quand ni le rappel ni la sonde n'ont tranché."""
        vente = self.get_object()
        # ⚠ Les plus récentes seulement : un appel de 8 s chacune, en série, dans une
        # requête HTTP (gunicorn coupe à 60 s). Les plus anciennes restent au
        # rapprochement périodique, qui les revoit à sa cadence.
        for paiement in EquipmentPayment.objects.filter(
            sale=vente, status__in=[EquipmentPayment.Status.PENDING, EquipmentPayment.Status.FAILED],
        ).select_related('sale').order_by('-created_at')[:VERIFICATIONS_MAX]:
            paiements_materiel.interroger(paiement, delai=paiements_materiel.DELAI_SONDE)
        return Response(self._detail(vente))


def _commissions():
    return CommissionLine.objects.select_related('creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user')
