"""
Serializers DRF pour l'app Inventory.
"""
from rest_framework import serializers
from decimal import Decimal
from django.utils import timezone
from django.db.models import F
from apps.core.finances import ChampsFinanciersMixin
from apps.products.models import Category
from .models import (
    Warehouse, StockLocation, Stock, StockBatch, StockMovement,
    StockTransfer, StockTransferItem, StockAdjustment, StockAdjustmentItem,
    InventorySession, InventoryCount,
    STOCK_IN_MOVEMENT_TYPES, STOCK_OUT_MOVEMENT_TYPES,
)


# =============================================================================
# WAREHOUSE SERIALIZERS
# =============================================================================

#: Les deux valeurs d'un entrepôt : le propriétaire seul les lit.
CHAMPS_FINANCIERS_ENTREPOT = ('stock_value', 'stock_sale_value')


class WarehouseListSerializer(ChampsFinanciersMixin, serializers.ModelSerializer):
    """Serializer léger pour les listes d'entrepôts."""

    champs_financiers = CHAMPS_FINANCIERS_ENTREPOT

    branch_name = serializers.CharField(source='branch.name', read_only=True)
    manager_name = serializers.CharField(source='manager.full_name', read_only=True)
    stock_value = serializers.SerializerMethodField()
    stock_sale_value = serializers.SerializerMethodField()
    
    class Meta:
        model = Warehouse
        fields = [
            'id', 'name', 'code', 'branch', 'branch_name',
            'address', 'manager', 'manager_name', 'is_default', 'is_active',
            'stock_value', 'stock_sale_value',
        ]
        read_only_fields = ['id']

    def get_stock_value(self, obj):
        return valeurs_du_stock(obj)['achat'] if self.voit_finances() else None

    def get_stock_sale_value(self, obj):
        return valeurs_du_stock(obj)['vente'] if self.voit_finances() else None


def valeurs_du_stock(entrepot):
    """
    Les deux valeurs du stock d'un entrepôt, au prix d'achat et au prix de
    vente : les annotations de la vue quand elles sont là (une requête pour
    toute la liste), sinon le même calcul en base, mémoïsé sur l'entrepôt.
    """
    from .models import Stock

    deja = getattr(entrepot, '_valeurs_du_stock', None)
    if deja is not None:
        return deja
    achat = getattr(entrepot, '_valeur_stock', None)
    vente = getattr(entrepot, '_valeur_vente', None)
    if achat is None or vente is None:
        totaux = Stock.totaux_valorises(Stock.objects.filter(warehouse=entrepot))
        achat, vente = totaux['achat'], totaux['vente']
    valeurs = {'achat': str(achat), 'vente': str(vente)}
    entrepot._valeurs_du_stock = valeurs
    return valeurs


class WarehouseDetailSerializer(ChampsFinanciersMixin, serializers.ModelSerializer):
    """Serializer complet pour le détail d'un entrepôt."""

    champs_financiers = CHAMPS_FINANCIERS_ENTREPOT

    branch_name = serializers.CharField(source='branch.name', read_only=True)
    manager_name = serializers.CharField(source='manager.full_name', read_only=True)
    locations = serializers.SerializerMethodField()
    stock_value = serializers.SerializerMethodField()
    stock_sale_value = serializers.SerializerMethodField()
    
    class Meta:
        model = Warehouse
        fields = [
            'id', 'name', 'code', 'branch', 'branch_name',
            'address', 'manager', 'manager_name',
            'is_default', 'is_active',
            # L'en-tête de ticket vit désormais ici : c'est le dépôt qui
            # désigne l'établissement physique dont le papier porte l'adresse.
            'receipt_header', 'receipt_footer',
            'stock_value', 'stock_sale_value', 'locations', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    get_stock_value = WarehouseListSerializer.get_stock_value
    get_stock_sale_value = WarehouseListSerializer.get_stock_sale_value

    def get_locations(self, obj):
        return StockLocationSerializer(
            obj.locations.filter(is_active=True),
            many=True
        ).data


class WarehouseCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création d'entrepôt."""
    
    class Meta:
        model = Warehouse
        fields = [
            'name', 'code', 'branch', 'address', 'manager',
            'is_default', 'is_active',
        ]

    def validate_code(self, value):
        """Vérifie l'unicité du code dans l'organisation."""
        organization = self.context['request'].headers.get('X-Organization-ID')
        queryset = Warehouse.objects.filter(
            organization_id=organization,
            code=value,
            is_deleted=False
        )
        if self.instance:
            queryset = queryset.exclude(id=self.instance.id)
        if queryset.exists():
            raise serializers.ValidationError("Ce code existe déjà.")
        return value


# =============================================================================
# STOCK LOCATION SERIALIZERS
# =============================================================================

class StockLocationSerializer(serializers.ModelSerializer):
    """Serializer pour les emplacements de stock."""
    
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    parent_name = serializers.CharField(source='parent.name', read_only=True)
    
    class Meta:
        model = StockLocation
        fields = [
            'id', 'name', 'code', 'warehouse', 'warehouse_name',
            'parent', 'parent_name', 'is_active'
        ]
        read_only_fields = ['id']


# =============================================================================
# LECTURE DES ÉCARTS DE COMPTAGE
# =============================================================================

def _expected_split(product, expected_base, expected_loose, factor=None):
    """
    Partage ATTENDU d'une ligne de comptage : ``(scellés, vrac)``.

    ``None`` quand aucun conditionnement ne s'applique - l'appelant retombe
    alors sur le total en unité de détail nommée.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UN SEUL CHEMIN, PARCE QU'UNE LIGNE NE PEUT PAS SE CONTREDIRE.           │
    │                                                                          │
    │ L'écart passait par ``split`` et la fiche imprimée divisait de son côté :│
    │ « 7.9166666666666666666666666667 CASIERS » en colonne « Stock système »  │
    │ au-dessus d'un écart, lui, correct. ``split`` garantit un nombre ENTIER  │
    │ de scellés et reverse le reliquat au vrac - un contenant entamé ne se    │
    │ rescelle pas.                                                            │
    └──────────────────────────────────────────────────────────────────────────┘

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LE FACTEUR EST CELUI SOUS LEQUEL ON A COMPTÉ.                           │
    │                                                                          │
    │ ``counted_package_quantity`` est LU : c'est le nombre de contenants que  │
    │ le magasinier a écrit, sous le conditionnement en vigueur ce jour-là -   │
    │ ``packaging_factor`` est d'ailleurs REPOSÉ à chaque comptage. L'attendu, │
    │ lui, se reconstitue. Le reconstituer au facteur d'AUJOURD'HUI puis       │
    │ soustraire l'autre revient à retrancher des casiers de douze à des       │
    │ casiers de vingt-quatre, et le nombre qui en sort ne désigne rien :      │
    │ mesuré, un rayon parfaitement juste s'annonçait « +4 CASIERS ».          │
    │                                                                          │
    │ C'est la règle que ``format_movement_quantity`` tient déjà : « le lire   │
    │ au conditionnement d'aujourd'hui réécrirait un passé qui l'ignorait ».   │
    │                                                                          │
    │ Sans facteur figé (lignes anciennes, produit devenu conditionné depuis), │
    │ on retombe sur celui du produit : c'est tout ce qu'on a, et le refuser   │
    │ ferait perdre la ventilation là où elle marchait.                        │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    from apps.inventory.packaging import PackagingService

    factor = factor or PackagingService.factor(product)
    if not factor or factor < 2:
        return None
    return PackagingService.split(expected_base, expected_loose or 0, factor)


def _difference_display(product, *, expected_base, expected_loose,
                        counted_packages, counted_loose, base_delta,
                        factor=None):
    """
    Écart d'un comptage, ventilé par canal quand les deux parts sont connues.

    Comptages d'inventaire et lignes d'ajustement enregistrent exactement les
    mêmes quatre nombres ; leur écart doit donc se lire de la même façon dans
    les deux rubriques, sans quoi le même produit compté deux fois donnerait
    deux formulations.

    Une saisie faite en total simple (les deux compteurs à zéro alors qu'une
    quantité a bien été comptée) ne permet aucune ventilation honnête : on rend
    alors le total signé en unité de détail.
    """
    from apps.inventory.packaging import PackagingService

    partage = _expected_split(product, expected_base, expected_loose, factor)
    if partage is None:
        return PackagingService.format_difference(product, base_delta)

    counted_packages = counted_packages or 0
    counted_loose = counted_loose or 0
    if not counted_packages and not counted_loose:
        return PackagingService.format_difference(product, base_delta)

    expected_packages, expected_loose_split = partage
    return PackagingService.format_difference(
        product,
        base_delta,
        package_delta=counted_packages - expected_packages,
        loose_delta=counted_loose - expected_loose_split,
    )


# =============================================================================
# STOCK SERIALIZERS
# =============================================================================

#: Le coût moyen et les deux valeurs d'une ligne de stock : le propriétaire
#: seul les lit (le coût moyen donne la valeur d'un coup d'oeil).
CHAMPS_FINANCIERS_STOCK = ('avg_cost', 'stock_value', 'sale_value')


def valeur_de_vente_de_la_ligne(stock):
    """
    La valeur d'une ligne au prix de vente : l'annotation `_valeur_vente` que
    posent les vues (`Stock.sale_value_expression()`), sinon le même calcul en
    base pour cette seule ligne. La règle n'a qu'une écriture, en SQL.
    """
    from .models import Stock

    valeur = getattr(stock, '_valeur_vente', None)
    if valeur is None:
        valeur = Stock.totaux_valorises(Stock.objects.filter(pk=stock.pk))['vente']
    return str(valeur)


class StockListSerializer(ChampsFinanciersMixin, serializers.ModelSerializer):
    """Serializer léger pour les listes de stock."""

    champs_financiers = CHAMPS_FINANCIERS_STOCK

    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    variant_name = serializers.CharField(source='variant.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    available_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, read_only=True
    )
    avg_cost = serializers.SerializerMethodField()
    stock_value = serializers.SerializerMethodField()
    sale_value = serializers.SerializerMethodField()
    unit_symbol = serializers.CharField(source='product.unit.symbol', read_only=True)
    product_image = serializers.ImageField(source='product.image', read_only=True)
    stock_display = serializers.SerializerMethodField()
    stock_packages = serializers.SerializerMethodField()
    stock_loose = serializers.SerializerMethodField()
    available_display = serializers.SerializerMethodField()
    available_packages = serializers.SerializerMethodField()
    available_loose = serializers.SerializerMethodField()
    reserved_display = serializers.SerializerMethodField()
    packaging_factor = serializers.SerializerMethodField()
    package_unit_symbol = serializers.CharField(
        source='product.packaging_unit.symbol', read_only=True
    )

    class Meta:
        model = Stock
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'product_image',
            'variant', 'variant_name',
            'warehouse', 'warehouse_name',
            'quantity', 'reserved_quantity', 'available_quantity',
            'loose_quantity', 'package_quantity',
            'stock_display', 'stock_packages', 'stock_loose',
            'available_display', 'available_packages', 'available_loose',
            'reserved_display', 'packaging_factor',
            'unit_symbol', 'package_unit_symbol',
            'avg_cost', 'stock_value', 'sale_value',
            'last_movement_at'
        ]
        read_only_fields = ['id', 'last_movement_at']

    def _get_effective_cost(self, obj):
        # Règle portée par le modèle, pour que l'écran, l'API et les exports
        # valorisent le stock avec exactement le même coût.
        return obj.effective_cost

    def get_avg_cost(self, obj):
        return str(self._get_effective_cost(obj)) if self.voit_finances() else None

    def get_stock_value(self, obj):
        if not self.voit_finances():
            return None
        return str(obj.quantity * self._get_effective_cost(obj))

    def get_sale_value(self, obj):
        return valeur_de_vente_de_la_ligne(obj) if self.voit_finances() else None

    def get_stock_display(self, obj):
        """Quantité prête à afficher : « 1 paquet + 10 bouteilles »."""
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_stock(obj)

    def get_available_display(self, obj):
        """
        Disponible dans les mêmes termes que ``stock_display``.

        Un « 3 casiers + 7 bouteilles » en rayon face à un « 147 » disponible
        obligeait le gérant à faire la division de tête, et à la refaire à
        chaque écran : les deux se lisent désormais pareil.
        """
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_available(obj)

    def get_reserved_display(self, obj):
        """
        Réservé, en unité de détail nommée.

        Une réservation n'est PAS posée sur des contenants précis : la traduire
        en « 2 casiers » affirmerait que deux casiers scellés sont bloqués, ce
        que rien ne garantit. On nomme donc l'unité sans inventer de partage.
        """
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_base_total(obj.product, obj.reserved_quantity)

    def get_packaging_factor(self, obj):
        from apps.inventory.packaging import PackagingService

        return PackagingService.factor(obj.product)

    def _split(self, obj):
        """Partage lu sur les compteurs, jamais redivisé depuis le total."""
        from apps.inventory.packaging import PackagingService

        factor = PackagingService.factor(obj.product)
        if factor is None:
            return None
        return PackagingService.stored_split(obj, factor)

    def _available_split(self, obj):
        from apps.inventory.packaging import PackagingService

        factor = PackagingService.factor(obj.product)
        if factor is None:
            return None
        return PackagingService.available_split(obj, factor)

    def get_stock_packages(self, obj):
        split = self._split(obj)
        return split[0] if split else None

    def get_stock_loose(self, obj):
        split = self._split(obj)
        return str(split[1]) if split else None

    def get_available_packages(self, obj):
        split = self._available_split(obj)
        return split[0] if split else None

    def get_available_loose(self, obj):
        split = self._available_split(obj)
        return str(split[1]) if split else None


class StockDetailSerializer(ChampsFinanciersMixin, serializers.ModelSerializer):
    """Serializer complet pour le détail du stock."""

    champs_financiers = CHAMPS_FINANCIERS_STOCK

    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    variant_name = serializers.CharField(source='variant.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    location_name = serializers.CharField(source='location.name', read_only=True)
    available_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, read_only=True
    )
    avg_cost = serializers.SerializerMethodField()
    stock_value = serializers.SerializerMethodField()
    sale_value = serializers.SerializerMethodField()
    recent_movements = serializers.SerializerMethodField()
    batches = serializers.SerializerMethodField()
    unit_symbol = serializers.CharField(source='product.unit.symbol', read_only=True)
    product_image = serializers.ImageField(source='product.image', read_only=True)
    stock_display = serializers.SerializerMethodField()
    stock_packages = serializers.SerializerMethodField()
    stock_loose = serializers.SerializerMethodField()
    available_display = serializers.SerializerMethodField()
    available_packages = serializers.SerializerMethodField()
    available_loose = serializers.SerializerMethodField()
    reserved_display = serializers.SerializerMethodField()
    packaging_factor = serializers.SerializerMethodField()
    package_unit_symbol = serializers.CharField(
        source='product.packaging_unit.symbol', read_only=True
    )

    class Meta:
        model = Stock
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'product_image',
            'variant', 'variant_name',
            'warehouse', 'warehouse_name',
            'location', 'location_name',
            'quantity', 'reserved_quantity', 'available_quantity',
            'loose_quantity', 'package_quantity',
            'stock_display', 'stock_packages', 'stock_loose',
            'available_display', 'available_packages', 'available_loose',
            'reserved_display', 'packaging_factor',
            'unit_symbol', 'package_unit_symbol',
            'avg_cost', 'stock_value', 'sale_value', 'last_counted_at', 'last_movement_at',
            'recent_movements', 'batches',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    _get_effective_cost = StockListSerializer._get_effective_cost
    get_avg_cost = StockListSerializer.get_avg_cost
    get_stock_value = StockListSerializer.get_stock_value
    get_sale_value = StockListSerializer.get_sale_value

    # Partage scellé/vrac - même logique que la liste, déléguée au service.
    get_stock_display = StockListSerializer.get_stock_display
    get_available_display = StockListSerializer.get_available_display
    get_reserved_display = StockListSerializer.get_reserved_display
    get_packaging_factor = StockListSerializer.get_packaging_factor
    _split = StockListSerializer._split
    _available_split = StockListSerializer._available_split
    get_stock_packages = StockListSerializer.get_stock_packages
    get_stock_loose = StockListSerializer.get_stock_loose
    get_available_packages = StockListSerializer.get_available_packages
    get_available_loose = StockListSerializer.get_available_loose

    def get_recent_movements(self, obj):
        """Retourne les 10 derniers mouvements."""
        movements = StockMovement.objects.filter(
            product=obj.product,
            warehouse=obj.warehouse
        ).select_related(
            'product__unit', 'product__packaging_unit', 'warehouse', 'created_by'
        ).order_by('-created_at')[:10]
        return StockMovementListSerializer(movements, many=True).data

    def get_batches(self, obj):
        """Retourne les lots actifs."""
        batches = StockBatch.objects.filter(
            product=obj.product,
            warehouse=obj.warehouse,
            quantity__gt=0
        # `product__unit` alimente `quantity_display` du lot : sans elle, une
        # requête de plus par lot.
        ).select_related('product', 'product__unit')
        return StockBatchSerializer(batches, many=True).data


# =============================================================================
# STOCK BATCH SERIALIZERS
# =============================================================================

class StockBatchSerializer(serializers.ModelSerializer):
    """Serializer pour les lots de stock."""
    
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    variant_name = serializers.CharField(source='variant.name', read_only=True, default=None)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    warehouse_is_active = serializers.BooleanField(source='warehouse.is_active', read_only=True)
    location_name = serializers.CharField(source='location.name', read_only=True)
    is_expired = serializers.BooleanField(read_only=True)
    days_until_expiry = serializers.SerializerMethodField()
    quantity_display = serializers.SerializerMethodField()
    #: `perime`, `bientot`, `ok` ou `sans_date`, à la fenêtre de L'ÉTABLISSEMENT
    #: (`expiry_warning_days`), que la vue passe dans le contexte.
    etat = serializers.SerializerMethodField()

    class Meta:
        model = StockBatch
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'variant', 'variant_name',
            'warehouse', 'warehouse_name', 'warehouse_is_active',
            'location', 'location_name',
            'batch_number', 'quantity', 'quantity_display', 'cost_price',
            'manufacturing_date', 'expiry_date',
            'is_expired', 'days_until_expiry', 'etat',
            'received_at', 'notes'
        ]
        read_only_fields = fields

    def get_etat(self, obj):
        from . import peremption

        return peremption.etat(
            obj.expiry_date,
            jours=self.context.get('fenetre', peremption.FENETRE_PAR_DEFAUT),
        )

    def get_quantity_display(self, obj):
        """
        Restant du lot en unité de détail nommée : « 240 bouteilles ».

        Un lot suit une date de péremption, pas un emballage : rien ne dit
        combien de ses unités sont encore scellées. On nomme donc l'unité sans
        annoncer de contenants, ce qui laisse quand même la quantité lisible
        pour un produit vendu en gros.
        """
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_base_total(obj.product, obj.quantity)

    def get_days_until_expiry(self, obj):
        if obj.expiry_date:
            from django.utils import timezone
            delta = obj.expiry_date - timezone.localdate()
            return delta.days
        return None


# =============================================================================
# STOCK MOVEMENT SERIALIZERS
# =============================================================================

class StockMovementListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de mouvements."""
    
    product_name = serializers.CharField(source='product.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    movement_type_display = serializers.CharField(
        source='get_movement_type_display', read_only=True
    )
    # Quantité telle qu'elle a été saisie : « 10 cartons + 5 bouteilles ».
    # `quantity` reste la valeur en unité de base et fait foi pour tout calcul.
    quantity_display = serializers.SerializerMethodField()
    input_package_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, read_only=True
    )
    input_loose_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, read_only=True
    )
    package_unit_symbol = serializers.CharField(
        source='product.packaging_unit.symbol', read_only=True
    )
    unit_symbol = serializers.CharField(source='product.unit.symbol', read_only=True)
    quantity_before_display = serializers.SerializerMethodField()
    quantity_after_display = serializers.SerializerMethodField()

    class Meta:
        model = StockMovement
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'variant',
            'warehouse', 'warehouse_name',
            'movement_type', 'movement_type_display',
            'quantity', 'quantity_display', 'unit_cost',
            'quantity_before', 'quantity_after',
            'quantity_before_display', 'quantity_after_display',
            'packaging_factor',
            'input_package_quantity', 'input_loose_quantity',
            'unit_symbol', 'package_unit_symbol',
            'reference_type', 'reference_id',
            'notes',
            'created_by', 'created_by_name',
            'created_at'
        ]
        read_only_fields = ['id', 'created_at']

    def get_quantity_display(self, obj):
        from .packaging import PackagingService

        return PackagingService.format_movement_quantity(obj)

    def _stock_level_display(self, obj, value):
        """
        Niveau de stock avant ou après le mouvement, en unité de détail nommée.

        Le mouvement n'enregistre que des TOTAUX pour ces deux bornes : le
        partage scellé/vrac du rayon à cet instant n'est nulle part. Le
        reconstituer au facteur écrirait « 4 casiers + 3 bouteilles » pour un
        rayon qui portait « 3 casiers + 27 bouteilles », c'est-à-dire une
        contrevérité présentée avec l'aplomb d'un chiffre exact. On nomme donc
        l'unité de détail et on s'arrête là : « 99 bouteilles » se lit et ne
        ment pas.
        """
        from .packaging import PackagingService

        return PackagingService.format_base_total(obj.product, value)

    def get_quantity_before_display(self, obj):
        return self._stock_level_display(obj, obj.quantity_before)

    def get_quantity_after_display(self, obj):
        return self._stock_level_display(obj, obj.quantity_after)


class StockMovementDetailSerializer(StockMovementListSerializer):
    """Serializer complet pour le détail d'un mouvement."""

    batch_number = serializers.CharField(source='batch.batch_number', read_only=True)

    class Meta(StockMovementListSerializer.Meta):
        fields = StockMovementListSerializer.Meta.fields + ['batch', 'batch_number']


class StockMovementCreateSerializer(serializers.ModelSerializer):
    """
    Serializer pour la création manuelle de mouvement.

    Pour les produits vendus en gros, l'approvisionnement peut se saisir en
    conditionnements, en unités, ou dans les deux à la fois. La conversion vers
    l'unité de base est faite **ici**, dans ``validate()`` : tout l'aval
    (``perform_create``, lots FIFO, coût moyen pondéré, quantité du mouvement)
    continue de raisonner en unité de base sans modification.

    Les prix suivent la même logique : le marchand saisit ce qu'il a payé dans
    les termes où il l'a payé (au carton, à la bouteille, ou les deux), et le
    serializer en déduit le coût unitaire unique que porte le mouvement.
    Optionnellement, ces prix remontent sur la fiche produit.
    """

    # Champs additionnels pour la création de lots lors des approvisionnements
    location = serializers.PrimaryKeyRelatedField(
        queryset=StockLocation.objects.all(),
        required=False,
        allow_null=True,
        write_only=True
    )
    expiry_date = serializers.DateField(required=False, allow_null=True, write_only=True)

    # Saisie en conditionnement. `quantity` devient optionnelle dès que l'une
    # de ces valeurs est fournie.
    package_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, required=False, write_only=True
    )
    loose_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, required=False, write_only=True
    )
    package_unit_cost = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True, write_only=True
    )

    # Report des prix sur la fiche produit. Les noms sont ceux de `Product` :
    # toute autre convention imposerait un mapping mental à chaque relecture.
    update_product_prices = serializers.BooleanField(
        required=False, default=False, write_only=True
    )
    selling_price = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True, write_only=True
    )
    wholesale_price = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True, write_only=True
    )

    class Meta:
        model = StockMovement
        fields = [
            'product', 'variant', 'warehouse', 'batch',
            'movement_type', 'quantity', 'unit_cost', 'notes',
            'location', 'expiry_date',
            'package_quantity', 'loose_quantity', 'package_unit_cost',
            'update_product_prices', 'selling_price', 'wholesale_price',
        ]
        extra_kwargs = {'quantity': {'required': False}}

    def validate(self, data):
        """Valide le mouvement de stock et convertit la saisie en unité de base."""
        from apps.inventory.packaging import PackagingService

        movement_type = data.get('movement_type')

        # Un déconditionnement n'est pas un mouvement de quantité : il déplace du
        # scellé vers le vrac. `perform_create` ne saurait pas maintenir ce
        # partage, seul `PackagingService` en est capable.
        if movement_type == StockMovement.MovementType.UNPACK:
            raise serializers.ValidationError({
                'movement_type': (
                    "Le déconditionnement ne se saisit pas comme un mouvement. "
                    "Utilisez l'action « Ouvrir un conditionnement »."
                )
            })

        product = data.get('product')
        package_quantity = data.pop('package_quantity', None)
        loose_quantity = data.pop('loose_quantity', None)
        package_unit_cost = data.pop('package_unit_cost', None)
        update_product_prices = data.pop('update_product_prices', False)
        selling_price = data.pop('selling_price', None)
        wholesale_price = data.pop('wholesale_price', None)

        factor = PackagingService.factor(product) if product else None

        if package_quantity is not None or loose_quantity is not None:
            if factor is None:
                raise serializers.ValidationError({
                    'package_quantity': (
                        "Ce produit n'est pas vendu par conditionnement : "
                        "saisissez une quantité simple."
                    )
                })
            package_quantity = package_quantity or Decimal('0.000')
            loose_quantity = loose_quantity or Decimal('0.000')
            data['quantity'] = PackagingService.to_base(
                product, package_quantity, loose_quantity
            )
            data['input_package_quantity'] = package_quantity
            data['input_loose_quantity'] = loose_quantity
            data['packaging_factor'] = factor

        if data.get('quantity') is None:
            raise serializers.ValidationError({
                'quantity': "Indiquez une quantité."
            })

        if package_unit_cost is not None and not factor:
            raise serializers.ValidationError({
                'package_unit_cost': (
                    "Ce produit n'est pas vendu par conditionnement."
                )
            })

        # Le coût du mouvement se calcule avant l'inversion de signe des
        # sorties, sur les quantités saisies, qui sont positives.
        loose_unit_cost = data.get('unit_cost')
        self._apply_costs(
            data,
            factor=factor,
            package_quantity=package_quantity,
            loose_quantity=loose_quantity,
            package_unit_cost=package_unit_cost,
            loose_unit_cost=loose_unit_cost,
        )

        if update_product_prices:
            data['_product_prices'] = self._validate_product_prices(
                product=product,
                movement_type=movement_type,
                cost_price=data.get('input_loose_unit_cost'),
                package_cost_price=data.get('input_package_unit_cost'),
                selling_price=selling_price,
                wholesale_price=wholesale_price,
            )

        quantity = data['quantity']

        # Les mouvements sortants doivent avoir une quantité négative.
        #
        # ⚠ LA LISTE VIENT DU MODÈLE, elle n'est plus recopiée ici : celle qui
        #   vivait à cette ligne oubliait `production_out`, que `SORTIES_FIFO`
        #   comptait pourtant comme une sortie. Voir l'encadré de
        #   `STOCK_OUT_MOVEMENT_TYPES`.
        if movement_type in STOCK_OUT_MOVEMENT_TYPES and quantity > 0:
            data['quantity'] = -abs(quantity)
        elif movement_type in STOCK_IN_MOVEMENT_TYPES and quantity < 0:
            # ┌──────────────────────────────────────────────────────────────────┐
            # │ UNE ENTRÉE NÉGATIVE RETIRAIT DU STOCK, SANS UN MOT.             │
            # │                                                                  │
            # │ Le sens d'une SORTIE est une CONVENTION : l'écran envoie un      │
            # │ nombre positif et le serveur le stocke négatif, d'où la          │
            # │ normalisation juste au-dessus. Sur une ENTRÉE la convention est  │
            # │ le positif : un négatif n'est donc pas un sens à corriger, c'est │
            # │ une FAUTE DE SAISIE - et `create_stock_movement` l'aurait        │
            # │ appliquée telle quelle, faisant d'un « achat » un retrait.       │
            # │                                                                  │
            # │ ⚠ ON REFUSE, ON NE PREND PAS LA VALEUR ABSOLUE : « -5 » peut     │
            # │   vouloir dire cinq, ou cinquante frappés de travers. Deviner    │
            # │   ferait entrer en rayon une quantité que personne n'a demandée. │
            # │                                                                  │
            # │ Trouvé en construisant l'approvisionnement de MASSE, où une      │
            # │ ligne fautive devait être nommée : le défaut est antérieur et    │
            # │ vaut pour le chemin article par article comme pour le journal.   │
            # └──────────────────────────────────────────────────────────────────┘
            raise serializers.ValidationError({
                'quantity': "Une entrée de stock ne peut pas être négative."
            })

        self._valider_lot_choisi(data, movement_type, product)
        self._valider_peremption(data, movement_type, product)
        return data

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # ⚠ UN LOT ET UN EMPLACEMENT D'UN AUTRE ÉTABLISSEMENT ÉTAIENT ACCEPTÉS :
        # les deux querysets n'étaient bornés à rien. Inoffensif tant que le lot
        # envoyé était ignoré ; plus maintenant qu'un retrait vise un lot précis.
        from apps.core.serializer_helpers import scope_fk_to_org

        scope_fk_to_org(self, 'batch', 'location')

    @staticmethod
    def _valider_lot_choisi(data, movement_type, product):
        """Un lot désigné : seulement pour une sortie, du même article et du même entrepôt."""
        from apps.inventory.stock_movements import SORTIES_A_LOT_CHOISI

        lot = data.get('batch')
        if lot is None:
            return
        if movement_type not in SORTIES_A_LOT_CHOISI:
            raise serializers.ValidationError({
                'batch': (
                    "Un lot ne se désigne que pour sortir de la marchandise : "
                    "retirer un lot périmé, constater une casse, rendre au fournisseur."
                )
            })
        entrepot = data.get('warehouse')
        variante = data.get('variant')
        if (
            product is None or lot.product_id != product.id
            or lot.warehouse_id != getattr(entrepot, 'id', None)
            or lot.variant_id != getattr(variante, 'id', None)
            or lot.organization_id != getattr(entrepot, 'organization_id', None)
        ):
            raise serializers.ValidationError({
                'batch': "Ce lot n'appartient pas à cet article dans cet entrepôt."
            })
        demande = abs(data['quantity'])
        if demande > lot.quantity:
            raise serializers.ValidationError({'batch': serializers.ErrorDetail(
                f"Le lot {lot.batch_number} ne porte que {lot.quantity.normalize():f} : "
                f"impossible d'en retirer {demande.normalize():f}.",
                code='lot_insuffisant',
            )})

    @staticmethod
    def _valider_peremption(data, movement_type, product):
        """
        Une entrée qui crée un lot : date exigée pour un périssable, jamais passée.

        ⚠ LA RÈGLE N'EXISTAIT QU'À L'ÉCRAN, et dans un seul dialogue : l'appro de
        masse, la réception d'achat et le journal du terminal laissaient entrer
        un article périssable sans date, donc sans péremption, sans alerte et
        sans être jamais refusé à la vente. Sur une sortie, une date envoyée est
        sans objet : elle est retirée plutôt que de laisser croire qu'elle sert.
        """
        from apps.inventory.peremption import refus_de_date

        if movement_type not in STOCK_IN_MOVEMENT_TYPES:
            data.pop('expiry_date', None)
            return
        refus = refus_de_date(product, data.get('expiry_date'))
        if refus:
            message, code = refus
            raise serializers.ValidationError({
                'expiry_date': serializers.ErrorDetail(message, code=code),
            })

    def _apply_costs(
        self, data, *, factor, package_quantity, loose_quantity,
        package_unit_cost, loose_unit_cost,
    ):
        """
        Déduit le coût unitaire du mouvement des prix saisis, et fige ces prix.

        Le marchand peut avoir payé au conditionnement, à l'unité, ou les deux
        dans la même livraison : « 2 cartons à 6 000 et 3 bouteilles à 550 ».
        Le mouvement ne porte qu'un coût unitaire, qui vaut alors « ce que j'ai
        payé divisé par ce que j'ai reçu ». Quand un seul prix est saisi, on
        complète l'autre par conversion et la pondération se réduit exactement
        à la division d'avant.
        """
        from apps.inventory.packaging import PackagingService

        # Un prix nul vaut « non saisi » : le formulaire envoie 0 par défaut, et
        # figer ce zéro ferait croire à un achat gratuit tout en écrasant la
        # pondération. C'est déjà la convention de `perform_create`, qui retombe
        # sur le prix du produit quand le coût saisi est nul.
        package_unit_cost = package_unit_cost or None
        loose_unit_cost = loose_unit_cost or None

        if package_unit_cost is None and loose_unit_cost is None:
            return

        # Prix réellement saisis, avant toute conversion : c'est eux qui rendent
        # l'historique relisible.
        data['input_package_unit_cost'] = package_unit_cost
        data['input_loose_unit_cost'] = loose_unit_cost

        if not factor:
            return

        if package_unit_cost is None:
            package_unit_cost = PackagingService.package_cost_from_unit(
                loose_unit_cost, factor
            )
        if loose_unit_cost is None:
            loose_unit_cost = PackagingService.unit_cost_from_package(
                package_unit_cost, factor
            )

        data['unit_cost'] = PackagingService.blended_unit_cost(
            package_quantity=package_quantity,
            package_cost=package_unit_cost,
            loose_quantity=loose_quantity,
            loose_cost=loose_unit_cost,
            factor=factor,
        )

    def _validate_product_prices(
        self, *, product, movement_type, cost_price, package_cost_price,
        selling_price, wholesale_price,
    ):
        """
        Contrôle la demande de report des prix sur la fiche produit.

        Le refus est une erreur de champ et non un 403 : créer le mouvement
        reste autorisé, seul cet effet de bord optionnel ne l'est pas. Un 403
        afficherait « vous n'avez pas la permission de créer un mouvement », ce
        qui est faux et bloquerait un opérateur qui n'a qu'à décocher la case.
        """
        from apps.core.services import PermissionService
        from apps.products.pricing import ProductPricingService

        if movement_type not in STOCK_IN_MOVEMENT_TYPES:
            raise serializers.ValidationError({
                'update_product_prices': (
                    "Les prix de la fiche produit ne se mettent à jour que sur "
                    "une entrée de stock."
                )
            })

        request = self.context.get('request')
        view = self.context.get('view')
        user = getattr(request, 'user', None)

        # L'ORGANISATION SE LIT D'ABORD DANS LE CONTEXTE, ET C'EST OBLIGATOIRE.
        #
        # Le journal de synchronisation rejoue cet acte SANS `view` : il n'a
        # qu'une requête. En ne résolvant que par la vue, `organization` valait
        # `None` sur ce chemin. `OperationContext` porte l'organisation ; le
        # gestionnaire la pose ici.
        organization = self.context.get('organization') or (
            view.get_organization()
            if view is not None and hasattr(view, 'get_organization')
            else None
        )

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ UN CONTRÔLE DE DROIT QUI IGNORE SUR QUOI IL PORTE REFUSE.        │
        # │                                                                  │
        # │ Il était écrit `if request and organization and not ...` : sans  │
        # │ organisation, le contrôle SAUTAIT au lieu de fermer. C'est ce    │
        # │ qui laissait un caissier retarifer le catalogue depuis son       │
        # │ terminal quand le back-office le lui refusait - le journal       │
        # │ construit ce serializer sans `view`.                             │
        # │                                                                  │
        # │ Le refus reste une ERREUR DE CHAMP, jamais un 403 : créer le     │
        # │ mouvement reste autorisé, et il suffit de décocher la case.      │
        # └──────────────────────────────────────────────────────────────────┘
        if organization is None or user is None:
            raise serializers.ValidationError({
                'update_product_prices': (
                    "Le report des prix sur la fiche produit n'a pas pu être "
                    "vérifié. Décochez la case pour enregistrer le mouvement."
                )
            })
        if not PermissionService.has_permission(user, organization, 'products.edit'):
            raise serializers.ValidationError({
                'update_product_prices': (
                    "Vous n'avez pas la permission de modifier les prix de la "
                    "fiche produit."
                )
            })

        selling_mode = getattr(product, 'selling_mode', 'retail_only')
        prices = ProductPricingService.resolve_and_validate(
            selling_mode=selling_mode,
            units_per_package=getattr(product, 'units_per_package', None),
            cost_price=cost_price,
            package_cost_price=package_cost_price,
            selling_price=selling_price,
            wholesale_price=wholesale_price,
            # Le prix de vente au conditionnement est déjà enregistré sur la
            # fiche : ne pas l'exiger à nouveau à chaque approvisionnement.
            require_wholesale=False,
        )

        # `wholesale_price` garde son sens historique de prix de gros à la pièce
        # en vente au détail seule : l'écraser depuis un approvisionnement y
        # changerait la sémantique en silence.
        if selling_mode == 'retail_only':
            prices.pop('wholesale_price', None)
            prices.pop('package_cost_price', None)
        elif selling_mode == 'wholesale_only':
            prices.pop('selling_price', None)

        if not prices:
            raise serializers.ValidationError({
                'update_product_prices': (
                    "Indiquez au moins un prix à reporter sur la fiche produit."
                )
            })
        return prices

    def create(self, validated_data):
        """Crée le mouvement en extrayant les champs write_only."""
        # Extraire les champs qui ne font pas partie du modèle StockMovement
        validated_data.pop('location', None)
        validated_data.pop('expiry_date', None)
        validated_data.pop('_product_prices', None)

        # Créer le mouvement normalement
        return super().create(validated_data)


# =============================================================================
# STOCK TRANSFER SERIALIZERS
# =============================================================================

class StockTransferItemSerializer(serializers.ModelSerializer):
    """
    Serializer pour les articles de transfert.

    Un transfert se prépare comme il se charge : « 4 cartons + 3 bouteilles ».
    ``quantity_requested`` reste la quantité en unité de détail et continue de
    piloter l'expédition et la réception.
    """

    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    requested_display = serializers.SerializerMethodField()

    class Meta:
        model = StockTransferItem
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'variant', 'batch',
            'quantity_requested', 'quantity_shipped', 'quantity_received',
            'package_quantity', 'loose_quantity', 'packaging_factor',
            'requested_display', 'notes'
        ]
        # ⚠ `batch` en LECTURE SEULE : les lots d'une ligne sont ceux que
        #   l'expédition a pris (`lots.sortir`), jamais une saisie du client.
        read_only_fields = ['id', 'packaging_factor', 'batch']
        extra_kwargs = {'quantity_requested': {'required': False}}

    def get_requested_display(self, obj):
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_quantity(
            obj.product, obj.quantity_requested, obj.loose_quantity
        )

    def validate(self, data):
        """Recompose la quantité demandée à partir de la saisie en contenants."""
        from apps.inventory.packaging import PackagingService

        product = data.get('product') or getattr(self.instance, 'product', None)
        factor = PackagingService.factor(product) if product else None

        packages = data.get('package_quantity')
        loose = data.get('loose_quantity')

        if packages or loose:
            if factor is None:
                raise serializers.ValidationError({
                    'package_quantity': (
                        "Ce produit ne se vend pas par contenant : "
                        "indiquez une quantité simple."
                    )
                })
            packages = packages or Decimal('0.000')
            loose = loose or Decimal('0.000')
            if product.selling_mode == 'wholesale_only' and loose > 0:
                raise serializers.ValidationError({
                    'loose_quantity': (
                        f"{product.name} ne se transfère que par contenant entier."
                    )
                })
            data['package_quantity'] = packages
            data['loose_quantity'] = loose
            data['packaging_factor'] = factor
            data['quantity_requested'] = PackagingService.to_base(
                product, packages, loose
            )

        if not data.get('quantity_requested'):
            raise serializers.ValidationError({
                'quantity_requested': "Indiquez une quantité à transférer."
            })

        return data


class StockTransferListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de transferts."""
    
    source_warehouse_name = serializers.CharField(
        source='source_warehouse.name', read_only=True
    )
    destination_warehouse_name = serializers.CharField(
        source='destination_warehouse.name', read_only=True
    )
    requested_by_name = serializers.CharField(
        source='requested_by.full_name', read_only=True
    )
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    items_count = serializers.SerializerMethodField()
    
    class Meta:
        model = StockTransfer
        fields = [
            'id', 'reference', 'source_warehouse', 'source_warehouse_name',
            'destination_warehouse', 'destination_warehouse_name',
            'status', 'status_display', 'items_count',
            'requested_by', 'requested_by_name',
            'requested_at', 'shipped_at', 'received_at'
        ]
        read_only_fields = ['id', 'reference', 'requested_at']

    def get_items_count(self, obj):
        return obj.items.count()


class StockTransferDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'un transfert."""
    
    source_warehouse_name = serializers.CharField(
        source='source_warehouse.name', read_only=True
    )
    destination_warehouse_name = serializers.CharField(
        source='destination_warehouse.name', read_only=True
    )
    requested_by_name = serializers.CharField(
        source='requested_by.full_name', read_only=True
    )
    approved_by_name = serializers.CharField(
        source='approved_by.full_name', read_only=True
    )
    items = StockTransferItemSerializer(many=True, read_only=True)
    
    class Meta:
        model = StockTransfer
        fields = [
            'id', 'reference',
            'source_warehouse', 'source_warehouse_name',
            'destination_warehouse', 'destination_warehouse_name',
            'status', 'notes',
            'requested_by', 'requested_by_name',
            'approved_by', 'approved_by_name',
            'requested_at', 'shipped_at', 'received_at',
            'items', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']


class StockTransferCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création de transfert."""
    
    items = StockTransferItemSerializer(many=True)
    
    class Meta:
        model = StockTransfer
        fields = [
            'source_warehouse', 'destination_warehouse', 'notes', 'items'
        ]

    def validate(self, data):
        """Valide le transfert."""
        source = data.get('source_warehouse')
        destination = data.get('destination_warehouse')
        
        if source == destination:
            raise serializers.ValidationError({
                'destination_warehouse': "L'entrepôt de destination doit être différent de la source."
            })
        
        items = data.get('items', [])
        if not items:
            raise serializers.ValidationError({
                'items': "Au moins un article est requis."
            })

        # ⚠ REFUSÉ À LA CRÉATION si un article n'est pas disponible à la
        #   DESTINATION : la réception ne rend rien disponible d'office. Le
        #   refus nomme les articles, pour qu'on les rende disponibles là-bas.
        if destination is not None:
            from apps.inventory.assortiment import exiger_disponibles

            exiger_disponibles([i['product'].id for i in items], destination.id)

        return data

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        
        # Générer la référence
        from apps.core.utils import ReferenceGenerator
        organization = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization)
        
        validated_data['reference'] = ReferenceGenerator.generate_transfer_reference(org)
        validated_data['organization'] = org
        validated_data['requested_by'] = self.context['request'].user
        
        transfer = StockTransfer.objects.create(**validated_data)
        
        for item_data in items_data:
            StockTransferItem.objects.create(
                transfer=transfer,
                organization=org,
                **item_data
            )
        
        return transfer


# =============================================================================
# STOCK ADJUSTMENT SERIALIZERS
# =============================================================================

class StockAdjustmentItemSerializer(serializers.ModelSerializer):
    """
    Serializer pour les articles d'ajustement.

    Un produit vendu par contenant se compte comme il se range : « 3 cartons +
    2 bouteilles ». La recomposition vers l'unité de base se fait ici, si bien
    que l'approbation, les écarts et les valorisations continuent de ne
    connaître que ``quantity_counted``.
    """

    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    counted_display = serializers.SerializerMethodField()
    expected_display = serializers.SerializerMethodField()
    difference_display = serializers.SerializerMethodField()
    package_unit_name = serializers.CharField(
        source='product.packaging_unit.name', read_only=True, default=None
    )
    unit_name = serializers.CharField(
        source='product.unit.name', read_only=True, default=None
    )
    package_unit_cost = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, write_only=True
    )

    class Meta:
        model = StockAdjustmentItem
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'variant', 'batch',
            'quantity_counted', 'quantity_expected', 'quantity_difference',
            'counted_package_quantity', 'counted_loose_quantity',
            'expected_loose_quantity',
            'packaging_factor', 'counted_display', 'expected_display',
            'difference_display', 'unit_name', 'package_unit_name',
            'unit_cost', 'package_unit_cost', 'notes'
        ]
        read_only_fields = [
            'id', 'quantity_difference', 'packaging_factor',
            'expected_loose_quantity', 'batch',
        ]
        extra_kwargs = {'quantity_counted': {'required': False}}

    def get_counted_display(self, obj):
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_quantity(
            obj.product, obj.quantity_counted, obj.counted_loose_quantity
        )

    def get_expected_display(self, obj):
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_quantity(
            obj.product, obj.quantity_expected, obj.expected_loose_quantity
        )

    def get_difference_display(self, obj):
        """
        Écart ventilé par canal : « -2 casiers, +5 bouteilles ».

        Un manquant de contenants scellés et un surplus d'unités isolées se
        compensent en unité de base et disparaissent du total ; ventilés, ils
        désignent chacun leur cause.
        """
        return _difference_display(
            obj.product,
            expected_base=obj.quantity_expected,
            expected_loose=obj.expected_loose_quantity,
            counted_packages=obj.counted_package_quantity,
            counted_loose=obj.counted_loose_quantity,
            base_delta=obj.quantity_difference,
            # Le facteur FIGÉ sur la ligne : c'est sous lui qu'on a compté.
            factor=obj.packaging_factor,
        )

    def validate(self, data):
        """Recompose la quantité comptée et le coût unitaire de base."""
        from apps.inventory.packaging import PackagingService

        product = data.get('product') or getattr(self.instance, 'product', None)
        factor = PackagingService.factor(product) if product else None

        packages = data.get('counted_package_quantity')
        loose = data.get('counted_loose_quantity')
        package_unit_cost = data.pop('package_unit_cost', None)

        if packages is not None or loose is not None:
            if factor is None:
                raise serializers.ValidationError({
                    'counted_package_quantity': (
                        "Ce produit ne se vend pas par contenant : "
                        "indiquez une quantité simple."
                    )
                })
            packages = packages or Decimal('0.000')
            loose = loose or Decimal('0.000')
            data['counted_package_quantity'] = packages
            data['counted_loose_quantity'] = loose
            data['packaging_factor'] = factor
            data['quantity_counted'] = PackagingService.to_base(
                product, packages, loose
            )

        if data.get('quantity_counted') is None:
            raise serializers.ValidationError({
                'quantity_counted': "Indiquez la quantité comptée."
            })

        if package_unit_cost is not None:
            if factor is None:
                raise serializers.ValidationError({
                    'package_unit_cost': "Ce produit ne se vend pas par contenant."
                })
            data['unit_cost'] = (
                Decimal(package_unit_cost) / factor
            ).quantize(Decimal('0.01'))

        return data


class StockAdjustmentListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes d'ajustements."""
    
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)
    adjustment_type_display = serializers.CharField(
        source='get_adjustment_type_display', read_only=True
    )
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    items_count = serializers.SerializerMethodField()
    
    class Meta:
        model = StockAdjustment
        fields = [
            'id', 'reference', 'warehouse', 'warehouse_name',
            'adjustment_type', 'adjustment_type_display',
            'status', 'status_display', 'items_count',
            'created_by', 'created_by_name',
            'created_at'
        ]
        read_only_fields = ['id', 'reference', 'created_at']

    def get_items_count(self, obj):
        return obj.items.count()


class StockAdjustmentDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'un ajustement."""
    
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)
    approved_by_name = serializers.CharField(source='approved_by.full_name', read_only=True)
    items = StockAdjustmentItemSerializer(many=True, read_only=True)
    total_difference = serializers.SerializerMethodField()
    
    class Meta:
        model = StockAdjustment
        fields = [
            'id', 'reference', 'warehouse', 'warehouse_name',
            'adjustment_type', 'status', 'reason',
            'created_by', 'created_by_name',
            'approved_by', 'approved_by_name', 'approved_at',
            'items', 'total_difference',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def get_total_difference(self, obj):
        """Calcule la différence totale en valeur."""
        total = sum(
            item.quantity_difference * item.unit_cost
            for item in obj.items.all()
        )
        return str(total)


class StockAdjustmentCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création d'ajustement."""
    
    items = StockAdjustmentItemSerializer(many=True)
    
    class Meta:
        model = StockAdjustment
        fields = ['warehouse', 'adjustment_type', 'reason', 'items']

    def validate(self, data):
        items = data.get('items', [])
        if not items:
            raise serializers.ValidationError({
                'items': "Au moins un article est requis."
            })
        if data.get('warehouse') is not None:
            from apps.inventory.assortiment import exiger_disponibles

            exiger_disponibles([i['product'].id for i in items], data['warehouse'].id)
        return data

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        
        from apps.core.utils import ReferenceGenerator
        organization = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization)
        
        validated_data['reference'] = ReferenceGenerator.generate_adjustment_reference(org)
        validated_data['organization'] = org
        validated_data['created_by'] = self.context['request'].user
        
        adjustment = StockAdjustment.objects.create(**validated_data)

        # Part vrac du stock théorique, relevée en UNE requête sur l'entrepôt
        # visé : c'est elle qui permet d'afficher plus tard l'attendu tel qu'il
        # se présentait en rayon plutôt qu'un partage recalculé au facteur.
        product_ids = [item['product'].id for item in items_data if item.get('product')]
        loose_by_product = dict(
            Stock.objects.filter(
                organization=org,
                warehouse=adjustment.warehouse,
                product_id__in=product_ids,
            ).values_list('product_id', 'loose_quantity')
        )

        for item_data in items_data:
            # Calculer la différence
            item_data['quantity_difference'] = (
                item_data['quantity_counted'] - item_data['quantity_expected']
            )
            product = item_data.get('product')
            if product is not None:
                item_data['expected_loose_quantity'] = loose_by_product.get(product.id)
            StockAdjustmentItem.objects.create(
                adjustment=adjustment,
                organization=org,
                **item_data
            )
        
        return adjustment


# =============================================================================
# INVENTORY SESSION SERIALIZERS
# =============================================================================

class InventoryCountSerializer(serializers.ModelSerializer):
    """Serializer pour les lignes de comptage d'inventaire."""
    
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    product_category_name = serializers.SerializerMethodField()
    variant_name = serializers.CharField(source='variant.name', read_only=True, default=None)
    counted_by_name = serializers.SerializerMethodField()
    unit_name = serializers.SerializerMethodField()
    package_unit_name = serializers.CharField(
        source='product.packaging_unit.name', read_only=True, default=None
    )
    expected_display = serializers.SerializerMethodField()
    counted_display = serializers.SerializerMethodField()
    difference_display = serializers.SerializerMethodField()

    class Meta:
        model = InventoryCount
        fields = [
            'id', 'session', 'product', 'product_name', 'product_sku',
            'product_category_name', 'variant', 'variant_name',
            'quantity_expected', 'quantity_counted', 'quantity_difference',
            'expected_loose_quantity', 'counted_package_quantity',
            'counted_loose_quantity', 'packaging_factor',
            'expected_display', 'counted_display', 'difference_display',
            'package_unit_name',
            'unit_cost', 'difference_value',
            'is_counted', 'counted_by', 'counted_by_name', 'counted_at',
            'unit_name', 'notes',
        ]
        read_only_fields = [
            'id', 'session', 'product', 'variant',
            'quantity_expected', 'quantity_difference', 'difference_value',
            'unit_cost',
        ]

    def get_product_category_name(self, obj):
        if obj.product.category:
            return obj.product.category.name
        return None

    def get_counted_by_name(self, obj):
        if obj.counted_by:
            return obj.counted_by.full_name or obj.counted_by.email
        return None

    def get_unit_name(self, obj):
        if obj.product.unit:
            return obj.product.unit.symbol
        return None

    def get_expected_display(self, obj):
        """Attendu en clair : « 3 paquets + 1 bouteille »."""
        from apps.inventory.packaging import PackagingService

        return PackagingService.format_quantity(
            obj.product, obj.quantity_expected, obj.expected_loose_quantity
        )

    def get_counted_display(self, obj):
        from apps.inventory.packaging import PackagingService

        if not obj.is_counted:
            return None
        return PackagingService.format_quantity(
            obj.product, obj.quantity_counted, obj.counted_loose_quantity
        )

    def get_difference_display(self, obj):
        """Écart ventilé par canal : « -2 casiers, +5 bouteilles »."""
        if not obj.is_counted:
            return None
        return _difference_display(
            obj.product,
            expected_base=obj.quantity_expected,
            expected_loose=obj.expected_loose_quantity,
            counted_packages=obj.counted_package_quantity,
            counted_loose=obj.counted_loose_quantity,
            base_delta=obj.quantity_difference,
            # Le facteur FIGÉ sur la ligne : c'est sous lui qu'on a compté.
            factor=obj.packaging_factor,
        )


class InventorySessionListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de sessions d'inventaire."""
    
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    scope_type_display = serializers.CharField(source='get_scope_type_display', read_only=True)
    progress_percentage = serializers.FloatField(read_only=True)
    items_total = serializers.IntegerField(read_only=True)
    items_counted = serializers.IntegerField(read_only=True)
    items_with_difference = serializers.IntegerField(read_only=True)
    
    class Meta:
        model = InventorySession
        fields = [
            'id', 'reference', 'name', 'warehouse', 'warehouse_name',
            'scope_type', 'scope_type_display',
            'status', 'status_display', 'is_stock_locked',
            'progress_percentage', 'items_total', 'items_counted', 'items_with_difference',
            'total_expected_quantity', 'total_counted_quantity',
            'total_difference_quantity', 'total_difference_value',
            'created_by', 'created_by_name',
            'started_at', 'completed_at', 'validated_at',
            'created_at',
        ]
        read_only_fields = ['id', 'reference', 'created_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.full_name or obj.created_by.email
        return None


class InventorySessionDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'une session d'inventaire."""
    
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    validated_by_name = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    scope_type_display = serializers.CharField(source='get_scope_type_display', read_only=True)
    progress_percentage = serializers.FloatField(read_only=True)
    items_total = serializers.IntegerField(read_only=True)
    items_counted = serializers.IntegerField(read_only=True)
    items_with_difference = serializers.IntegerField(read_only=True)
    counts = InventoryCountSerializer(many=True, read_only=True)
    category_names = serializers.SerializerMethodField()
    product_names = serializers.SerializerMethodField()
    
    class Meta:
        model = InventorySession
        fields = [
            'id', 'reference', 'name', 'warehouse', 'warehouse_name',
            'scope_type', 'scope_type_display',
            'status', 'status_display', 'is_stock_locked',
            'notes',
            'progress_percentage', 'items_total', 'items_counted', 'items_with_difference',
            'total_expected_quantity', 'total_counted_quantity',
            'total_difference_quantity', 'total_difference_value',
            'counts', 'category_names', 'product_names',
            'created_by', 'created_by_name',
            'validated_by', 'validated_by_name',
            'started_at', 'completed_at', 'validated_at',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.full_name or obj.created_by.email
        return None

    def get_validated_by_name(self, obj):
        if obj.validated_by:
            return obj.validated_by.full_name or obj.validated_by.email
        return None

    def get_category_names(self, obj):
        return list(obj.categories.values_list('name', flat=True))

    def get_product_names(self, obj):
        return list(obj.products.values_list('name', flat=True))


class InventorySessionCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création d'une session d'inventaire."""
    
    category_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )
    product_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )
    name = serializers.CharField(required=False, allow_blank=True)
    
    class Meta:
        model = InventorySession
        fields = ['name', 'warehouse', 'scope_type', 'notes', 'category_ids', 'product_ids']

    def validate(self, data):
        scope_type = data.get('scope_type', 'full')
        category_ids = data.get('category_ids', [])
        product_ids = data.get('product_ids', [])
        
        if scope_type == 'category' and not category_ids:
            raise serializers.ValidationError({
                'category_ids': "Au moins une catégorie est requise pour un inventaire par catégorie."
            })
        
        if scope_type == 'product' and not product_ids:
            raise serializers.ValidationError({
                'product_ids': "Au moins un produit est requis pour un inventaire par produit."
            })
        
        # Check warehouse has stock
        warehouse = data.get('warehouse')
        organization = self.context['request'].headers.get('X-Organization-ID')

        if scope_type == 'product' and product_ids:
            available_product_ids = set(
                Stock.objects.filter(
                    organization_id=organization,
                    warehouse=warehouse,
                    product_id__in=product_ids,
                    variant__isnull=True,
                    quantity__gt=F('reserved_quantity'),
                ).values_list('product_id', flat=True).distinct()
            )
            if any(pid not in available_product_ids for pid in product_ids):
                raise serializers.ValidationError({
                    'product_ids': (
                        "Certains produits sélectionnés n'ont pas de stock disponible "
                        "dans l'entrepôt choisi."
                    )
                })

        if scope_type == 'category' and category_ids:
            valid_category_ids = set(
                Category.objects.filter(
                    organization_id=organization,
                    id__in=category_ids,
                    is_deleted=False,
                ).values_list('id', flat=True)
            )
            invalid_selection = [
                cid for cid in category_ids if cid not in valid_category_ids
            ]
            if invalid_selection:
                raise serializers.ValidationError({
                    'category_ids': (
                        "Certaines catégories sélectionnées sont invalides pour cette organisation."
                    )
                })

            available_category_ids = set(
                Stock.objects.filter(
                    organization_id=organization,
                    warehouse=warehouse,
                    product__category_id__in=category_ids,
                    quantity__gt=F('reserved_quantity'),
                    product__is_deleted=False,
                ).values_list('product__category_id', flat=True).distinct()
            )
            if any(cid not in available_category_ids for cid in category_ids):
                raise serializers.ValidationError({
                    'category_ids': (
                        "Certaines catégories sélectionnées n'ont aucun produit en stock "
                        "disponible dans l'entrepôt choisi."
                    )
                })
        
        has_stock = Stock.objects.filter(
            organization_id=organization,
            warehouse=warehouse,
            quantity__gt=F('reserved_quantity'),
        ).exists()
        if not has_stock:
            raise serializers.ValidationError({
                'warehouse': "Cet entrepôt ne contient aucun produit en stock."
            })
        
        # Check no active inventory session for same warehouse
        active_sessions = InventorySession.objects.filter(
            organization_id=organization,
            warehouse=warehouse,
            status__in=['in_progress', 'review'],
            is_deleted=False,
        )
        if active_sessions.exists():
            raise serializers.ValidationError({
                'warehouse': "Un inventaire est déjà en cours pour cet entrepôt."
            })
        
        return data

    def create(self, validated_data):
        category_ids = validated_data.pop('category_ids', [])
        product_ids = validated_data.pop('product_ids', [])
        
        from apps.core.utils import ReferenceGenerator
        organization_id = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization_id)
        
        validated_data['reference'] = ReferenceGenerator.generate_inventory_reference(org)
        validated_data['organization'] = org
        validated_data['created_by'] = self.context['request'].user
        
        # Auto-generate name from date if not provided
        if not validated_data.get('name'):
            # Le jour du MARCHAND : en UTC, un inventaire ouvert après 23 h à
            # Kinshasa portait la date du lendemain dans son nom.
            validated_data['name'] = f"Inventaire du {timezone.localdate():%d/%m/%Y}"
        
        session = InventorySession.objects.create(**validated_data)
        
        if category_ids:
            session.categories.set(category_ids)
        if product_ids:
            session.products.set(product_ids)
        
        return session
