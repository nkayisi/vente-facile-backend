"""
ViewSets DRF pour l'app Products.
Tous les ViewSets héritent de TenantViewSetMixin pour le filtrage multi-tenant.
"""
from datetime import datetime
from decimal import Decimal

from rest_framework import viewsets, status, filters
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser
from django_filters.rest_framework import DjangoFilterBackend
from django.db.models import Sum, Count, Q, F, Exists, OuterRef, DecimalField
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone

from apps.core.api_mixins import (
    AuditMixin,
    BulkActionMixin,
    ExportableListMixin,
    TenantViewSetMixin,
)
from apps.core.warehouse_scope import (
    LECTURE,
    TOUT,
    entrepots_du_perimetre,
    etendue_de_la_requete,
    exiger_entrepot_lisible_requete,
    filter_queryset_by_warehouse_ids,
    get_membership_for_request,
    nature_de_la_requete,
)
from apps.core.api_permissions import (
    IsTenantMember, HasActiveSubscription, TenantObjectPermission, HasPermission
)
from apps.subscriptions.services import SubscriptionService
from .models import Category, Brand, Unit, Product, ProductImage, ProductVariant, PriceList, ProductPrice
from apps.inventory.models import Stock
from .serializers import (
    CategoryListSerializer, CategoryDetailSerializer, CategoryCreateSerializer,
    BrandSerializer, UnitSerializer,
    ProductListSerializer, ProductDetailSerializer, ProductCreateSerializer, ProductUpdateSerializer,
    ProductImageSerializer, ProductVariantSerializer,
    PriceListSerializer, ProductPriceSerializer,
    ProductBulkUpdateSerializer
)
from .services import ProductExcelService
from .disponibilite import DisponibiliteActionsMixin
from apps.core.bulk import bulk_update_rows
from apps.inventory.assortiment import (
    filtrer_disponibles,
    filtrer_hors_assortiment,
    filtrer_nulle_part,
    exiger_gestion,
    q_disponible,
    q_ligne_disponible,
)


def _truthy_query_param(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in ('true', '1', 'yes')


def _annotate_product_total_stock(queryset, wh_ids):
    """Annote ``total_stock`` = stock DISPONIBLE (quantité − réservé).

    Le réservé correspond aux quantités déjà engagées par des ventes en attente
    (cf. ``apps.sales.services``), donc non vendables. Le calcul est restreint
    aux entrepôts du membership si applicable (``wh_ids`` non ``None``).
    """
    stock_filter = Q(stocks__warehouse_id__in=wh_ids) if wh_ids is not None else None
    decimal_field = DecimalField(max_digits=15, decimal_places=3)
    qty = Coalesce(
        Sum('stocks__quantity', filter=stock_filter),
        Decimal('0'),
        output_field=decimal_field,
    )
    reserved = Coalesce(
        Sum('stocks__reserved_quantity', filter=stock_filter),
        Decimal('0'),
        output_field=decimal_field,
    )
    return queryset.annotate(total_stock=qty - reserved)


def _annoter_perime(queryset, warehouse_id):
    """
    Annote ``stock_expired`` : la quantité des lots PÉRIMÉS de l'article dans
    CET entrepôt (toutes variantes, comme ``total_stock``). Le comptoir la lit
    pour ne proposer que le vendable : une marchandise périmée ne se vend pas.
    """
    from uuid import UUID

    from django.db.models import Subquery

    from apps.inventory.models import StockBatch

    try:
        UUID(str(warehouse_id))
    except (TypeError, ValueError):
        return queryset
    perimes = (
        StockBatch.objects.filter(
            product_id=OuterRef('pk'),
            warehouse_id=warehouse_id,
            quantity__gt=0,
            expiry_date__lt=timezone.localdate(),
        )
        .order_by()
        .values('product_id')
        .annotate(total=Sum('quantity'))
        .values('total')
    )
    return queryset.annotate(
        stock_expired=Coalesce(
            Subquery(perimes, output_field=DecimalField(max_digits=15, decimal_places=3)),
            Decimal('0'),
            output_field=DecimalField(max_digits=15, decimal_places=3),
        )
    )


# =============================================================================
# CATEGORY VIEWSET
# =============================================================================

class CategoryViewSet(TenantViewSetMixin, AuditMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des catégories de produits.
    
    Endpoints:
    - GET /categories/ : Liste des catégories
    - POST /categories/ : Créer une catégorie
    - GET /categories/{id}/ : Détail d'une catégorie
    - PUT/PATCH /categories/{id}/ : Modifier une catégorie
    - DELETE /categories/{id}/ : Supprimer une catégorie (soft delete)
    - GET /categories/{id}/products/ : Produits de la catégorie
    - GET /categories/tree/ : Arborescence des catégories
    """
    
    queryset = Category.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['is_active', 'parent']
    search_fields = ['name', 'description']
    ordering_fields = ['name', 'sort_order', 'created_at']
    ordering = ['sort_order', 'name']
    
    select_related_fields = ['parent']
    prefetch_related_fields = ['children']
    
    action_permissions = {
        'list': 'categories.view',
        'retrieve': 'categories.view',
        'create': 'categories.create',
        'update': 'categories.edit',
        'partial_update': 'categories.edit',
        'destroy': 'categories.delete',
        'products': 'products.view',
        'tree': 'categories.view',
    }

    def get_serializer_class(self):
        """Retourne le serializer approprié selon l'action."""
        if self.action == 'list':
            return CategoryListSerializer
        elif self.action in ['create']:
            return CategoryCreateSerializer
        return CategoryDetailSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action != 'list':
            return queryset

        # ``exclude_descendants_of`` : pour l'édition d'une catégorie X,
        # exclure X et toute sa sous-arborescence de la liste des parents
        # possibles (sinon création d'un cycle parent ↔ enfant).
        exclude_root = self.request.query_params.get('exclude_descendants_of')
        if exclude_root:
            try:
                root = Category.objects.filter(
                    organization=self.get_organization(), id=exclude_root,
                ).first()
                if root:
                    queryset = queryset.exclude(id__in=root.descendant_ids())
            except (ValueError, Category.DoesNotExist):
                pass  # UUID invalide → on ignore le filtre, pas de fuite

        organization = self.get_organization()
        with_stock = _truthy_query_param(self.request.query_params.get('with_stock'))
        warehouse_id = self.request.query_params.get('warehouse')

        if not with_stock:
            return queryset

        membership = get_membership_for_request(self.request)
        if warehouse_id:
            exiger_entrepot_lisible_requete(self.request, warehouse_id)
            stock_qs = Stock.objects.filter(
                q_ligne_disponible(),
                product__organization=organization,
                product__category_id=OuterRef('pk'),
                warehouse_id=warehouse_id,
                quantity__gt=F('reserved_quantity'),
                product__is_deleted=False,
            )
        else:
            wh_ids = (
                entrepots_du_perimetre(
                    membership, LECTURE, etendue_de_la_requete(self.request)
                )
                if membership else None
            )
            stock_qs = Stock.objects.filter(
                q_ligne_disponible(),
                product__organization=organization,
                product__category_id=OuterRef('pk'),
                quantity__gt=F('reserved_quantity'),
                product__is_deleted=False,
            )
            if wh_ids is not None:
                if not wh_ids:
                    return queryset.none()
                stock_qs = stock_qs.filter(warehouse_id__in=wh_ids)

        return queryset.filter(Exists(stock_qs))

    @action(detail=True, methods=['get'])
    def products(self, request, pk=None):
        """Retourne les produits d'une catégorie (scope warehouse appliqué)."""
        category = self.get_object()

        m = get_membership_for_request(request)
        # Les articles d'une catégorie sont une LISTE : le défaut du membre.
        wh_ids = (
            entrepots_du_perimetre(m, LECTURE, etendue_de_la_requete(request))
            if m else None
        )

        base_qs = Product.objects.filter(
            organization=category.organization,
            category=category,
            is_deleted=False,
        ).select_related('brand', 'unit')

        products = _annotate_product_total_stock(filtrer_disponibles(base_qs, wh_ids), wh_ids)

        page = self.paginate_queryset(products)
        if page is not None:
            serializer = ProductListSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = ProductListSerializer(products, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def tree(self, request):
        """Retourne l'arborescence complète des catégories."""
        organization = self.get_organization()
        
        # Récupérer les catégories racines
        root_categories = Category.objects.filter(
            organization=organization,
            parent__isnull=True,
            is_deleted=False
        ).prefetch_related('children')
        
        def build_tree(category):
            return {
                'id': str(category.id),
                'name': category.name,
                'slug': category.slug,
                'is_active': category.is_active,
                'children': [
                    build_tree(child)
                    for child in category.children.filter(is_deleted=False)
                ]
            }
        
        tree = [build_tree(cat) for cat in root_categories]
        return Response(tree)


# =============================================================================
# BRAND VIEWSET
# =============================================================================

class BrandViewSet(TenantViewSetMixin, AuditMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des marques.
    
    Endpoints:
    - GET /brands/ : Liste des marques
    - POST /brands/ : Créer une marque
    - GET /brands/{id}/ : Détail d'une marque
    - PUT/PATCH /brands/{id}/ : Modifier une marque
    - DELETE /brands/{id}/ : Supprimer une marque (soft delete)
    """
    
    queryset = Brand.objects.all()
    serializer_class = BrandSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['is_active']
    search_fields = ['name']
    ordering_fields = ['name', 'created_at']
    ordering = ['name']
    
    action_permissions = {
        'list': 'products.view',
        'retrieve': 'products.view',
        'create': 'products.create',
        'update': 'products.edit',
        'partial_update': 'products.edit',
        'destroy': 'products.delete',
    }


# =============================================================================
# UNIT VIEWSET
# =============================================================================

class UnitViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des unités de mesure.
    
    Endpoints:
    - GET /units/ : Liste des unités
    - POST /units/ : Créer une unité
    - GET /units/{id}/ : Détail d'une unité
    - PUT/PATCH /units/{id}/ : Modifier une unité
    - DELETE /units/{id}/ : Supprimer une unité
    """
    
    queryset = Unit.objects.all()
    serializer_class = UnitSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'symbol']
    ordering = ['name']
    
    select_related_fields = ['base_unit']
    
    action_permissions = {
        'list': 'products.view',
        'retrieve': 'products.view',
        'create': 'products.create',
        'update': 'products.edit',
        'partial_update': 'products.edit',
        'destroy': 'products.delete',
    }

    def perform_destroy(self, instance):
        """
        Supprime EN DOUCEUR une unité que plus rien n'emploie.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ UNE UNITÉ SUPPRIMÉE SURVIVAIT SUR CHAQUE TERMINAL, POUR TOUJOURS.   │
        │                                                                      │
        │ La suppression était SQL : aucune pierre tombale ne pouvait partir,  │
        │ et l'unité restait listée et proposée à la création d'article au     │
        │ comptoir. Désormais elle se supprime en douceur, et `units` descend  │
        │ avec ses pierres tombales.                                           │
        │                                                                      │
        │ ⚠ ON REFUSE TANT QU'UN ARTICLE L'EMPLOIE. L'ancienne suppression     │
        │   vidait `unit` des articles en silence (`SET_NULL`) ; une           │
        │   suppression douce, elle, laisserait un article pointer vers une    │
        │   unité que le terminal vient d'effacer : le comptoir afficherait    │
        │   un prix sans unité. Le marchand change d'abord l'unité de ses      │
        │   articles, et le message dit combien il y en a.                     │
        └──────────────────────────────────────────────────────────────────────┘
        """
        articles = Product.objects.filter(
            Q(unit=instance) | Q(packaging_unit=instance)
        ).count()
        derivees = Unit.objects.filter(base_unit=instance).exclude(pk=instance.pk).count()
        if articles or derivees:
            motifs = []
            if articles:
                motifs.append(f"{articles} article{'s' if articles > 1 else ''}")
            if derivees:
                motifs.append(f"{derivees} autre{'s' if derivees > 1 else ''} unité{'s' if derivees > 1 else ''}")
            raise ValidationError({
                'detail': (
                    f"Cette unité sert encore à {' et '.join(motifs)} : "
                    "remplacez-la avant de la supprimer."
                ),
            })
        super().perform_destroy(instance)


# =============================================================================
# PRODUCT VIEWSET
# =============================================================================

class ProductViewSet(DisponibiliteActionsMixin, ExportableListMixin, TenantViewSetMixin, AuditMixin,
                     BulkActionMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des produits.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UNE LISTE D'ARTICLES EST CELLE D'UN ENTREPÔT.                            │
    │                                                                          │
    │ Un article n'apparaît que là où il est DISPONIBLE                        │
    │ (`apps/inventory/assortiment.py`), avec ou sans stock :                  │
    │                                                                          │
    │ - sans paramètre : le défaut du membre (le propriétaire voit tout,       │
    │   les autres les disponibles de leurs entrepôts) ;                       │
    │ - `warehouse=X` : les disponibles dans X, stock annoté pour X ; avec     │
    │   `search`, la réponse dit combien d'articles correspondent AILLEURS     │
    │   (`ailleurs`), pour ne pas proposer de créer un doublon ;               │
    │ - `hors_assortiment=X` : le catalogue moins X, pour y ajouter un article │
    │   (exige le droit de gérer X) ;                                          │
    │ - `disponibilite=nulle_part` : ce qu'il reste à affecter (propriétaire). │
    │                                                                          │
    │ La FICHE d'un article se lit toujours : c'est d'elle qu'on le rend       │
    │ disponible. Une modification vise les articles des entrepôts d'action.   │
    └──────────────────────────────────────────────────────────────────────────┘

    Endpoints:
    - GET /products/ : Liste des produits
    - POST /products/ : Créer un produit
    - GET /products/{id}/ : Détail d'un produit
    - PUT/PATCH /products/{id}/ : Modifier un produit
    - DELETE /products/{id}/ : Supprimer un produit (soft delete)
    - POST /products/bulk-update/ : Mise à jour en masse
    - POST /products/bulk-delete/ : Suppression en masse
    - GET /products/{id}/stock/ : Stock du produit
    - GET /products/search-barcode/ : Recherche par code-barres
    - GET /products/export/ : Catalogue en PDF, classeur ou CSV
    """

    queryset = Product.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = [
        'category', 'brand', 'is_active', 'is_featured', 'track_inventory',
        # Le comptoir ne montre que le vendable : un consommable a du stock
        # et n'a rien à faire sur la grille de la caisse.
        'is_sellable',
    ]
    search_fields = ['name', 'sku', 'barcode', 'short_description']
    ordering_fields = ['name', 'sku', 'selling_price', 'created_at']
    ordering = ['name']
    
    select_related_fields = ['category', 'brand', 'unit', 'packaging_unit']
    prefetch_related_fields = ['stocks__warehouse', 'stocks__location', 'images', 'variants']
    bulk_update_fields = ['is_active', 'is_featured', 'category', 'brand']
    export_basename = 'catalogue_produits'

    def build_export_spec(self, request, queryset):
        """
        Décrit le catalogue, sur le PÉRIMÈTRE FILTRÉ.

        ┌──────────────────────────────────────────────────────────────────┐
        │ L'EXPORT SUIT L'ÉCRAN, ET IL NE LE FAISAIT PAS.                  │
        │                                                                  │
        │ L'ancien export sortait TOUT l'établissement quels que soient les │
        │ filtres posés : on filtrait sur une catégorie, on exportait, et   │
        │ on recevait le catalogue entier. `ExportableListMixin` passe ici  │
        │ le queryset déjà filtré, donc le fichier dit ce que l'écran       │
        │ montrait quand on l'a demandé.                                    │
        └──────────────────────────────────────────────────────────────────┘
        """
        from apps.core.api_mixins import describe_filters
        from apps.products.reports import build_product_catalog_report
        from apps.settings.services import CurrencyService

        organization = self.get_organization()
        params = request.query_params

        def nom_de(modele, valeur):
            objet = modele.objects.filter(
                organization=organization, id=valeur
            ).first()
            return objet.name if objet else valeur

        # Le troisième membre est ce qui s'écrit EN L'ABSENCE de filtre : une
        # ligne qui disparaîtrait empêcherait de distinguer « pas de filtre »
        # d'« filtre oublié dans l'en-tête ».
        filtres = describe_filters(params, {
            'category': ('Catégorie', lambda v: nom_de(Category, v), 'Toutes'),
            'brand': ('Marque', lambda v: nom_de(Brand, v), 'Toutes'),
            'is_active': (
                'Statut',
                lambda v: 'Actifs' if v.lower() == 'true' else 'Inactifs',
                'Tous',
            ),
            'search': ('Recherche', str, '-'),
        })

        return build_product_catalog_report(
            queryset,
            organization,
            currency=CurrencyService.primary_code(organization),
            filters_applied=filtres,
        )
    
    action_permissions = {
        'list': 'products.view',
        'retrieve': 'products.view',
        'create': 'products.create',
        'update': 'products.edit',
        'partial_update': 'products.edit',
        'destroy': 'products.delete',
        'bulk_update': 'products.delete',
        'bulk_delete': 'products.delete',
        'stock': 'stock.view',
        'search_barcode': 'products.view',
        'import_template': 'products.view',
        'import_products': 'products.create',
        # Exporter, c'est LIRE. Sans cette ligne, `HasPermission` refuse la
        # route à TOUS les rôles, en silence.
        'export': 'products.view',
        'check_duplicate': 'products.view',
        # L'assortiment (`disponibilite.py`) : lire se fait avec le catalogue,
        # agir exige le droit de gérer, borné aux entrepôts d'action.
        'availability': 'products.view',
        'availability_history': 'products.view',
        'availability_check': 'products.view',
        'availability_summary': 'products.view',
        'make_available': 'products.manage_availability',
        'withdraw': 'products.manage_availability',
        'availability_bulk': 'products.manage_availability',
    }

    def get_serializer_class(self):
        """Retourne le serializer approprié selon l'action."""
        if self.action == 'list':
            return ProductListSerializer
        elif self.action == 'create':
            return ProductCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return ProductUpdateSerializer
        elif self.action == 'bulk_update':
            return ProductBulkUpdateSerializer
        return ProductDetailSerializer

    #: Les actions qui lisent la FICHE d'un article : jamais bornées par
    #: l'assortiment, c'est d'elles qu'on le rend disponible.
    ACTIONS_DE_FICHE = ('retrieve', 'stock', 'availability', 'availability_history',
                        'make_available', 'withdraw')
    #: Les actions qui lisent une LISTE d'articles.
    ACTIONS_DE_LISTE = ('list', 'search_barcode', 'export')

    def get_queryset(self):
        queryset = super().get_queryset()

        # Ajuste le préchargement selon l'action :
        # - détail (retrieve) : ajoute prices → price_list, lus par
        #   ProductDetailSerializer et absents du préchargement de classe (N+1).
        # - liste : images/variants ne sont pas sérialisés par ProductListSerializer,
        #   on les retire pour ne précharger que les stocks nécessaires.
        if self.action == 'retrieve':
            queryset = queryset.prefetch_related('prices__price_list')
        elif self.action == 'list':
            queryset = queryset.prefetch_related(None).prefetch_related(
                'stocks__warehouse', 'stocks__location',
            )

        m = get_membership_for_request(self.request)
        action = getattr(self, 'action', None)

        if action in self.ACTIONS_DE_FICHE:
            ids = entrepots_du_perimetre(m, LECTURE, TOUT) if m else None
            return _annotate_product_total_stock(queryset, ids)

        if action in self.ACTIONS_DE_LISTE:
            queryset, stock_ids = self._borner_la_liste(queryset, m)
        else:
            # Modifier, supprimer : les articles disponibles là où le membre AGIT.
            # La case « consulter tous » ouvre la lecture, jamais la modification.
            stock_ids = (
                entrepots_du_perimetre(m, nature_de_la_requete(self.request), TOUT) if m else None
            )
            queryset = filtrer_disponibles(queryset, stock_ids)

        queryset = _annotate_product_total_stock(queryset, stock_ids)
        entrepot = (self.request.query_params.get('warehouse') or '').strip()
        if action in self.ACTIONS_DE_LISTE and entrepot:
            queryset = _annoter_perime(queryset, entrepot)

        # Filtre in_stock : uniquement les produits avec du stock disponible
        in_stock = self.request.query_params.get('in_stock')
        if in_stock and in_stock.lower() in ('true', '1'):
            queryset = queryset.filter(
                Q(track_inventory=False) |
                Q(total_stock__gt=0)
            )

        return queryset

    def _borner_la_liste(self, queryset, m):
        """
        `(articles, entrepôts du stock annoté)` d'une liste, selon ses paramètres.

        ⚠ Un entrepôt demandé se VÉRIFIE avant d'être appliqué : l'ignorer en
          silence afficherait un autre périmètre que celui que l'écran annonce.
        """
        params = self.request.query_params
        entrepot = params.get('warehouse')
        hors = params.get('hors_assortiment')
        # Les entrepôts qui bornent la liste, pour `ailleurs` (voir `list`).
        # `None` : la liste n'est bornée par aucun assortiment.
        self._bornes_de_la_liste = None

        if entrepot:
            exiger_entrepot_lisible_requete(self.request, entrepot)
            self._bornes_de_la_liste = [entrepot]
            return filtrer_disponibles(queryset, [entrepot]), [entrepot]

        defaut = (
            entrepots_du_perimetre(m, LECTURE, etendue_de_la_requete(self.request))
            if m else None
        )
        if hors:
            exiger_gestion(m, [hors], champ='hors_assortiment')
            return filtrer_hors_assortiment(queryset, hors), defaut

        if params.get('disponibilite') == 'nulle_part':
            if m is not None and m.role != m.Role.OWNER:
                raise PermissionDenied(
                    "Seul le propriétaire voit les articles disponibles nulle part."
                )
            return filtrer_nulle_part(queryset), None

        self._bornes_de_la_liste = defaut
        return filtrer_disponibles(queryset, defaut), defaut

    def list(self, request, *args, **kwargs):
        """
        La liste, plus `ailleurs` quand une recherche est BORNÉE par un
        assortiment (un entrepôt, ou les entrepôts du membre) : combien
        d'articles correspondent à la recherche sans y être disponibles.

        C'est ce qui décide de « Créer cet article » : proposé seulement si rien
        ne correspond NULLE PART. Un article qui existe ailleurs se rend
        disponible, il ne se recrée pas (un doublon partage son code-barres et
        ses ventes se perdent entre deux fiches).
        """
        response = super().list(request, *args, **kwargs)
        terme = (request.query_params.get('search') or '').strip()
        bornes = getattr(self, '_bornes_de_la_liste', None)
        if terme and bornes is not None and isinstance(response.data, dict):
            catalogue = self.filter_queryset(
                Product.objects.filter(organization=self.get_organization())
            )
            response.data['ailleurs'] = catalogue.exclude(q_disponible(bornes)).count()
        return response

    def perform_create(self, serializer):
        """Le corps vit dans `services.create_product`, partagé avec le journal."""
        from .services import create_product

        return create_product(
            serializer,
            organization=self.get_organization(),
            user=self.request.user,
        )

    @action(detail=True, methods=['get'])
    def stock(self, request, pk=None):
        """Retourne le détail du stock par entrepôt."""
        product = self.get_object()
        stocks = product.stocks.select_related('warehouse', 'location').all()
        m = get_membership_for_request(request)
        if m:
            stocks = filter_queryset_by_warehouse_ids(
                stocks, m, 'warehouse_id', nature=LECTURE,
                etendue=etendue_de_la_requete(request),
            )
        
        data = [
            {
                'warehouse_id': str(stock.warehouse_id),
                'warehouse_name': stock.warehouse.name,
                'location': stock.location.name if stock.location else None,
                'quantity': str(stock.quantity),
                'reserved': str(stock.reserved_quantity),
                'available': str(stock.available_quantity),
                'avg_cost': str(stock.avg_cost),
                'last_movement': stock.last_movement_at
            }
            for stock in stocks
        ]
        
        return Response(data)

    @action(detail=False, methods=['get'], url_path='search-barcode')
    def search_barcode(self, request):
        """
        L'article d'un code scanné, sous la forme d'une carte du comptoir.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ LA RÉPONSE A LA FORME DE LA LISTE, PAS CELLE DE LA FICHE.            │
        │                                                                      │
        │ Elle rendait `ProductDetailSerializer`, qui ne porte AUCUN stock : le │
        │ comptoir l'aurait lu « 0 en stock » et aurait fermé l'encaissement   │
        │ sur un article bien présent. Elle rend `ProductListSerializer`,      │
        │ annoté pour l'entrepôt de la caisse (`?warehouse=`) : l'article      │
        │ scanné s'affiche exactement comme sa carte de la grille.             │
        └──────────────────────────────────────────────────────────────────────┘

        Ordre de recherche, le même que le terminal (`articleParCodeBarres`) :
        code-barres exact, code-barres d'une variante, puis SKU exact - un QR
        imprimé par le marchand porte souvent le SKU. Seuls les articles
        ACTIFS sont rendus, et `sellable=true` écarte ce qui ne se vend pas.
        """
        code = (request.query_params.get('barcode') or '').strip()
        if not code:
            return Response(
                {'error': 'Le paramètre barcode est requis'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # `get_queryset()` porte l'assortiment de l'entrepôt (`?warehouse=`, ou
        # le défaut du membre) et l'annotation du stock.
        vendable = _truthy_query_param(request.query_params.get('sellable'))
        candidats = self.get_queryset().filter(is_active=True)
        if vendable:
            candidats = candidats.filter(is_sellable=True)
        candidats = candidats.select_related('category', 'brand', 'unit').prefetch_related(
            None
        ).prefetch_related('stocks__warehouse', 'stocks__location')

        trouve, variante = self._par_code(candidats, code)
        if trouve:
            data = ProductListSerializer(trouve, context=self.get_serializer_context()).data
            if variante is not None:
                data['selected_variant'] = ProductVariantSerializer(variante).data
            return Response(data)

        # L'article existe-t-il AILLEURS ? On le dit, sans proposer de le
        # créer : ce serait un doublon du même code-barres.
        catalogue = Product.objects.filter(organization=self.get_organization(), is_active=True)
        if vendable:
            catalogue = catalogue.filter(is_sellable=True)
        ailleurs, _ = self._par_code(catalogue, code)
        if ailleurs:
            return Response(
                {
                    'detail': "Cet article n'est pas disponible dans cet entrepôt.",
                    'code': 'article_ailleurs',
                    'article': {'id': str(ailleurs.id), 'name': ailleurs.name},
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {'detail': 'Aucun article ne porte ce code.', 'code': 'produit_introuvable'},
            status=status.HTTP_404_NOT_FOUND
        )

    def _par_code(self, candidats, code):
        """
        `(article, variante)` du code dans `candidats`, ou `(None, None)`.

        Ordre de recherche, le même que le terminal (`articleParCodeBarres`) :
        code-barres exact, code-barres d'une variante (dont le parent doit être
        parmi les candidats), puis SKU exact.
        """
        product = candidats.filter(barcode=code).first()
        if product:
            return product, None
        variant = ProductVariant.objects.filter(
            organization=self.get_organization(), barcode=code, is_deleted=False,
        ).first()
        if variant:
            parent = candidats.filter(id=variant.product_id).first()
            if parent:
                return parent, variant
        return candidats.filter(sku=code).first(), None

    @action(detail=False, methods=['post'], url_path='bulk-update')
    def bulk_update(self, request):
        """Mise à jour en masse de produits."""
        serializer = ProductBulkUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        ids = serializer.validated_data.pop('ids')
        update_data = {k: v for k, v in serializer.validated_data.items() if v is not None}
        
        if not update_data:
            return Response(
                {'error': 'Aucune donnée à mettre à jour'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Une modification de prix en lot qui ne touche pas `updated_at`
        # n'atteint AUCUN terminal : le comptoir vend au prix d'avant sans que
        # rien ne le signale.
        count = bulk_update_rows(self.get_queryset().filter(id__in=ids), **update_data)

        return Response({'updated': count})

    @action(detail=False, methods=['post'], url_path='bulk-delete')
    def bulk_delete(self, request):
        """Suppression en masse de produits (soft delete)."""
        ids = request.data.get('ids', [])
        if not ids:
            return Response(
                {'error': 'Aucun ID fourni'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        queryset = self.get_queryset().filter(id__in=ids)
        count = 0
        
        for product in queryset:
            product.soft_delete()
            count += 1
        
        return Response({'deleted': count})

    @action(detail=False, methods=['get'], url_path='import-template')
    def import_template(self, request):
        """Télécharge le template Excel pour l'importation de produits."""
        organization = self.get_organization()
        
        buffer = ProductExcelService.generate_template(organization)
        
        response = HttpResponse(
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="template_import_produits.xlsx"'
        return response

    @action(detail=False, methods=['post'], url_path='import', parser_classes=[MultiPartParser, FormParser])
    def import_products(self, request):
        """
        Importe des produits depuis un fichier Excel.
        Le fichier doit être basé sur le template officiel.
        """
        if 'file' not in request.FILES:
            return Response(
                {'error': 'Aucun fichier fourni'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        file = request.FILES['file']
        
        # Vérifier l'extension
        if not file.name.endswith(('.xlsx', '.xls')):
            return Response(
                {'error': 'Format de fichier invalide. Utilisez un fichier Excel (.xlsx)'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Les entrepôts où les articles naissent disponibles : au moins un, et
        # chacun où l'auteur peut agir. Le multipart les porte en champ répété.
        from apps.core.warehouse_scope import exiger_entrepot_actionnable

        entrepots = list(dict.fromkeys(
            v for v in request.data.getlist('warehouses') if v
        )) if hasattr(request.data, 'getlist') else list(request.data.get('warehouses') or [])
        if not entrepots:
            return Response(
                {'warehouses': ['Choisissez au moins un entrepôt.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        membre = get_membership_for_request(request)
        for wid in entrepots:
            exiger_entrepot_actionnable(membre, wid, champ='warehouses')

        organization = self.get_organization()
        file_content = file.read()

        result = ProductExcelService.import_products(
            file_content, organization, request.user, warehouses=entrepots,
        )
        
        if result['success']:
            return Response(result, status=status.HTTP_200_OK)
        else:
            return Response(result, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], url_path='check-duplicate')
    def check_duplicate(self, request):
        """
        Vérifie si un produit avec le même SKU ou code-barres existe déjà.
        Utilisé pour la validation en temps réel lors de la création.
        """
        organization = self.get_organization()
        sku = request.data.get('sku')
        barcode = request.data.get('barcode')
        exclude_id = request.data.get('exclude_id')
        
        duplicates = ProductExcelService.check_duplicate(organization, sku, barcode, exclude_id)
        
        return Response({
            'has_duplicate': bool(duplicates['sku'] or duplicates['barcode']),
            'duplicates': duplicates
        })


# =============================================================================
# PRODUCT IMAGE VIEWSET
# =============================================================================

class ProductImageViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des images produit.
    
    Endpoints:
    - GET /products/{product_id}/images/ : Liste des images
    - POST /products/{product_id}/images/ : Ajouter une image
    - DELETE /products/{product_id}/images/{id}/ : Supprimer une image
    """
    
    queryset = ProductImage.objects.all()
    serializer_class = ProductImageSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    action_permissions = {
        'list': 'products.view',
        'retrieve': 'products.view',
        'create': 'products.create',
        'update': 'products.edit',
        'partial_update': 'products.edit',
        'destroy': 'products.delete',
    }
    
    def get_queryset(self):
        queryset = super().get_queryset()
        product_id = self.kwargs.get('product_pk')
        if product_id:
            queryset = queryset.filter(product_id=product_id)
        return queryset

    def perform_create(self, serializer):
        product_id = self.kwargs.get('product_pk')
        organization = self.get_organization()
        serializer.save(product_id=product_id, organization=organization)


# =============================================================================
# PRODUCT VARIANT VIEWSET
# =============================================================================

class ProductVariantViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des variantes produit.
    
    Endpoints:
    - GET /products/{product_id}/variants/ : Liste des variantes
    - POST /products/{product_id}/variants/ : Créer une variante
    - PUT/PATCH /products/{product_id}/variants/{id}/ : Modifier une variante
    - DELETE /products/{product_id}/variants/{id}/ : Supprimer une variante
    """
    
    queryset = ProductVariant.objects.all()
    serializer_class = ProductVariantSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    action_permissions = {
        'list': 'products.view',
        'retrieve': 'products.view',
        'create': 'products.create',
        'update': 'products.edit',
        'partial_update': 'products.edit',
        'destroy': 'products.delete',
    }
    
    def get_queryset(self):
        queryset = super().get_queryset()
        product_id = self.kwargs.get('product_pk')
        if product_id:
            queryset = queryset.filter(product_id=product_id)
        return queryset

    def perform_create(self, serializer):
        product_id = self.kwargs.get('product_pk')
        organization = self.get_organization()
        serializer.save(product_id=product_id, organization=organization)


# =============================================================================
# PRICE LIST VIEWSET
# =============================================================================

class PriceListViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des listes de prix.
    
    Endpoints:
    - GET /price-lists/ : Liste des listes de prix
    - POST /price-lists/ : Créer une liste de prix
    - GET /price-lists/{id}/ : Détail d'une liste de prix
    - PUT/PATCH /price-lists/{id}/ : Modifier une liste de prix
    - DELETE /price-lists/{id}/ : Supprimer une liste de prix
    """
    
    queryset = PriceList.objects.all()
    serializer_class = PriceListSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ['is_active', 'is_default']
    search_fields = ['name', 'code']
    ordering = ['name']
    
    action_permissions = {
        'list': 'products.view',
        'retrieve': 'products.view',
        'create': 'products.create',
        'update': 'products.edit',
        'partial_update': 'products.edit',
        'destroy': 'products.delete',
    }
