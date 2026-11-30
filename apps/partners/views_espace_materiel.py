"""
Le matériel dans l'espace du réseau : `/api/v1/partners/espace/materiel/…`.

Le stock confié (le sien ; le partenaire, aussi celui de ses agents), les
transferts entre un partenaire et ses agents, les ventes (déclarer, annuler) et
le catalogue de ce qu'on peut vendre.

⚠ TOUT LE MATÉRIEL RESTE OUVERT APRÈS LA FIN DU CONTRAT
(``ecriture_apres_contrat``) : l'argent et les appareils doivent pouvoir
revenir. Une vente faite hors contrat ne rapporte rien, et c'est la règle qui
le dit, pas une porte fermée.
"""
from django.db.models import Prefetch, Q, Sum
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from . import paiements_materiel, stock, ventes_materiel
from .models import (
    CommissionLine, EquipmentHolding, EquipmentItem, EquipmentPayment, EquipmentSale, EquipmentStockMovement,
    FieldAgent,
)
from .permissions_espace import AGENT, PARTENAIRE, TOUS
from .refus import Refus
from .serializers_materiel import (
    AnnulerVenteSerializer,
    ArticleSerializer,
    DetentionSerializer,
    MouvementEspaceSerializer,
    PaiementSerializer,
    PayerSerializer,
    TransfertSerializer,
    VenteDemandeSerializer,
    VenteDetailSerializer,
    VenteSerializer,
    vente_espace,
)
from .tri import FILTRES
from .views_admin_argent import _uuid_ou_none
from .views_espace import GARDES, SANS_SUPPRESSION, SEUL_PARTENAIRE, _role


def _filtre_titulaire(membre, prefixe, *, avec_les_agents=True):
    """Le membre ; et pour un partenaire, aussi ses agents."""
    if membre.role == PARTENAIRE:
        q = Q(**{f'{prefixe}_partner': membre.partenaire})
        if avec_les_agents:
            q |= Q(**{f'{prefixe}_agent__partner': membre.partenaire})
        return q
    return Q(**{f'{prefixe}_agent': membre.agent})


def _son_agent(membre, brut) -> FieldAgent:
    agent = FieldAgent.objects.select_related('user', 'partner__user').filter(
        pk=_uuid_ou_none(brut), partner=membre.partenaire,
    ).first()
    if agent is None:
        raise Refus("Cet agent n'est pas l'un des vôtres.", 'agent_etranger', statut=404)
    return agent


def _vendeur(membre):
    return {'partenaire': membre.partenaire} if membre.role == PARTENAIRE else {'agent': membre.agent}


class CatalogueEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les articles que le membre détient, avec leurs prix : ce qu'il peut vendre."""

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = ArticleSerializer
    roles_par_action = {'list': TOUS}
    filter_backends = FILTRES
    tris = {'nom': ('name',)}
    tri_defaut = ('name',)

    def get_queryset(self):
        m = self.request.membre
        filtre = {'holdings__holder_partner': m.partenaire} if m.role == PARTENAIRE else {
            'holdings__holder_agent': m.agent,
        }
        qs = (
            EquipmentItem.objects.prefetch_related('prices')
            .filter(**filtre, holdings__units__gt=0)
            .annotate(confie=Sum('holdings__units'))
        )
        terme = (self.request.query_params.get('q') or '').strip()
        return qs.filter(name__icontains=terme) if terme else qs


class StockEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Ce que je détiens ; le partenaire lit aussi ce que détiennent ses agents
    (``?detenteur=agents`` ou ``?agent=<id>``) et le leur confie ou le reprend."""

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = DetentionSerializer
    roles_par_action = {'list': TOUS, 'transferer': SEUL_PARTENAIRE}
    ecriture_apres_contrat = ('transferer',)
    filter_backends = FILTRES
    tris = {'article': ('item__name',), 'nombre': ('units', 'item__name')}
    tri_defaut = ('item__name',)

    def get_queryset(self):
        m = self.request.membre
        p = self.request.query_params
        qs = EquipmentHolding.objects.filter(units__gt=0).select_related(
            'item', 'holder_partner__user', 'holder_agent__user', 'holder_agent__partner__user',
        ).prefetch_related('item__prices')
        terme = (p.get('q') or '').strip()
        if terme:
            # L'article, ou (pour le partenaire qui lit ses agents) l'agent qui le détient.
            qs = qs.filter(
                Q(item__name__icontains=terme)
                | Q(holder_agent__user__first_name__icontains=terme)
                | Q(holder_agent__user__last_name__icontains=terme)
            )
        if m.role == PARTENAIRE and p.get('agent'):
            return qs.filter(holder_agent=_son_agent(m, p['agent']))
        if m.role == PARTENAIRE and p.get('detenteur') == 'agents':
            return qs.filter(holder_agent__partner=m.partenaire)
        if m.role == PARTENAIRE:
            return qs.filter(holder_partner=m.partenaire)
        return qs.filter(holder_agent=m.agent)

    @action(detail=False, methods=['post'])
    def transferer(self, request):
        s = TransfertSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        m = request.membre
        article = EquipmentItem.objects.filter(pk=d['item']).first()
        if article is None:
            raise Refus('Article introuvable.', 'introuvable', statut=404)
        sortie, entree = stock.transferer(
            article, partenaire=m.partenaire, agent=_son_agent(m, d['agent']), unites=d['units'],
            sens=d['direction'], motif=d['reason'], par=request.user, request=request,
        )
        return Response(
            {'out': MouvementEspaceSerializer(sortie).data, 'in': MouvementEspaceSerializer(entree).data},
            status=status.HTTP_201_CREATED,
        )


class MouvementsEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = MouvementEspaceSerializer
    roles_par_action = {'list': TOUS}
    filter_backends = FILTRES
    tris = {'cree': ('created_at',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        m = self.request.membre
        qs = EquipmentStockMovement.objects.filter(_filtre_titulaire(m, 'holder')).select_related(
            'item', 'holder_partner__user', 'holder_agent__user', 'holder_agent__partner__user', 'sale',
            'recorded_by',
        )
        if m.role == PARTENAIRE and self.request.query_params.get('agent'):
            qs = qs.filter(holder_agent=_son_agent(m, self.request.query_params['agent']))
        return qs


class VentesEspaceViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet,
):
    """Mes ventes ; le partenaire voit aussi celles de ses agents (``?vendeur=agents``),
    les annule et les règle pour eux."""

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = VenteSerializer
    roles_par_action = {
        'list': TOUS, 'retrieve': TOUS, 'create': TOUS, 'annuler': TOUS, 'payer': TOUS, 'paiement': TOUS,
    }
    ecriture_apres_contrat = ('create', 'annuler', 'payer')
    filter_backends = FILTRES
    tris = {'vendue': ('sold_at',), 'numero': ('number',)}
    tri_defaut = ('-sold_at',)

    def get_queryset(self):
        m = self.request.membre
        p = self.request.query_params
        qs = EquipmentSale.objects.filter(_filtre_titulaire(m, 'seller')).select_related(
            'seller_partner__user', 'seller_agent__user', 'seller_agent__partner__user', 'buyer_organization',
        ).annotate(nombre_appareils=Sum('lines__units'))
        if self.action == 'list' and m.role == PARTENAIRE:
            if p.get('vendeur') == 'agents':
                qs = qs.filter(seller_agent__partner=m.partenaire)
            elif p.get('vendeur') == 'moi':
                qs = qs.filter(seller_partner=m.partenaire)
        if self.action == 'list' and p.get('status'):
            qs = qs.filter(status=p['status'])
        return qs

    def _lire(self, vente):
        m = self.request.membre
        visibles = CommissionLine.objects.select_related(
            'creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user',
        )
        visibles = (
            visibles.filter(Q(creditor_partner=m.partenaire) | Q(debtor_partner=m.partenaire))
            if m.role == PARTENAIRE else visibles.filter(creditor_agent=m.agent)
        )
        vente = self.get_queryset().prefetch_related(
            'lines__item', 'payments', Prefetch('commission_lines', queryset=visibles),
        ).get(pk=vente.pk)
        est_le_vendeur = (
            vente.seller_partner_id == m.partenaire.pk if m.role == PARTENAIRE
            else vente.seller_agent_id == m.agent.pk
        )
        return vente_espace(
            VenteDetailSerializer(vente).data, role=AGENT if m.role == AGENT else PARTENAIRE,
            est_le_vendeur=est_le_vendeur,
        )

    def retrieve(self, request, *args, **kwargs):
        return Response(self._lire(self.get_object()))

    def create(self, request, *args, **kwargs):
        """Déclarer une vente : l'argent reste à régler (espèces ou Mobile Money)."""
        s = VenteDemandeSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        m = request.membre
        vente = ventes_materiel.declarer(
            **_vendeur(m), lignes=s.lignes(), devise=d['currency'], organisation_id=d.get('organization'),
            nom=d['buyer_name'], telephone=d['buyer_phone'], note=d['note'], par=request.user,
            role=_role(m), request=request,
        )
        return Response(self._lire(vente), status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def annuler(self, request, pk=None):
        s = AnnulerVenteSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        m = request.membre
        vente = ventes_materiel.annuler(
            self.get_object(), motif=s.validated_data['reason'], par=request.user, role=_role(m),
            partenaire=m.partenaire, agent=m.agent, request=request,
        )
        return Response(self._lire(vente))

    @action(detail=True, methods=['post'])
    def payer(self, request, pk=None):
        """Régler par Mobile Money : le vendeur, ou le partenaire de l'agent qui a vendu."""
        s = PayerSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        m = request.membre
        paiement, message = paiements_materiel.initier(
            self.get_object(), operateur=s.validated_data['operator'],
            numero=s.validated_data['customer_number'], par=request.user, role=_role(m),
            partenaire=m.partenaire, agent=m.agent,
        )
        return Response({'payment': PaiementSerializer(paiement).data, 'message': message})

    @action(detail=True, methods=['get'])
    def paiement(self, request, pk=None):
        """La sonde de l'écran : l'état de la dernière tentative, redemandé à Moko
        tant qu'elle attend (8 s au plus)."""
        vente = self.get_object()
        derniere = EquipmentPayment.objects.filter(sale=vente).select_related('sale').order_by('-created_at').first()
        if derniere is None:
            raise Refus("Aucun paiement Mobile Money pour cette vente.", 'introuvable', statut=404)
        derniere = paiements_materiel.sonder(derniere)
        vente.refresh_from_db()
        return Response({'payment': PaiementSerializer(derniere).data, 'sale_status': vente.status})
