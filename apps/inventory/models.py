import logging

from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator
from decimal import Decimal
from apps.core.models import TenantModel, TenantSoftDeleteModel, SyncableModel
from apps.core.managers import TenantSoftDeleteManager
from apps.core.clock import maintenant


logger = logging.getLogger(__name__)


class Warehouse(TenantSoftDeleteModel):
    """
    Storage locations for inventory.
    Can be linked to branches or standalone.
    """
    
    name = models.CharField(max_length=255)
    code = models.CharField(max_length=50)
    
    branch = models.ForeignKey(
        'organizations.Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='warehouses'
    )
    
    address = models.TextField(blank=True)
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='managed_warehouses'
    )
    
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    
    # ⚠ Ne décide plus rien : aucun entrepôt ne vend à découvert. La colonne
    # reste le temps que les terminaux ne la lisent plus (lot E10), forcée à
    # faux par `inventory/0021` et fermée à toute écriture.
    allow_negative_stock = models.BooleanField(default=False, editable=False)

    # ┌──────────────────────────────────────────────────────────────────────┐
    # │ L'EN-TÊTE DU TICKET DÉMÉNAGE DU COMPTOIR AU DÉPÔT.                   │
    # │                                                                      │
    # │ Il se réglait par CAISSE (`Register.receipt_header`), parce que      │
    # │ c'était la caisse qui imprimait. Elle disparaît ; le dépôt reste, et │
    # │ c'est lui qui désigne désormais l'établissement physique dont le     │
    # │ papier porte l'adresse. Ce qui était réglé sur les comptoirs est     │
    # │ repris par `inventory/0026`.                                         │
    # │                                                                      │
    # │ Vide, l'en-tête de l'ORGANISATION s'applique : ces deux champs       │
    # │ COMPLÈTENT, ils n'écrasent pas - c'est la règle déjà posée le        │
    # │ 2026-08-26, quand `receipt_header` écrasait le bloc d'identité.      │
    # └──────────────────────────────────────────────────────────────────────┘
    receipt_header = models.TextField(
        blank=True, help_text="S'ajoute à l'en-tête de l'établissement sur les tickets de ce dépôt.")
    receipt_footer = models.TextField(
        blank=True, help_text="S'ajoute au pied de page des tickets de ce dépôt.")

    objects = TenantSoftDeleteManager()

    class Meta:
        db_table = 'warehouses'
        indexes = [
            models.Index(fields=['organization', 'is_active']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'code'],
                condition=models.Q(is_deleted=False),
                name='unique_warehouse_code_per_org'
            ),
            # UN principal par établissement : c'est lui qu'on donne d'office à
            # un membre nouveau. Le désigner passe par `designer_principal`, qui
            # retire le titre aux autres AVANT de le poser.
            models.UniqueConstraint(
                fields=['organization'],
                condition=models.Q(is_default=True, is_deleted=False),
                name='un_seul_entrepot_principal_par_org',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"


class StockLocation(TenantModel):
    """
    Specific locations within a warehouse.
    E.g., Aisle A, Shelf 1, Bin 3.
    """
    
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='locations'
    )
    name = models.CharField(max_length=255)
    code = models.CharField(max_length=50)
    
    parent = models.ForeignKey(
        'self',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='children'
    )
    
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = 'stock_locations'
        unique_together = ['warehouse', 'code']

    def __str__(self):
        return f"{self.warehouse.name} - {self.name}"


class Stock(TenantModel):
    """
    Current stock levels per product/variant/warehouse.
    This is the source of truth for inventory.
    """
    
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE,
        related_name='stocks'
    )
    variant = models.ForeignKey(
        'products.ProductVariant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='stocks'
    )
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='stocks'
    )
    location = models.ForeignKey(
        StockLocation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='stocks'
    )
    
    quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    reserved_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    package_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000'),
        help_text=(
            "Conditionnements encore scellés réellement présents (casiers, "
            "cartons). Compteur à part entière, pas une division de "
            "`quantity` : c'est ce qui permet de refuser une vente en gros "
            "quand il ne reste que des unités déjà sorties d'un emballage. "
            "Sans objet pour les produits vendus au détail uniquement."
        )
    )
    loose_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000'),
        help_text=(
            "Unités hors emballage scellé (bouteilles à la pièce), pour les "
            "produits vendus en gros et au détail. Alimentée par les "
            "déconditionnements et les entrées saisies à l'unité. Sans objet "
            "pour les produits vendus au détail uniquement."
        )
    )

    avg_cost = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00')
    )

    last_counted_at = models.DateTimeField(null=True, blank=True)
    last_movement_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'stocks'
        unique_together = ['product', 'variant', 'warehouse', 'location']
        indexes = [
            # Index du tirage de synchronisation. L'ordre `(organisation,
            # updated_at, id)` est celui de la pagination par curseur : sans lui,
            # chaque page fait un balayage complet suivi d'un tri.
            models.Index(fields=['organization', 'updated_at', 'id']),
            models.Index(fields=['organization', 'product']),
            models.Index(fields=['warehouse']),
            # Requêtes de stock à périmètre entrepôt (POS, valeur de stock,
            # niveaux) filtrant org + warehouse.
            models.Index(
                fields=['organization', 'warehouse'],
                name='stock_org_warehouse_idx',
            ),
        ]

    def __str__(self):
        return f"{self.product.name} @ {self.warehouse.name}: {self.quantity}"

    @property
    def available_quantity(self):
        """Quantity available for sale (excluding reserved)."""
        return self.quantity - self.reserved_quantity

    @property
    def effective_cost(self):
        """
        Coût unitaire retenu pour valoriser ce stock.

        Le coût moyen pondéré de l'entrepôt fait foi : c'est l'argent réellement
        immobilisé, réception après réception. On ne retombe sur le prix d'achat
        catalogue du produit que pour un stock jamais approvisionné, dont
        l'``avg_cost`` vaut encore zéro.
        """
        if self.avg_cost and self.avg_cost > 0:
            return self.avg_cost
        return self.product.cost_price or Decimal('0.00')

    @property
    def stock_value(self):
        """Valeur du stock au coût, dans la devise principale de l'organisation."""
        return self.quantity * self.effective_cost

    @staticmethod
    def unit_cost_expression():
        """
        `effective_cost`, exprimé en SQL, pour valoriser un lot de stocks en
        UNE requête au lieu d'hydrater chaque ligne.

        Existe pour que la règle « ``avg_cost`` s'il est renseigné, sinon le
        prix d'achat catalogue » n'ait qu'une seule écriture. Elle en avait
        trois : la propriété Python ci-dessus, une agrégation recopiée dans le
        tableau de bord des organisations, et `reports/summary` qui, lui,
        valorisait au seul ``product.cost_price``. Le même stock s'affichait
        donc à deux valeurs différentes selon l'écran ouvert.
        """
        from django.db.models import Case, DecimalField, F, Value, When
        from django.db.models.functions import Coalesce

        return Case(
            When(avg_cost__gt=0, then=F('avg_cost')),
            default=Coalesce(F('product__cost_price'), Value(Decimal('0'))),
            output_field=DecimalField(max_digits=20, decimal_places=4),
        )

    @classmethod
    def total_value_expression(cls):
        """
        La valeur d'UNE ligne de stock, en expression de base.

        Exportée pour que l'agrégat GROUPÉ par entrepôt (rapport financier par
        dépôt) la consomme aussi : recopier `quantity * unit_cost_expression()`
        ferait sortir le même stock à deux valeurs selon l'écran, ce que ce
        dépôt a déjà payé une fois.
        """
        from django.db.models import DecimalField, ExpressionWrapper, F

        return ExpressionWrapper(
            F('quantity') * cls.unit_cost_expression(),
            output_field=DecimalField(max_digits=24, decimal_places=4),
        )

    @classmethod
    def valeur_par_entrepot(cls):
        """
        La valeur du stock d'un entrepôt, en sous-requête à poser sur `Warehouse`.

        ⚠ La liste des entrepôts hydratait chaque ligne de stock de chaque
        entrepôt pour sommer en Python : quinze mille objets pour 5 000
        articles sur trois dépôts, à chaque ouverture de la page Stock. Même
        règle que `total_value_for`, en une seule requête pour toute la liste.
        """
        from django.db.models import DecimalField, OuterRef, Subquery, Sum, Value
        from django.db.models.functions import Coalesce

        par_entrepot = (
            cls.objects.filter(warehouse=OuterRef('pk'))
            .order_by()
            .values('warehouse')
            .annotate(v=Sum(cls.total_value_expression()))
            .values('v')
        )
        sortie = DecimalField(max_digits=24, decimal_places=4)
        return Coalesce(Subquery(par_entrepot, output_field=sortie), Value(Decimal('0')), output_field=sortie)

    @classmethod
    def total_value_for(cls, queryset):
        """Valeur totale d'un ensemble de stocks, agrégée en base."""
        from django.db.models import Sum

        return queryset.aggregate(v=Sum(cls.total_value_expression()))['v'] or Decimal('0')

    @staticmethod
    def sale_value_expression():
        """
        La valeur d'UNE ligne de stock au PRIX DE VENTE, en expression de base.

        ┌──────────────────────────────────────────────────────────────────┐
        │ CE QUE LE STOCK RAPPORTERAIT, CANAL PAR CANAL.                  │
        │                                                                  │
        │ - détail seul : quantité × prix de détail ;                      │
        │ - gros seul : quantité × prix de gros ÷ contenu du contenant ;   │
        │ - gros et détail : contenants scellés au prix de gros, et le     │
        │   vrac (quantité − scellés × contenu) au prix de détail.         │
        │                                                                  │
        │ Sans prix de gros (ou sans contenu ≥ 2), tout se vend au détail. │
        └──────────────────────────────────────────────────────────────────┘

        ⚠ Pour un article vendu au détail seul, `wholesale_price` est un prix
        de gros INDICATIF à la pièce : il n'entre jamais ici.
        ⚠ Le prix de détail est celui de la variante quand elle en porte un.
        ⚠ Le catalogue est en devise principale : aucune conversion.

        Le miroir du terminal est `src/data/valorisation.ts`, sur les MÊMES cas
        (`apps/inventory/tests/test_valeur_de_vente.py`).
        """
        from django.db.models import Case, DecimalField, ExpressionWrapper, F, Q, Value, When
        from django.db.models.functions import Cast, Coalesce

        sortie = DecimalField(max_digits=24, decimal_places=4)
        detail = Coalesce(
            F('variant__selling_price'), F('product__selling_price'), Value(Decimal('0')),
            output_field=sortie,
        )
        contenu = Cast(F('product__units_per_package'), sortie)
        en_gros = Q(product__units_per_package__gte=2, product__wholesale_price__gt=0)
        return Case(
            When(
                en_gros & Q(product__selling_mode='wholesale_only'),
                then=ExpressionWrapper(
                    F('quantity') * F('product__wholesale_price') / contenu, output_field=sortie,
                ),
            ),
            When(
                en_gros & Q(product__selling_mode='wholesale_and_retail'),
                then=ExpressionWrapper(
                    F('package_quantity') * F('product__wholesale_price')
                    + (F('quantity') - F('package_quantity') * contenu) * detail,
                    output_field=sortie,
                ),
            ),
            default=ExpressionWrapper(F('quantity') * detail, output_field=sortie),
            output_field=sortie,
        )

    @classmethod
    def totaux_valorises(cls, queryset):
        """
        La valeur d'un ensemble de stocks au prix d'achat ET au prix de vente,
        en UN agrégat : `{'achat': Decimal, 'vente': Decimal}`.
        """
        from django.db.models import Sum

        sommes = queryset.order_by().aggregate(
            achat=Sum(cls.total_value_expression()),
            vente=Sum(cls.sale_value_expression()),
        )
        return {
            'achat': sommes['achat'] or Decimal('0'),
            'vente': sommes['vente'] or Decimal('0'),
        }

    @classmethod
    def valeur_vente_par_entrepot(cls):
        """`valeur_par_entrepot`, au prix de vente."""
        from django.db.models import DecimalField, OuterRef, Subquery, Sum, Value
        from django.db.models.functions import Coalesce

        par_entrepot = (
            cls.objects.filter(warehouse=OuterRef('pk'))
            .order_by()
            .values('warehouse')
            .annotate(v=Sum(cls.sale_value_expression()))
            .values('v')
        )
        sortie = DecimalField(max_digits=24, decimal_places=4)
        return Coalesce(Subquery(par_entrepot, output_field=sortie), Value(Decimal('0')), output_field=sortie)

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError

        # Partage scellé / vrac réaligné en premier : c'est lui qui fixe
        # `quantity` pour un produit conditionné, la validation qui suit doit
        # donc porter sur la valeur définitive. On corrige silencieusement au
        # lieu de lever - ce `save()` est sur le chemin de tous les écrivains de
        # stock, dont certains ignorent le conditionnement (sync mobile,
        # scripts de reprise) ; une exception ici ferait tomber des flux qui
        # fonctionnent. Un partage incohérent est une imprécision d'affichage,
        # jamais une raison de refuser une vente.
        from apps.inventory.packaging import PackagingService

        before = (self.quantity, self.package_quantity, self.loose_quantity)
        PackagingService.reconcile(self)

        # Une écriture ciblée ne doit pas laisser en base un partage que la
        # réconciliation vient de corriger en mémoire : on élargit
        # `update_fields` plutôt que d'écrire une incohérence.
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and before != (
            self.quantity, self.package_quantity, self.loose_quantity
        ):
            kwargs['update_fields'] = set(update_fields) | {
                'quantity', 'package_quantity', 'loose_quantity',
            }

        # ┌──────────────────────────────────────────────────────────────┐
        # │ FILET : AUCUNE BAISSE NE PASSE SOUS ZÉRO.                    │
        # │                                                              │
        # │ Chaque sortie contrôle son stock (`exiger_disponible`) ; ce   │
        # │ filet rattrape celle qui l'aurait sauté. Il levait une        │
        # │ `ValidationError` Django, qui n'est pas une erreur DRF : 500  │
        # │ au back-office. `StockInsuffisant` est un 400 nommé.          │
        # │                                                              │
        # │ ⚠ IL NE REFUSE QU'UNE BAISSE. Un rayon déjà négatif, laissé   │
        # │ par l'ancien découvert, doit pouvoir remonter : sinon ni une  │
        # │ réception ni la reprise (`reparer_stocks_negatifs`) n'y       │
        # │ feraient plus rien entrer. La quantité précédente n'est relue │
        # │ que dans ce cas anormal, jamais sur le chemin ordinaire.      │
        # └──────────────────────────────────────────────────────────────┘
        if self.quantity < 0:
            precedente = None
            if self.pk is not None and not self._state.adding:
                precedente = (
                    type(self)._base_manager.filter(pk=self.pk)
                    .values_list('quantity', flat=True).first()
                )
            if precedente is None or self.quantity < precedente:
                from apps.core.exceptions import StockInsuffisant

                raise StockInsuffisant(
                    f"Stock insuffisant pour {self.product.name} dans l'entrepôt "
                    f"{self.warehouse.name} : la sortie dépasse ce que le rayon contient."
                )

        if self.reserved_quantity < 0:
            raise ValidationError({
                'reserved_quantity': "La quantité réservée ne peut pas être négative."
            })

        self._garder_l_assortiment()
        super().save(*args, **kwargs)
        self._charge_initiale = (self.quantity, self.reserved_quantity)

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if 'quantity' in field_names and 'reserved_quantity' in field_names:
            instance._charge_initiale = (instance.quantity, instance.reserved_quantity)
        return instance

    def _garder_l_assortiment(self):
        """
        FILET : une ligne de stock non nulle n'existe que dans un entrepôt où
        l'article est disponible (`apps/inventory/assortiment.py`).

        Chaque entrée REFUSE en amont un article non disponible, et chaque remise
        corrective le rétablit d'office. Ce filet rattrape le chemin qui aurait
        oublié l'un et l'autre (une commande, une reprise, l'admin Django).

        ⚠ IL RÉPARE, IL NE REFUSE PAS : ce `save()` est sur le chemin de tous les
          écrivains de stock, et lever ici ferait échouer après coup un flux que
          personne n'a décidé de refuser. L'article est rendu disponible et le
          geste est tracé (origine `filet`), pour qu'on retrouve le chemin fautif.

        Aucune requête sur le chemin ordinaire : seul le passage de (0, 0) à une
        valeur non nulle déclenche la vérification, une fois.
        """
        zero = Decimal('0')
        if self.quantity == zero and self.reserved_quantity == zero:
            return
        if self._state.adding or self.pk is None:
            avant = (zero, zero)
        else:
            avant = getattr(self, '_charge_initiale', None)
        if avant is not None and avant != (zero, zero):
            return

        from apps.inventory.assortiment import est_disponible, rendre_disponible
        from apps.inventory.models import ProductAvailabilityEvent

        if est_disponible(self.product_id, self.warehouse_id):
            return
        logger.warning(
            "Stock enregistré hors assortiment (article %s, entrepôt %s) : rendu disponible d'office.",
            self.product_id, self.warehouse_id,
        )
        rendre_disponible(
            self.organization_id, [self.product_id], [self.warehouse_id],
            origine=ProductAvailabilityEvent.Origine.FILET,
        )


class StockBatch(TenantModel):
    """
    Batch/lot tracking for products.
    Tracks expiry dates and batch numbers.
    """
    
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE,
        related_name='batches'
    )
    variant = models.ForeignKey(
        'products.ProductVariant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='batches'
    )
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='batches'
    )
    location = models.ForeignKey(
        StockLocation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='batches'
    )
    
    batch_number = models.CharField(max_length=100)
    
    quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    
    cost_price = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00')
    )
    
    manufacturing_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True, db_index=True)
    
    #: Heure de la RÉCEPTION du lot. Voir `apps.core.clock`.
    received_at = models.DateTimeField(default=maintenant, editable=False)
    
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'stock_batches'
        unique_together = ['product', 'variant', 'warehouse', 'batch_number']
        indexes = [
            models.Index(fields=['expiry_date']),
            models.Index(fields=['batch_number']),
        ]

    def __str__(self):
        return f"{self.product.name} - Batch {self.batch_number}"

    @property
    def is_expired(self):
        from django.utils import timezone
        if self.expiry_date:
            return self.expiry_date < timezone.localdate()
        return False

    def clean(self):
        """
        Valide la cohérence des dates :
        - ``manufacturing_date <= expiry_date`` quand les deux sont fournies.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError

        super().clean()

        if (
            self.manufacturing_date
            and self.expiry_date
            and self.manufacturing_date > self.expiry_date
        ):
            raise DjangoValidationError({
                'expiry_date': (
                    "La date d'expiration doit être postérieure ou égale à la "
                    "date de fabrication."
                )
            })

    def save(self, *args, **kwargs):
        # Filet de sécurité : valider même quand le caller n'appelle pas
        # full_clean (ORM direct, scripts d'import, admin).
        self.clean()
        super().save(*args, **kwargs)


class StockBatchEntry(TenantModel):
    """
    Une ligne du REGISTRE des lots : toute variation de `StockBatch.quantity`.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LES LOTS NE DISAIENT PLUS LA VÉRITÉ, ET RIEN NE PERMETTAIT DE LE VOIR.   │
    │                                                                          │
    │ Seules les entrées de stock et les ventes touchaient aux lots : un       │
    │ transfert laissait ses lots à la source, une annulation de vente ne les  │
    │ recréditait pas, un ajustement les ignorait. Un lot périmé gardait sa    │
    │ quantité pour toujours, et l'alerte désignait une marchandise partie.    │
    │                                                                          │
    │ Deux invariants, tenus par `apps.inventory.lots`, seul écrivain :        │
    │   1. Σ registre d'un lot = sa quantité ;                                 │
    │   2. Σ lots (article, variante, entrepôt) ≤ Σ `Stock.quantity`.          │
    │ L'écart du second est le stock SANS DATE connue.                         │
    └──────────────────────────────────────────────────────────────────────────┘

    `line_id` désigne la LIGNE du document (vente, transfert, réception,
    retour fournisseur) : c'est par elle qu'une contrepassation retrouve ce
    que la sortie d'origine a pris. ⚠ Le mouvement ne suffit pas : un
    transfert peut porter deux fois le même article.
    """

    class Kind(models.TextChoices):
        ENTREE = 'entree', 'Entrée'
        SORTIE = 'sortie', 'Sortie'
        CONTREPASSATION = 'contrepassation', 'Contrepassation'
        DATATION = 'datation', 'Date renseignée'
        CORRECTION = 'correction', 'Correction'
        REPRISE = 'reprise', 'Reprise'

    batch = models.ForeignKey(
        StockBatch, on_delete=models.PROTECT, related_name='entries',
    )
    stock_movement = models.ForeignKey(
        'inventory.StockMovement', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='batch_entries',
    )
    line_id = models.UUIDField(null=True, blank=True, db_index=True)
    reverses = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True,
        related_name='reversals',
    )
    #: Signée : positive à l'entrée, négative à la sortie.
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    #: Anciennes et nouvelles valeurs d'une correction, tolérance d'un ancien
    #: terminal, identifiant de l'opération du journal.
    data = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='+',
    )
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'stock_batch_entries'
        ordering = ['created_at', 'id']
        indexes = [
            models.Index(fields=['batch', 'created_at']),
            models.Index(fields=['line_id', 'kind']),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} {self.quantity} ({self.batch_id})"


class StockMovement(TenantModel, SyncableModel):
    """
    Records all stock movements for audit trail.
    Every change in stock creates a movement record.
    """
    
    class MovementType(models.TextChoices):
        PURCHASE = 'purchase', 'Achat'
        SALE = 'sale', 'Vente'
        RETURN_IN = 'return_in', 'Retour client'
        RETURN_OUT = 'return_out', 'Retour fournisseur'
        TRANSFER_IN = 'transfer_in', 'Transfert entrant'
        TRANSFER_OUT = 'transfer_out', 'Transfert sortant'
        ADJUSTMENT_IN = 'adjustment_in', 'Ajustement positif'
        ADJUSTMENT_OUT = 'adjustment_out', 'Ajustement négatif'
        DAMAGE = 'damage', 'Dommage/Perte'
        EXPIRED = 'expired', 'Périmé'
        INITIAL = 'initial', 'Stock initial'
        PRODUCTION_IN = 'production_in', 'Production entrante'
        PRODUCTION_OUT = 'production_out', 'Production sortante'
        UNPACK = 'unpack', 'Déconditionnement'

    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE,
        related_name='movements'
    )
    variant = models.ForeignKey(
        'products.ProductVariant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='movements'
    )
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='movements'
    )
    batch = models.ForeignKey(
        StockBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='movements'
    )
    
    movement_type = models.CharField(max_length=20, choices=MovementType.choices)
    
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    unit_cost = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00')
    )
    
    quantity_before = models.DecimalField(max_digits=15, decimal_places=3)
    quantity_after = models.DecimalField(max_digits=15, decimal_places=3)

    # Saisie d'origine, pour que l'historique reste lisible par un humain :
    # « 10 paquets + 5 bouteilles » plutôt que « 125 ». `quantity` reste la
    # quantité en unité de base et fait toujours foi pour le calcul du stock.
    # Un mouvement `unpack` porte `quantity = 0` (le total ne bouge pas, seul
    # le partage scellé/vrac change) et `input_package_quantity = k`.
    input_package_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    input_loose_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    packaging_factor = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Nombre d'unités par conditionnement au moment du mouvement."
    )

    # Prix d'achat tels qu'ils ont été saisis, pour la même raison que les
    # quantités ci-dessus : `unit_cost` est une moyenne pondérée, opération
    # irréversible. De « 505,56 » personne ne retrouve « 2 cartons à 6 000 +
    # 3 bouteilles à 550 ». `null` signifie « non saisi », à distinguer d'un
    # prix nul.
    input_package_unit_cost = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Prix d'achat d'un conditionnement, tel que saisi."
    )
    input_loose_unit_cost = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Prix d'achat d'une unité de détail, tel que saisi."
    )

    reference_type = models.CharField(max_length=50, blank=True)
    reference_id = models.UUIDField(null=True, blank=True)
    
    notes = models.TextField(blank=True)
    
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='stock_movements'
    )

    class Meta:
        db_table = 'stock_movements'
        ordering = ['-created_at']
        indexes = [
            # Index du tirage de synchronisation. L'ordre `(organisation,
            # updated_at, id)` est celui de la pagination par curseur : sans lui,
            # chaque page fait un balayage complet suivi d'un tri.
            models.Index(fields=['organization', 'updated_at', 'id']),
            models.Index(fields=['organization', 'product']),
            models.Index(fields=['movement_type']),
            models.Index(fields=['created_at']),
            models.Index(fields=['reference_type', 'reference_id']),
        ]

    def __str__(self):
        return f"{self.movement_type} - {self.product.name}: {self.quantity}"


# Types de mouvement qui font entrer du stock. Ils partagent trois traitements :
# la création d'un lot FIFO, la valorisation au coût saisi, et le report
# éventuel des prix sur la fiche produit. La liste symétrique des sorties n'est
# volontairement pas définie ici : les deux chemins qui la manipulent aujourd'hui
# n'ont pas exactement le même périmètre, les unifier sans tests dédiés
# changerait des comportements.
STOCK_IN_MOVEMENT_TYPES = [
    StockMovement.MovementType.PURCHASE,
    StockMovement.MovementType.INITIAL,
    StockMovement.MovementType.RETURN_IN,
    StockMovement.MovementType.TRANSFER_IN,
    StockMovement.MovementType.ADJUSTMENT_IN,
    StockMovement.MovementType.PRODUCTION_IN,
]

#: Ce qui SORT du stock. Source unique.
#:
#: ┌──────────────────────────────────────────────────────────────────────────────┐
#: │ ELLE ÉTAIT ÉCRITE DEUX FOIS, ET LES DEUX COPIES AVAIENT DÉJÀ DIVERGÉ.       │
#: │                                                                              │
#: │ `SORTIES_FIFO` (`stock_movements.py`) comptait `production_out` parmi les    │
#: │ sorties ; l'`outgoing_types` de `StockMovementCreateSerializer.validate`,    │
#: │ non. Le signe d'un `production_out` n'était donc pas normalisé : positif, il │
#: │ AJOUTAIT du stock pendant que la consommation FIFO le traitait comme une     │
#: │ sortie. Et depuis qu'une entrée négative est refusée, la seule écriture       │
#: │ correcte - le négatif - l'était aussi, sous un message parlant d'« entrée ». │
#: │                                                                              │
#: │ Latent : aucun client ne propose les deux types de production (ni            │
#: │ `MOVEMENT_TYPES` du back-office, ni `TYPE_MOUVEMENT_STOCK` du terminal, qui  │
#: │ le dit dans son test). Mais une liste de sorties qui en oublie une est       │
#: │ exactement ce qui se redécouvre à l'écran d'un marchand.                     │
#: └──────────────────────────────────────────────────────────────────────────────┘
#:
#: ⚠ `UNPACK` N'EST NI L'UN NI L'AUTRE : il déplace du scellé vers le vrac sans
#:   changer le total, et le serializer le refuse en tête de `validate`. Le ranger
#:   d'un côté ferait normaliser un signe sur un mouvement qui n'en a pas.
STOCK_OUT_MOVEMENT_TYPES = [
    StockMovement.MovementType.SALE,
    StockMovement.MovementType.RETURN_OUT,
    StockMovement.MovementType.TRANSFER_OUT,
    StockMovement.MovementType.ADJUSTMENT_OUT,
    StockMovement.MovementType.DAMAGE,
    StockMovement.MovementType.EXPIRED,
    StockMovement.MovementType.PRODUCTION_OUT,
]


class StockTransfer(TenantSoftDeleteModel):
    """
    Transfer stock between warehouses.
    """
    
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Brouillon'
        PENDING = 'pending', 'En attente'
        IN_TRANSIT = 'in_transit', 'En transit'
        COMPLETED = 'completed', 'Terminé'
        CANCELLED = 'cancelled', 'Annulé'

    reference = models.CharField(max_length=50)
    
    source_warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='outgoing_transfers'
    )
    destination_warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='incoming_transfers'
    )
    
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT
    )
    
    notes = models.TextField(blank=True)
    
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='requested_transfers'
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_transfers'
    )
    
    #: Heure de la DEMANDE de transfert.
    requested_at = models.DateTimeField(default=maintenant, editable=False)
    shipped_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)

    objects = TenantSoftDeleteManager()

    class Meta:
        db_table = 'stock_transfers'
        indexes = [
            models.Index(fields=['organization', 'status']),
            models.Index(fields=['reference']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['organization', 'reference'], name='unique_transfer_reference_per_org'),
        ]

    def __str__(self):
        return f"Transfer {self.reference}"


class StockTransferItem(TenantModel):
    """Items in a stock transfer."""
    
    transfer = models.ForeignKey(
        StockTransfer,
        on_delete=models.CASCADE,
        related_name='items'
    )
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE
    )
    variant = models.ForeignKey(
        'products.ProductVariant',
        on_delete=models.CASCADE,
        null=True,
        blank=True
    )
    batch = models.ForeignKey(
        StockBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    
    quantity_requested = models.DecimalField(max_digits=15, decimal_places=3)
    quantity_shipped = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        null=True,
        blank=True
    )
    quantity_received = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        null=True,
        blank=True
    )

    # Demande saisie en « X contenants + Y unités ». `quantity_requested` en est
    # la somme en unité de détail et reste la valeur qui fait foi : le partage
    # ci-dessous ne sert qu'à savoir ce qui part scellé et ce qui part en vrac.
    package_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    loose_quantity = models.DecimalField(
        max_digits=15,
        decimal_places=3,
        default=Decimal('0.000')
    )
    packaging_factor = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Nombre d'unités par contenant au moment de la demande."
    )

    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'stock_transfer_items'

    def __str__(self):
        return f"{self.product.name} x {self.quantity_requested}"


class StockAdjustment(TenantSoftDeleteModel):
    """
    Stock adjustments for corrections, damages, etc.
    """
    
    class AdjustmentType(models.TextChoices):
        COUNT = 'count', 'Inventaire'
        DAMAGE = 'damage', 'Dommage'
        THEFT = 'theft', 'Vol'
        EXPIRED = 'expired', 'Périmé'
        CORRECTION = 'correction', 'Correction'
        OTHER = 'other', 'Autre'

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Brouillon'
        PENDING = 'pending', 'En attente'
        APPROVED = 'approved', 'Approuvé'
        REJECTED = 'rejected', 'Rejeté'

    reference = models.CharField(max_length=50)
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='adjustments'
    )
    
    adjustment_type = models.CharField(
        max_length=20,
        choices=AdjustmentType.choices
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT
    )
    
    reason = models.TextField(blank=True)
    
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_adjustments'
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='approved_adjustments'
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    objects = TenantSoftDeleteManager()

    class Meta:
        db_table = 'stock_adjustments'
        indexes = [
            models.Index(fields=['organization', 'status']),
            models.Index(fields=['reference']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['organization', 'reference'], name='unique_adjustment_reference_per_org'),
        ]

    def __str__(self):
        return f"Adjustment {self.reference}"


class StockAdjustmentItem(TenantModel):
    """Items in a stock adjustment."""
    
    adjustment = models.ForeignKey(
        StockAdjustment,
        on_delete=models.CASCADE,
        related_name='items'
    )
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE
    )
    variant = models.ForeignKey(
        'products.ProductVariant',
        on_delete=models.CASCADE,
        null=True,
        blank=True
    )
    batch = models.ForeignKey(
        StockBatch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    
    quantity_counted = models.DecimalField(max_digits=15, decimal_places=3)
    quantity_expected = models.DecimalField(max_digits=15, decimal_places=3)
    quantity_difference = models.DecimalField(max_digits=15, decimal_places=3)

    # Part comptée hors emballage scellé. Elle fait autorité à l'approbation :
    # un comptage physique constate le vrac réel, il ne le déduit pas.
    counted_loose_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, null=True, blank=True
    )
    # Part vrac du stock théorique, relevée sur la ligne de stock au moment où
    # l'ajustement est créé. Sans elle, l'écran redécoupe `quantity_expected` au
    # facteur et annonce « 4 casiers + 3 bouteilles » là où le rayon portait
    # « 3 casiers + 27 bouteilles » : l'écart affiché porterait alors sur un
    # attendu qui n'a jamais existé.
    expected_loose_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, null=True, blank=True
    )
    # Nombre de contenants scellés comptés. `quantity_counted` en est la somme
    # avec la part vrac, recomposée par le serializer : le marchand compte
    # « 3 cartons + 2 bouteilles », jamais 38.
    counted_package_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, null=True, blank=True
    )
    packaging_factor = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Nombre d'unités par contenant au moment du comptage."
    )

    unit_cost = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal('0.00')
    )
    
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'stock_adjustment_items'

    def __str__(self):
        return f"{self.product.name}: {self.quantity_difference:+}"


# =============================================================================
# INVENTORY SESSION & COUNT MODELS
# =============================================================================

class InventorySession(TenantSoftDeleteModel):
    """
    Represents a full inventory count session.
    
    An inventory session can be scoped to:
    - A specific warehouse (required)
    - Specific categories (optional filter)
    - Specific products (optional filter)
    - Full warehouse inventory (no category/product filter)
    
    When a session is started (status=in_progress), the stock of the
    targeted products in the warehouse is locked (movements blocked)
    until the session is completed or cancelled.
    """
    
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Brouillon'
        IN_PROGRESS = 'in_progress', 'En cours'
        REVIEW = 'review', 'En révision'
        VALIDATED = 'validated', 'Validé'
        CANCELLED = 'cancelled', 'Annulé'

    class ScopeType(models.TextChoices):
        FULL = 'full', 'Inventaire complet'
        CATEGORY = 'category', 'Par catégorie'
        PRODUCT = 'product', 'Par produit'

    reference = models.CharField(max_length=50)
    name = models.CharField(max_length=255)
    
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='inventory_sessions'
    )
    
    scope_type = models.CharField(
        max_length=20,
        choices=ScopeType.choices,
        default=ScopeType.FULL
    )
    
    # Optional scope filters
    categories = models.ManyToManyField(
        'products.Category',
        blank=True,
        related_name='inventory_sessions'
    )
    products = models.ManyToManyField(
        'products.Product',
        blank=True,
        related_name='inventory_sessions'
    )
    
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT
    )
    
    notes = models.TextField(blank=True)
    
    # Verrou : tant qu'il est posé, AUCUNE écriture de stock ne touche les articles
    # visés dans ce dépôt (vente, saisie, transferts, ajustement, réceptions,
    # retours). Le point d'entrée unique est `apps/inventory/verrous.py`.
    is_stock_locked = models.BooleanField(default=False)
    
    # Dates
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    validated_at = models.DateTimeField(null=True, blank=True)
    
    # Users
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_inventory_sessions'
    )
    validated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='validated_inventory_sessions'
    )
    
    # Summary fields (computed on validation)
    total_expected_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    total_counted_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    total_difference_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    total_difference_value = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00')
    )

    objects = TenantSoftDeleteManager()

    class Meta:
        db_table = 'inventory_sessions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', 'status']),
            models.Index(fields=['reference']),
            models.Index(fields=['warehouse', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['organization', 'reference'], name='unique_inventory_reference_per_org'),
        ]

    def __str__(self):
        return f"{self.reference} - {self.name}"

    @property
    def progress_percentage(self):
        """Percentage of items that have been counted."""
        total = self.counts.count()
        if total == 0:
            return 0
        counted = self.counts.filter(is_counted=True).count()
        return round((counted / total) * 100, 1)

    @property
    def items_total(self):
        return self.counts.count()

    @property
    def items_counted(self):
        return self.counts.filter(is_counted=True).count()

    @property
    def items_with_difference(self):
        return self.counts.filter(is_counted=True).exclude(quantity_difference=Decimal('0.000')).count()

    def get_locked_product_ids(self):
        """
        Retourne les IDs des produits bloqués par cette session d'inventaire.
        """
        if not self.is_stock_locked:
            return set()
        
        product_ids = set()
        
        if self.scope_type == self.ScopeType.FULL:
            # Tous les produits de l'entrepôt avec du stock
            from apps.inventory.models import Stock
            product_ids = set(
                Stock.objects.filter(
                    organization=self.organization,
                    warehouse=self.warehouse
                ).values_list('product_id', flat=True)
            )
        elif self.scope_type == self.ScopeType.CATEGORY:
            # Produits des catégories sélectionnées, SOUS-ARBRE COMPRIS.
            #
            # Le sous-arbre n'est pas un raffinement : c'est exactement ce que
            # `inventory.services.target_products` compte au démarrage. Filtrer
            # ici les catégories EXACTES laissait un produit de « Boissons >
            # Sodas » compté par une session portant sur « Boissons », et
            # vendable pendant tout le comptage. L'écart constaté à la
            # validation ne mesure alors plus un manquant mais les ventes de la
            # journée, et c'est sur ce chiffre que le magasinier ajuste.
            #
            # Compter et verrouiller lisent le MÊME jeu ; un test croise les
            # deux lectures pour qu'un filtre ajouté d'un seul côté se voie.
            from apps.products.models import Category, Product
            category_ids = Category.subtree_ids(
                list(self.categories.values_list('id', flat=True))
            )
            if category_ids:
                product_ids = set(
                    Product.objects.filter(
                        organization=self.organization,
                        category_id__in=category_ids,
                        is_deleted=False
                    ).values_list('id', flat=True)
                )
        elif self.scope_type == self.ScopeType.PRODUCT:
            # Produits spécifiquement sélectionnés
            product_ids = set(self.products.values_list('id', flat=True))
        
        return product_ids

    @classmethod
    def get_all_locked_product_ids(cls, organization, warehouse_ids=None):
        """
        Retourne les IDs de tous les produits bloqués par des inventaires en cours
        pour une organisation donnée.

        Si ``warehouse_ids`` est une liste, limite aux sessions dans ces entrepôts.
        ``None`` = tous les entrepôts (ex. owner).
        """
        locked_sessions = cls.objects.filter(
            organization=organization,
            is_stock_locked=True,
            status__in=[cls.Status.IN_PROGRESS, cls.Status.REVIEW],
            is_deleted=False
        )
        if warehouse_ids is not None:
            locked_sessions = locked_sessions.filter(warehouse_id__in=warehouse_ids)
        
        all_locked_ids = set()
        for session in locked_sessions:
            all_locked_ids.update(session.get_locked_product_ids())
        
        return all_locked_ids

    @classmethod
    def get_locking_sessions_for_products(cls, organization, product_ids, warehouse_ids=None):
        """
        Retourne les sessions d'inventaire qui bloquent les produits donnés.

        Si ``warehouse_ids`` est une liste, seules les sessions dans ces entrepôts sont prises en compte.
        """
        if not product_ids:
            return []
        
        product_ids = set(product_ids)
        locking_sessions = []
        
        locked_sessions = cls.objects.filter(
            organization=organization,
            is_stock_locked=True,
            status__in=[cls.Status.IN_PROGRESS, cls.Status.REVIEW],
            is_deleted=False
        ).select_related('warehouse')
        if warehouse_ids is not None:
            locked_sessions = locked_sessions.filter(warehouse_id__in=warehouse_ids)
        
        for session in locked_sessions:
            session_locked_ids = session.get_locked_product_ids()
            if session_locked_ids & product_ids:  # Intersection
                locking_sessions.append(session)
        
        return locking_sessions


class InventoryCount(TenantModel):
    """
    Individual product count within an inventory session.
    
    Each row represents one product (optionally one variant) to be counted.
    The expected quantity is captured at session start (snapshot of current stock).
    The counted quantity is entered by the user during the count.
    """
    
    session = models.ForeignKey(
        InventorySession,
        on_delete=models.CASCADE,
        related_name='counts'
    )
    
    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE,
        related_name='inventory_counts'
    )
    variant = models.ForeignKey(
        'products.ProductVariant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='inventory_counts'
    )
    
    # Stock snapshot at session start
    quantity_expected = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    
    # Part attendue hors emballage scellé, figée au démarrage de la session :
    # sans elle, la feuille de comptage afficherait « 37 » au lieu de
    # « 3 paquets + 1 bouteille », et le compteur ne pourrait rien rapprocher.
    expected_loose_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )

    # User-entered count
    quantity_counted = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )

    # Comptage saisi en « X conditionnements + Y unités ». `quantity_counted`
    # en est la somme, recalculée dans `save()`.
    counted_package_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    counted_loose_quantity = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    packaging_factor = models.PositiveIntegerField(null=True, blank=True)

    # Computed difference (counted - expected)
    quantity_difference = models.DecimalField(
        max_digits=15, decimal_places=3, default=Decimal('0.000')
    )
    
    # Cost for value calculation
    unit_cost = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00')
    )
    
    # Difference in value
    difference_value = models.DecimalField(
        max_digits=15, decimal_places=2, default=Decimal('0.00')
    )
    
    is_counted = models.BooleanField(default=False)
    
    counted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inventory_counts'
    )
    counted_at = models.DateTimeField(null=True, blank=True)
    
    notes = models.TextField(blank=True)

    class Meta:
        db_table = 'inventory_counts'
        ordering = ['product__name']
        unique_together = ['session', 'product', 'variant']
        indexes = [
            models.Index(fields=['session', 'is_counted']),
        ]

    def __str__(self):
        name = self.product.name
        if self.variant:
            name += f" ({self.variant.name})"
        return f"{name}: attendu={self.quantity_expected}, compté={self.quantity_counted}"

    def save(self, *args, **kwargs):
        # Comptage saisi en conditionnements : on recompose la quantité de base
        # ici, ce qui laisse intacte toute la machinerie d'écart et de totaux.
        if self.packaging_factor and (
            self.counted_package_quantity or self.counted_loose_quantity
        ):
            self.quantity_counted = (
                self.counted_package_quantity * self.packaging_factor
                + self.counted_loose_quantity
            )

        if self.is_counted:
            self.quantity_difference = self.quantity_counted - self.quantity_expected
            self.difference_value = self.quantity_difference * self.unit_cost
        super().save(*args, **kwargs)


class ProductAvailability(TenantSoftDeleteModel):
    """
    Un article est DISPONIBLE dans un entrepôt : il s'y voit, s'y cherche, s'y
    vend et s'y approvisionne, avec ou sans stock.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UN ARTICLE CRÉÉ ÉTAIT VISIBLE PARTOUT.                                  │
    │                                                                          │
    │ Rien ne reliait un article à un entrepôt, sauf une ligne de `Stock`,     │
    │ même à zéro : un gérant voyait ce qui avait déjà été stocké chez lui, le │
    │ comptoir voyait tout le catalogue, et un service était vendable partout. │
    │ L'assortiment d'un entrepôt est désormais une DONNÉE, posée par un geste │
    │ (`apps/inventory/assortiment.py`), jamais déduite du stock.              │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ UNE LIGNE PAR PAIRE, POUR TOUTE SA VIE. Retirer l'article d'un entrepôt
      passe la ligne en suppression douce (pierre tombale au tirage) ; le rendre
      de nouveau disponible la RESTAURE. Son identifiant reste stable pour le
      terminal, et `updated_at` avance. D'où une contrainte d'unicité
      INCONDITIONNELLE : on relit par `_base_manager`, jamais par
      `objects.get_or_create`, qui ne voit pas les lignes retirées et se
      heurterait à la contrainte.

    ⚠ ON N'ÉCRIT CETTE TABLE QUE PAR `apps.inventory.assortiment`. Un garde-fou
      l'impose : chaque geste y laisse son événement.
    """

    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE,
        related_name='availabilities',
    )
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='availabilities',
    )
    #: Depuis quand l'article est disponible ici (dernière mise à disposition).
    since = models.DateTimeField(default=maintenant)
    #: Qui l'a rendu disponible (vide pour la reprise et les gestes du système).
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    objects = TenantSoftDeleteManager()

    class Meta:
        db_table = 'product_availabilities'
        constraints = [
            models.UniqueConstraint(
                fields=['product', 'warehouse'],
                name='une_disponibilite_par_article_et_entrepot',
            ),
        ]
        indexes = [
            # Pagination du tirage, comme `Stock`.
            models.Index(fields=['organization', 'updated_at', 'id']),
            # Le `Exists` de chaque liste d'articles : « disponible dans X ».
            models.Index(
                fields=['warehouse', 'product'],
                condition=models.Q(is_deleted=False),
                name='dispo_vivante_entrepot_idx',
            ),
            models.Index(
                fields=['product'],
                condition=models.Q(is_deleted=False),
                name='dispo_vivante_article_idx',
            ),
        ]

    def __str__(self):
        etat = 'retiré' if self.is_deleted else 'disponible'
        return f"{self.product_id} @ {self.warehouse_id} ({etat})"


class ProductAvailabilityEvent(TenantModel):
    """
    Le journal des gestes sur l'assortiment : qui a rendu un article disponible
    dans un entrepôt, ou l'en a retiré, quand, et par quel chemin.

    ⚠ NI `UserActivity` NI `AdminActionLog` : ni l'un ni l'autre n'indexe
      l'article ou l'entrepôt, et « l'histoire de cet article dans ce dépôt »
      deviendrait une recherche dans du JSON, noyée parmi les connexions.

    Non tiré par le terminal : il se lit sur la fiche d'un article.
    """

    class Action(models.TextChoices):
        AJOUT = 'ajout', 'Rendu disponible'
        RETRAIT = 'retrait', 'Retiré'

    class Origine(models.TextChoices):
        CREATION = 'creation', "Création de l'article"
        IMPORT = 'import', 'Import Excel'
        MANUEL = 'manuel', 'Geste sur la fiche'
        GROUPE = 'groupe', 'Action groupée'
        COPIE = 'copie', "Copie d'un assortiment"
        CREATION_ENTREPOT = 'creation_entrepot', "Création de l'entrepôt"
        CORRECTION_RETOUR = 'correction_retour', 'Retour client'
        CORRECTION_ANNULATION_VENTE = 'correction_annulation_vente', "Annulation d'une vente"
        CORRECTION_RETOUR_FOURNISSEUR = (
            'correction_retour_fournisseur', "Annulation d'un retour fournisseur"
        )
        CORRECTION_ANNULATION_TRANSFERT = (
            'correction_annulation_transfert', "Annulation d'un transfert expédié"
        )
        REPRISE = 'reprise', 'Reprise au déploiement'
        #: L'acte d'un terminal qui n'appliquait pas encore la règle : un
        #: binaire antérieur, ou un terminal avant son premier tirage complet
        #: de la table (`assortiment.tolerance_du_terminal`).
        COMPAT_TERMINAL = 'compat_terminal', "Terminal qui n'appliquait pas encore la règle"
        FILET = 'filet', 'Stock enregistré hors du chemin prévu'
        REPARATION = 'reparation', 'Réparation'

    product = models.ForeignKey(
        'products.Product',
        on_delete=models.CASCADE,
        related_name='availability_events',
    )
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='availability_events',
    )
    action = models.CharField(max_length=10, choices=Action.choices)
    origine = models.CharField(max_length=40, choices=Origine.choices)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    #: Le numéro de la pièce qui a provoqué le geste (vente, retour…), s'il y en a une.
    reference = models.CharField(max_length=60, blank=True, default='')
    #: L'acte du journal du terminal qui l'a porté, s'il vient de là.
    operation_id = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = 'product_availability_events'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['organization', 'product', '-created_at']),
            models.Index(fields=['organization', 'warehouse', '-created_at']),
        ]

    def __str__(self):
        return f"{self.action} {self.product_id} @ {self.warehouse_id} ({self.origine})"
