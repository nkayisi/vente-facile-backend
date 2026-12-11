"""
Serializers DRF pour l'app Sales (POS).
"""
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail, ValidationError as DRFValidationError
from decimal import Decimal
from django.db import transaction
from .models import (
    Register, RegisterSession, RegisterSessionCurrencyBalance,
    Sale, SaleItem, PaymentMethod, Payment,
    SaleReturn, SaleReturnItem, Quotation, QuotationItem,
    SaleCurrencyTotal,
)
from .sale_validation import max_sale_discount_percent
from apps.core.warehouse_scope import (
    entrepots_actionnables,
    exiger_entrepot_actionnable,
    exiger_entrepot_actionnable_requete,
    get_membership_for_request,
)


# =============================================================================
# REGISTER SERIALIZERS
# =============================================================================

class RegisterSerializer(serializers.ModelSerializer):
    """Serializer pour les caisses."""
    
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    current_session = serializers.SerializerMethodField()
    # Le fonds que la prochaine ouverture reprendra si rien n'est saisi : voir
    # `register_sessions.fonds_herite`, que l'ouverture applique elle-même.
    inherited_opening_balances = serializers.SerializerMethodField()
    
    class Meta:
        model = Register
        fields = [
            'id', 'name', 'code', 'branch', 'branch_name',
            'warehouse', 'warehouse_name', 'is_active',
            'receipt_header', 'receipt_footer', 'current_session',
            'inherited_opening_balances',
            'created_at'
        ]
        read_only_fields = ['id', 'created_at']
        # La succursale n'est plus saisie dans l'UI : elle suit l'entrepôt et est
        # dérivée côté serveur si absente (cf. validate).
        extra_kwargs = {
            'branch': {'required': False, 'allow_null': True},
        }

    @staticmethod
    def _default_branch_for(organization_id):
        """Succursale par défaut d'une organisation : la principale (``is_main``),
        sinon la première par ordre alphabétique."""
        from apps.organizations.models import Branch
        qs = Branch.objects.filter(organization_id=organization_id, is_deleted=False)
        return qs.filter(is_main=True).first() or qs.order_by('name').first()

    def validate(self, attrs):
        instance = getattr(self, 'instance', None)

        if 'warehouse' in attrs:
            warehouse = attrs['warehouse']
        else:
            warehouse = instance.warehouse if instance is not None else None

        if warehouse is None:
            raise serializers.ValidationError(
                {'warehouse': 'Entrepôt requis.'}
            )

        # La succursale suit l'entrepôt : succursale fournie > succursale de
        # l'entrepôt > succursale principale de l'org > succursale existante.
        branch = (
            attrs.get('branch')
            or warehouse.branch
            or self._default_branch_for(warehouse.organization_id)
        )
        if branch is None and instance is not None:
            branch = instance.branch

        if branch is None:
            raise serializers.ValidationError(
                {'branch': 'Aucune succursale disponible pour cette organisation.'}
            )

        if warehouse.organization_id != branch.organization_id:
            raise serializers.ValidationError({
                'warehouse':
                    'L\'entrepôt doit appartenir à la même organisation que la succursale.'
            })

        wh_branch_id = getattr(warehouse, 'branch_id', None)
        if wh_branch_id is not None and wh_branch_id != branch.id:
            raise serializers.ValidationError({
                'warehouse': 'Cet entrepôt est rattaché à une autre succursale.'
            })

        # Injecter la succursale dérivée pour qu'elle soit persistée même quand
        # le client ne l'envoie pas.
        attrs['branch'] = branch
        return attrs

    def get_inherited_opening_balances(self, obj):
        """``[{currency, amount}]``, la devise principale en tête."""
        from .register_sessions import fonds_herite

        principale = getattr(obj.organization, 'currency', None) or 'CDF'
        herite = fonds_herite(obj, principale)
        ordre = sorted(herite, key=lambda d: (d != principale, d))
        return [{'currency': d, 'amount': str(herite[d])} for d in ordre]

    def get_current_session(self, obj):
        """Retourne la session active si elle existe."""
        session = obj.sessions.filter(status='open').first()
        if session:
            return {
                'id': str(session.id),
                'opened_by': session.opened_by.full_name,
                'opening_balance': str(session.opening_balance),
                'opened_at': session.opened_at
            }
        return None


# =============================================================================
# REGISTER SESSION SERIALIZERS
# =============================================================================

class RegisterSessionCurrencyBalanceSerializer(serializers.ModelSerializer):
    """Solde de caisse d'une session, ventilé par devise."""

    class Meta:
        model = RegisterSessionCurrencyBalance
        fields = [
            'currency', 'opening_balance', 'expected_balance',
            'counted_balance', 'difference',
        ]


class RegisterSessionListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de sessions."""

    currency_balances = RegisterSessionCurrencyBalanceSerializer(many=True, read_only=True)
    register_name = serializers.CharField(source='register.name', read_only=True)
    warehouse = serializers.CharField(source='register.warehouse.id', read_only=True)
    warehouse_name = serializers.CharField(source='register.warehouse.name', read_only=True)
    opened_by_name = serializers.CharField(source='opened_by.full_name', read_only=True)
    closed_by_name = serializers.CharField(source='closed_by.full_name', read_only=True)
    sales_count = serializers.SerializerMethodField()
    sales_total = serializers.SerializerMethodField()
    # Ce que le tiroir d'une session OUVERTE doit contenir, par devise : le
    # calcul même de la clôture (`register_sessions.attendu_par_devise`), pour
    # que l'écran de clôture compare le comptage au bon chiffre.
    expected_balances = serializers.SerializerMethodField()
    
    class Meta:
        model = RegisterSession
        fields = [
            'id', 'register', 'register_name',
            'warehouse', 'warehouse_name',
            'opened_by', 'opened_by_name',
            'closed_by', 'closed_by_name',
            'status', 'opening_balance', 'closing_balance',
            'expected_balance', 'difference',
            'currency_balances', 'expected_balances',
            'opened_at', 'closed_at',
            'sales_count', 'sales_total'
        ]
        read_only_fields = ['id', 'opened_at']

    def get_expected_balances(self, obj):
        """``[{currency, opening, cash_in, cash_out, expected}]`` ; vide une fois close."""
        if obj.status != 'open':
            # Une session close porte son attendu FIGÉ dans `currency_balances`.
            return []
        from .register_sessions import attendu_par_devise

        principale = obj.organization.currency or 'CDF'
        attendu = attendu_par_devise(obj)
        ordre = sorted(attendu, key=lambda d: (d != principale, d))
        return [
            {
                'currency': d,
                'opening': str(attendu[d]['opening']),
                'cash_in': str(attendu[d]['cash_in']),
                'cash_out': str(attendu[d]['cash_out']),
                'expected': str(attendu[d]['expected']),
            }
            for d in ordre
        ]

    def get_sales_count(self, obj):
        return obj.sales.filter(status='completed').count()

    def get_sales_total(self, obj):
        total = obj.sales.filter(status='completed').aggregate(
            total=serializers.models.Sum('total')
        )['total']
        return str(total or Decimal('0.00'))


class RegisterSessionDetailSerializer(RegisterSessionListSerializer):
    """Serializer complet pour le détail d'une session."""
    
    payments_summary = serializers.SerializerMethodField()
    
    class Meta(RegisterSessionListSerializer.Meta):
        fields = RegisterSessionListSerializer.Meta.fields + ['notes', 'payments_summary']

    def get_payments_summary(self, obj):
        """
        Encaissements par moyen ET par devise du billet : ce qui est entré.

        ⚠ Le MONTANT REMIS (`tendered_amount`), dans la devise reçue, pas
        `amount`, qui est exprimé dans la devise de la FACTURE. Le Z du
        back-office imprimait « Espèces 739.13 » - sans symbole, et en
        dollars - pour un tiroir qui avait reçu 1 700 000 FC (vu le
        2026-11-20). Le terminal ventilait déjà ainsi.
        """
        from django.db.models import Sum
        from django.db.models.functions import Coalesce

        principale = obj.organization.currency or 'CDF'
        payments = Payment.objects.filter(
            sale__session=obj,
            status='completed'
        ).values('payment_method__name', 'currency').annotate(
            total=Sum(Coalesce('tendered_amount', 'amount'))
        ).order_by('payment_method__name', 'currency')

        return [
            {
                'method': p['payment_method__name'],
                'currency': p['currency'] or principale,
                'total': str(p['total']),
            }
            for p in payments
        ]


class CurrencyAmountSerializer(serializers.Serializer):
    """Couple (devise, montant) pour les saisies multi-devise de caisse."""
    currency = serializers.CharField(max_length=3)
    amount = serializers.DecimalField(max_digits=15, decimal_places=2)


class RegisterSessionOpenSerializer(serializers.Serializer):
    """
    Ouverture de session.

    Le solde d'ouverture est hérité automatiquement, PAR DEVISE, de la dernière
    session fermée sur cette caisse (ou 0). `opening_balances` permet de surcharger
    les fonds d'ouverture par devise (ex. [{"currency": "USD", "amount": 20}]).

    `opening_balance` est le SCALAIRE, appliqué à la devise principale : c'est
    ce qu'un formulaire mono-devise envoie, et le terminal n'en envoie pas
    d'autre. Même compatibilité que `counted_balance` à la clôture, et même
    ordre de composition : le scalaire d'abord, la ventilation ensuite.
    """

    register = serializers.UUIDField()
    opening_balance = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True,
    )
    opening_balances = CurrencyAmountSerializer(many=True, required=False)


class RegisterSessionCloseSerializer(serializers.Serializer):
    """
    Fermeture de session avec comptage manuel optionnel, PAR DEVISE.

    - `counted_balances` : comptage réel par devise (ex. [{"currency":"USD","amount":20}]).
    - `counted_balance` : compat mono-devise (appliqué à la devise principale).
    - `notes` : obligatoire si un écart est non nul dans une devise.
    """

    counted_balance = serializers.DecimalField(
        max_digits=15,
        decimal_places=2,
        required=False,
        allow_null=True,
    )
    counted_balances = CurrencyAmountSerializer(many=True, required=False)
    notes = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
        default='',
    )


# =============================================================================
# PAYMENT METHOD SERIALIZERS
# =============================================================================

class PaymentMethodSerializer(serializers.ModelSerializer):
    """Serializer pour les méthodes de paiement."""
    
    method_type_display = serializers.CharField(
        source='get_method_type_display', read_only=True
    )
    
    class Meta:
        model = PaymentMethod
        fields = [
            'id', 'name', 'code', 'method_type', 'method_type_display',
            'is_active', 'is_default', 'requires_reference', 'icon'
        ]
        read_only_fields = ['id']


# =============================================================================
# SALE ITEM SERIALIZERS
# =============================================================================

#: Statuts de retour qui NE consomment PAS la marchandise rendue.
#:
#: Un retour rejeté n'a rien remis en stock ni remboursé : le client peut
#: rendre l'article pour de bon. Un BROUILLON, lui, consomme - il est
#: approuvable, et deux brouillons sur les mêmes unités seraient tous deux
#: appliqués.
RETURN_STATUSES_QUI_NE_CONSOMMENT_PAS = ('rejected',)


def returned_quantity_expression():
    """
    Annotation « déjà rendu » d'une ligne de facture.

    Employée par le `Prefetch` du détail de vente ET par la validation d'un
    nouveau retour : une seule définition, donc l'écran qui propose une borne
    et le serveur qui la fait respecter ne peuvent pas diverger.
    """
    from django.db.models import Q, Sum

    return Sum(
        'return_items__quantity',
        filter=~Q(return_items__sale_return__status__in=RETURN_STATUSES_QUI_NE_CONSOMMENT_PAS)
        & Q(return_items__sale_return__is_deleted=False),
    )


def returned_quantity_for(item):
    """Repli à la demande, pour une ligne sérialisée hors du préchargement."""
    from apps.sales.models import SaleItem

    return (
        SaleItem.objects.filter(pk=item.pk)
        .annotate(_r=returned_quantity_expression())
        .values_list('_r', flat=True)
        .first()
    ) or Decimal('0')


class SaleItemSerializer(serializers.ModelSerializer):
    """Serializer pour les lignes de vente."""
    
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    variant_name = serializers.CharField(source='variant.name', read_only=True)
    loose_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, read_only=True
    )
    quantity_display = serializers.SerializerMethodField()
    package_unit_name = serializers.CharField(
        source='product.packaging_unit.name', read_only=True
    )
    unit_name = serializers.CharField(source='product.unit.name', read_only=True)
    returned_quantity = serializers.SerializerMethodField()
    returnable_quantity = serializers.SerializerMethodField()

    class Meta:
        model = SaleItem
        fields = [
            'id', 'product', 'product_name', 'product_sku',
            'variant', 'variant_name', 'batch',
            'description', 'quantity', 'unit_price', 'cost_price',
            'package_quantity', 'package_unit_price', 'packaging_factor',
            'loose_quantity', 'quantity_display',
            'package_unit_name', 'unit_name',
            'returned_quantity', 'returnable_quantity',
            'discount_amount', 'discount_percentage',
            'tax_rate', 'tax_amount',
            'subtotal', 'total', 'notes',
            # ⚠ LA DEVISE D'ANNONCE SE LIT, pas seulement s'écrit. Sans elle,
            # le ticket ne peut PAS dire dans quelle monnaie le prix a été
            # annoncé - et c'est le papier que le client emporte.
            'price_currency', 'price_exchange_rate',
        ]
        read_only_fields = [
            'id', 'subtotal', 'total', 'tax_amount', 'price_exchange_rate',
        ]

    def get_returned_quantity(self, obj):
        """
        Ce qui a DÉJÀ été rendu sur cette ligne de facture.

        ┌──────────────────────────────────────────────────────────────────┐
        │ LA RÈGLE VIT SUR LE SERVEUR, DONC ELLE DOIT S'Y LIRE.            │
        │                                                                  │
        │ `SaleReturnCreateSerializer` refuse de rendre deux fois la même   │
        │ marchandise, mais la fiche ne DISAIT pas le reste : un écran ne   │
        │ pouvait poser sa borne qu'en recalculant la règle de son côté,    │
        │ donc en la faisant vivre à deux endroits.                         │
        │                                                                  │
        │ ⚠ ANNOTÉ, jamais compté ligne à ligne : voir le `Prefetch` de     │
        │ `SaleViewSet.get_queryset`. Sans lui, une facture de trente       │
        │ articles coûterait trente requêtes de plus à chaque ouverture.    │
        │ Le repli agrège à la demande, pour les chemins qui sérialisent    │
        │ une ligne hors de ce préchargement.                               │
        └──────────────────────────────────────────────────────────────────┘

        Un retour REJETÉ ne consomme rien - la marchandise est encore là. Un
        BROUILLON, si : il est approuvable, et deux brouillons sur les mêmes
        unités seraient tous deux appliqués.
        """
        # ⚠ `hasattr` et NON `is None` : `Sum` rend `None` quand la ligne n'a
        # aucun retour, ce qui est le cas de LOIN le plus fréquent. Tester la
        # valeur confondait « non annoté » avec « rien de rendu » et refaisait
        # une requête par ligne - mesuré à DEUX par article (les deux champs
        # passent ici), soit vingt-quatre de plus sur une facture de douze.
        if hasattr(obj, '_returned_quantity'):
            annote = obj._returned_quantity
        else:
            annote = returned_quantity_for(obj)
        return str(Decimal(annote or 0).quantize(Decimal('0.001')))

    def get_returnable_quantity(self, obj):
        """
        Ce qu'il RESTE à rendre : jamais négatif.

        Une donnée ancienne peut porter plus de rendu que de vendu ; un reste
        négatif s'afficherait tel quel sur un formulaire, et le plafond qu'il
        pose n'aurait aucun sens.
        """
        rendu = Decimal(self.get_returned_quantity(obj))
        reste = Decimal(obj.quantity or 0) - rendu
        return str(max(reste, Decimal('0')).quantize(Decimal('0.001')))

    def get_quantity_display(self, obj):
        """
        Ligne lisible pour le client : « 2 paquets + 3 bouteilles ».

        Calculée ici pour que le ticket, la fiche de vente et l'historique
        disent la même chose sans réimplémenter la mise en forme.
        """
        from apps.inventory.packaging import PackagingService

        if not obj.package_quantity or not obj.packaging_factor:
            return PackagingService.format_quantity(obj.product, obj.quantity)
        return PackagingService.format_quantity(
            obj.product, obj.quantity, obj.loose_quantity
        )


class SaleItemCreateSerializer(serializers.ModelSerializer):
    """
    Serializer pour la création de ligne de vente.

    Pour un produit vendu en gros, le caissier envoie ``package_quantity`` et
    ``loose_quantity`` ; le serveur en déduit ``quantity`` (unité de base) et
    fige le conditionnement du moment. Une ligne peut mêler les deux formes -
    « 2 paquets + 3 bouteilles ».
    """

    loose_quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, required=False, write_only=True
    )

    class Meta:
        model = SaleItem
        # ⚠ PAS DE `batch` : le lot d'une ligne est celui que la sortie a PRIS
        #   (`lots.sortir`, ordre de vente), jamais celui que le client désigne.
        #   Un lot choisi au comptoir contournerait le refus des lots périmés.
        fields = [
            'product', 'variant',
            'quantity', 'unit_price',
            'package_quantity', 'package_unit_price', 'loose_quantity',
            'discount_percentage', 'tax_rate', 'notes',
            # La devise dans laquelle CE prix a été annoncé au client. Absente :
            # la ligne suit la facture, ce qu'elle a toujours fait.
            # ⚠ Le TAUX n'est pas accepté du client : il est résolu par le
            # serveur depuis les taux de l'établissement, sans quoi un appel
            # forgé fixerait son propre cours.
            'price_currency',
        ]
        extra_kwargs = {
            'quantity': {'required': False},
            'price_currency': {'required': False},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Scope FK par organisation : le serializer parent (SaleCreate)
        # transmet son contexte via ``many=True``, donc le helper trouve la
        # request et filtre Product/ProductVariant/StockBatch.
        from apps.core.serializer_helpers import scope_fk_to_org
        scope_fk_to_org(self, 'product', 'variant')

    def validate_tax_rate(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Le taux de taxe ne peut pas être négatif.")
        if value is not None and value > 100:
            raise serializers.ValidationError("Le taux de taxe ne peut pas dépasser 100%.")
        return value

    def validate_product(self, value):
        # Bloque les produits désactivés ou non-vendables. La vérification
        # cross-tenant est portée par ``scope_fk_to_org`` (queryset filtré).
        if value is None:
            return value
        if not value.is_active:
            raise serializers.ValidationError(
                f"Le produit « {value.name} » est désactivé et ne peut pas être vendu."
            )
        if not value.is_sellable:
            raise serializers.ValidationError(
                f"Le produit « {value.name} » n'est pas marqué comme vendable."
            )
        return value

    def validate_quantity(self, value):
        if value <= 0:
            raise serializers.ValidationError("La quantité doit être positive.")
        return value

    def validate_unit_price(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Le prix unitaire ne peut pas être négatif.")
        return value

    def validate(self, data):
        """Convertit la saisie en conditionnements vers l'unité de base."""
        from apps.inventory.packaging import PackagingService

        product = data.get('product')
        package_quantity = data.get('package_quantity') or Decimal('0.000')
        loose_quantity = data.pop('loose_quantity', None)
        factor = PackagingService.factor(product) if product else None

        if package_quantity > 0 and factor is None:
            raise serializers.ValidationError({
                'package_quantity': (
                    f"« {product.name} » n'est pas vendu par conditionnement."
                )
            })

        if factor is not None and (package_quantity > 0 or loose_quantity is not None):
            loose_quantity = loose_quantity or Decimal('0.000')

            if product.selling_mode == 'wholesale_only' and loose_quantity > 0:
                raise serializers.ValidationError({
                    'loose_quantity': (
                        f"« {product.name} » se vend uniquement par "
                        f"conditionnement entier."
                    )
                })

            # ┌──────────────────────────────────────────────────────────────┐
            # │ UNE QUANTITÉ SE VEND AU POIDS, ET CE REFUS L'INTERDISAIT.     │
            # │                                                              │
            # │ Ici vivait « se vend par unités entières », au motif qu'une   │
            # │ fraction « rendrait le partage scellé/vrac incalculable ».    │
            # │ C'était vrai du RAYON, pas de la vente : une ligne de vente   │
            # │ STOCKE ses deux compteurs, alors que `Stock` les             │
            # │ reconstitue. Et le rayon sait désormais le dire - `_settle`   │
            # │ reverse la part entamée d'un contenant au vrac, parce qu'un   │
            # │ demi-carton ouvert EST du vrac.                              │
            # │                                                              │
            # │ Tous les champs de quantité du projet sont des              │
            # │ `DecimalField(max_digits=15, decimal_places=3)` : trois       │
            # │ décimales étaient acceptées partout SAUF ici, et c'est ce qui │
            # │ empêchait de vendre 0,5 kg de farine.                        │
            # └──────────────────────────────────────────────────────────────┘

            data['quantity'] = PackagingService.to_base(
                product, package_quantity, loose_quantity
            )
            # Snapshot posé par le serveur : jamais accepté du client, sinon un
            # appel forgé pourrait réécrire le contenu d'un conditionnement.
            data['packaging_factor'] = factor
            data['package_quantity'] = package_quantity

        if not data.get('quantity'):
            raise serializers.ValidationError({
                'quantity': "Indiquez une quantité."
            })

        self._validate_package_price(data, factor)
        return data

    def _validate_package_price(self, data, factor):
        """
        Garde-fou sur le prix du conditionnement.

        Le prix ne peut pas être relu depuis le produit : le POS convertit les
        prix dans la devise de facture avant de les envoyer, et un prix relu en
        devise principale serait faux sur une facture en devise étrangère. On
        vérifie donc une règle métier vraie dans **toute** devise : un
        conditionnement ne coûte jamais plus cher que la somme de son contenu.
        """
        package_quantity = data.get('package_quantity') or Decimal('0.000')
        if package_quantity <= 0 or not factor:
            return

        package_unit_price = data.get('package_unit_price')
        if package_unit_price is None:
            raise serializers.ValidationError({
                'package_unit_price': "Indiquez le prix du conditionnement."
            })
        if package_unit_price < 0:
            raise serializers.ValidationError({
                'package_unit_price': "Le prix ne peut pas être négatif."
            })

        unit_price = data.get('unit_price') or Decimal('0.00')
        if unit_price > 0 and package_unit_price > unit_price * factor:
            raise serializers.ValidationError({
                'package_unit_price': (
                    "Le prix du conditionnement dépasse le prix de son contenu "
                    "vendu à l'unité."
                )
            })

    def validate_discount_percentage(self, value):
        if value < 0:
            raise serializers.ValidationError("La remise ne peut pas être négative.")
        request = self.context.get("request")
        max_p = Decimal("50")
        if request:
            org_id = request.headers.get("X-Organization-ID")
            if org_id:
                from apps.organizations.models import Organization
                org = Organization.objects.filter(id=org_id).first()
                if org:
                    max_p = max_sale_discount_percent(org)
        if value > max_p:
            raise serializers.ValidationError(f"La remise par article ne peut pas dépasser {max_p}%.")
        return value


# =============================================================================
# PAYMENT SERIALIZERS
# =============================================================================

class PaymentSerializer(serializers.ModelSerializer):
    """Serializer pour les paiements."""
    
    payment_method_name = serializers.CharField(
        source='payment_method.name', read_only=True
    )
    received_by_name = serializers.CharField(
        source='received_by.full_name', read_only=True
    )
    
    class Meta:
        model = Payment
        fields = [
            'id', 'payment_method', 'payment_method_name',
            'amount', 'tendered_amount', 'currency', 'exchange_rate',
            'reference', 'receipt_number', 'status',
            'received_by', 'received_by_name',
            'paid_at', 'notes'
        ]
        read_only_fields = ['id', 'paid_at', 'receipt_number']


class PaymentCreateSerializer(serializers.ModelSerializer):
    """
    Serializer pour la création de paiement.

    ``tendered_amount`` = montant réellement remis, dans ``currency``. Pour la
    rétro-compatibilité, ``amount`` seul est accepté et traité comme le montant
    remis. La conversion vers la devise de la vente est faite côté service.
    """

    amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True
    )
    tendered_amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, allow_null=True
    )

    class Meta:
        model = Payment
        fields = ['payment_method', 'amount', 'tendered_amount', 'currency', 'exchange_rate', 'reference', 'notes']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.core.serializer_helpers import scope_fk_to_org
        scope_fk_to_org(self, 'payment_method')

    def validate(self, data):
        tendered = data.get('tendered_amount')
        amount = data.get('amount')
        effective = tendered if tendered is not None else amount
        if effective is None:
            raise serializers.ValidationError(
                "Le montant du règlement (tendered_amount ou amount) est requis."
            )
        if effective <= 0:
            raise serializers.ValidationError("Le montant doit être strictement positif.")
        return data

    def validate_exchange_rate(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Le taux de change doit être strictement positif.")
        return value


# =============================================================================
# SALE SERIALIZERS
# =============================================================================

class SaleListSerializer(serializers.ModelSerializer):
    """
    Serializer léger pour les listes de ventes.

    « Léger » ne veut pas dire « sans devise ». Tous les montants exposés ici
    (`total`, `amount_paid`, `amount_due`…) sont libellés dans `currency` : les
    omettre laissait le client afficher une facture de 50 USD comme « 50 FC »,
    puis, une fois le formatage corrigé pour lire la devise de la vente,
    afficher littéralement « 50 undefined ». `due_date` est dans le même cas :
    sans lui, aucune surface de liste ne peut signaler une échéance dépassée.

    Règle : tout champ dont dépend l'interprétation d'un montant ou d'une date
    doit accompagner ce montant, y compris dans un serializer de liste.
    """

    customer_name = serializers.CharField(source='customer.name', read_only=True)
    customer_phone = serializers.CharField(source='customer.phone', read_only=True)
    sold_by_name = serializers.CharField(source='sold_by.full_name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    sale_type_display = serializers.CharField(source='get_sale_type_display', read_only=True)
    items_count = serializers.SerializerMethodField()

    class Meta:
        model = Sale
        fields = [
            'id', 'reference', 'customer', 'customer_name', 'customer_phone',
            'sale_type', 'sale_type_display',
            'status', 'status_display',
            'subtotal', 'tax_amount', 'discount_percentage', 'discount_amount', 'total',
            'amount_paid', 'amount_due',
            'currency', 'exchange_rate', 'change_currency',
            'sold_by', 'sold_by_name',
            # ⚠ `created_at` est l'ORDRE D'IMPUTATION d'un règlement client
            #   (`open_credit_sales` trie dessus, le terminal aussi). Sans lui, le
            #   back-office ne pouvait pas annoncer l'imputation qui aura lieu :
            #   `sale_date` suit l'heure de l'acte et diffère pour une vente
            #   poussée en retard par un terminal.
            'sale_date', 'created_at', 'due_date', 'items_count', 'is_pos'
        ]
        read_only_fields = ['id', 'reference', 'sale_date', 'created_at']

    def get_items_count(self, obj):
        # Utilise l'annotation `_items_count` posée par SaleViewSet.get_queryset
        # pour la liste (évite un COUNT par ligne). Repli sur un count direct si
        # le serializer est utilisé hors de ce contexte.
        count = getattr(obj, '_items_count', None)
        if count is not None:
            return count
        return obj.items.count()


def _money_out(value):
    """
    Montant de cagnotte rendu au client HTTP en **chaîne**, comme tout montant.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ IL S'APPELAIT `_points_out` ET IL RENDAIT UN NOMBRE.                    │
    │                                                                          │
    │ C'était cohérent avec `points_field` du temps des points. La cagnotte est │
    │ de l'argent : elle suit la règle de `Sale.total` et de tous les montants  │
    │ de la plateforme, parce qu'un solde en CDF atteint sept chiffres et qu'un │
    │ nombre JavaScript y perd ses unités.                                     │
    │                                                                          │
    │ ⚠ Le changement de type JSON est sûr parce que les trois champs sont      │
    │   RENOMMÉS dans le même lot : aucun lecteur ne survit sans avoir été      │
    │   visité. Voir `money_field` dans `apps/settings/serializers.py`.         │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    return str(Decimal(value or 0).quantize(Decimal('0.01')))


class SaleCurrencyTotalSerializer(serializers.ModelSerializer):
    """
    Un sous-total de vente, dans UNE devise.

    Lu par les écrans qui ventilent - ticket, fiche de vente - et par eux
    seuls : tout le reste continue de lire les scalaires de `Sale`, convertis
    en devise de facture, pour ne pas joindre cette table dans un agrégat.
    """

    class Meta:
        model = SaleCurrencyTotal
        fields = ['currency', 'subtotal', 'tax_amount', 'discount_amount',
                  'total', 'exchange_rate']
        read_only_fields = fields


class SaleDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'une vente."""
    
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    customer_phone = serializers.CharField(source='customer.phone', read_only=True)
    sold_by_name = serializers.CharField(source='sold_by.full_name', read_only=True)
    register_name = serializers.CharField(source='register.name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True)
    
    items = SaleItemSerializer(many=True, read_only=True)
    payments = PaymentSerializer(many=True, read_only=True)
    unpacking_notices = serializers.SerializerMethodField()

    loyalty_earned = serializers.SerializerMethodField()
    loyalty_used = serializers.SerializerMethodField()
    loyalty_balance = serializers.SerializerMethodField()
    loyalty_program_active = serializers.SerializerMethodField()
    loyalty_max_redeemable = serializers.SerializerMethodField()
    # ⚠ Rendu seulement sur le DÉTAIL : la liste n'en a pas besoin, et une
    # jointure de plus par ligne de liste se paierait sur chaque page.
    currency_totals = SaleCurrencyTotalSerializer(many=True, read_only=True)

    class Meta:
        model = Sale
        fields = [
            'id', 'reference',
            'session', 'register', 'register_name',
            'warehouse', 'warehouse_name',
            'customer', 'customer_name', 'customer_phone',
            'sale_type', 'status', 'price_list',
            'subtotal', 'tax_amount', 'discount_amount', 'discount_percentage',
            'loyalty_redemption_amount', 'total',
            'amount_paid', 'amount_due', 'change_amount', 'change_currency',
            'currency', 'exchange_rate', 'currency_totals',
            'notes', 'internal_notes',
            'sold_by', 'sold_by_name',
            'sale_date', 'due_date', 'is_pos', 'receipt_printed',
            'items', 'payments', 'unpacking_notices',
            'loyalty_earned', 'loyalty_used',
            'loyalty_balance', 'loyalty_program_active',
            'loyalty_max_redeemable',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'reference', 'sale_date', 'created_at', 'updated_at']

    def get_unpacking_notices(self, obj):
        """
        Emballages ouverts automatiquement pour servir cette vente.

        Le caissier est informé sans être interrompu : l'opération a déjà eu
        lieu. Le message est reconstitué depuis les mouvements enregistrés, il
        reste donc consultable après coup sur la fiche de vente.
        """
        from apps.inventory.models import Stock, StockMovement
        from apps.inventory.packaging import PackagingService, _plural

        movements = StockMovement.objects.filter(
            reference_type='sale',
            reference_id=obj.id,
            movement_type='unpack',
        ).select_related('product', 'product__unit', 'product__packaging_unit')

        notices = []
        for movement in movements:
            product = movement.product
            opened = int(movement.input_package_quantity or 0)
            factor = movement.packaging_factor or 0
            package_word = _plural(
                PackagingService.package_unit_label(product) or 'conditionnement',
                opened,
            )

            remaining = None
            stock = Stock.objects.filter(
                organization=obj.organization,
                product=product,
                variant=movement.variant,
                warehouse=movement.warehouse,
            ).first()
            if stock:
                remaining = PackagingService.format_quantity(
                    product, stock.quantity, stock.loose_quantity
                )

            message = (
                f"Stock détail insuffisant : {opened} {package_word} "
                f"{'ont' if opened > 1 else 'a'} été "
                f"{'ouverts' if opened > 1 else 'ouvert'} automatiquement "
                f"({opened * factor} "
                f"{PackagingService.retail_unit_label(product) or 'unités'})."
            )
            if remaining:
                message += f" Il reste {remaining}."

            notices.append({
                'product': str(product.id),
                'product_name': product.name,
                'packages_opened': opened,
                'message': message,
            })
        return notices

    # -- Fidélité -----------------------------------------------------------
    #
    # Ces champs existent pour que le reçu n'ait plus à rejouer le barème du
    # programme. Le POS le faisait, et sur un barème par tranches - le défaut
    # d'alors - une vente de 5 000 CDF imprimait dix fois ce que la base
    # enregistrait. Le barème a disparu avec les points, le principe reste : on
    # ne recalcule RIEN ici, on lit le registre `LoyaltyTransaction`, seule
    # trace de ce qui a réellement été crédité ou débité.

    def _loyalty_rows(self, obj):
        """Lignes de fidélité de cette vente, chargées une seule fois."""
        cached = getattr(obj, '_loyalty_rows_cache', None)
        if cached is None:
            from apps.settings.models import LoyaltyTransaction

            cached = list(
                LoyaltyTransaction.objects
                .filter(sale=obj)
                .values_list('transaction_type', 'amount')
            )
            obj._loyalty_rows_cache = cached
        return cached

    def get_loyalty_earned(self, obj):
        """
        Cagnotte nette gagnée sur cette vente : les gains, moins leur annulation
        éventuelle. Un reçu réimprimé après annulation ne doit pas annoncer une
        cagnotte que le client n'a plus.
        """
        TxType = self._tx_types()
        return _money_out(sum(
            (montant for kind, montant in self._loyalty_rows(obj)
             if kind in (TxType.EARN, TxType.EARN_REVERSAL)),
            Decimal('0.00'),
        ))

    def get_loyalty_used(self, obj):
        """
        Cagnotte nette consommée, remise à la création et règlements ultérieurs
        confondus. Retournée positive : c'est un montant utilisé, le signe est
        porté par le libellé du reçu.
        """
        TxType = self._tx_types()
        total = sum(
            (montant for kind, montant in self._loyalty_rows(obj)
             if kind in (TxType.REDEEM, TxType.REDEEM_REVERSAL)),
            Decimal('0.00'),
        )
        return _money_out(-total)

    def get_loyalty_balance(self, obj):
        """Cagnotte du client après cette vente, 0 s'il n'en a pas encore."""
        from apps.settings.models import CustomerLoyalty

        if not obj.customer_id:
            return _money_out(Decimal('0.00'))
        balance = CustomerLoyalty.objects.filter(
            organization_id=obj.organization_id, customer_id=obj.customer_id,
        ).values_list('balance', flat=True).first()
        return _money_out(balance or Decimal('0.00'))

    def get_loyalty_program_active(self, obj):
        """
        Permet au reçu de décider d'imprimer le bloc fidélité sans second appel
        réseau au moment de l'impression.
        """
        from apps.settings.services import LoyaltyService

        return LoyaltyService.active_program(obj.organization) is not None

    def get_loyalty_max_redeemable(self, obj):
        """
        Part de CETTE facture encore réglable avec la cagnotte, dans sa devise.

        Exposé pour que l'interface n'ait pas à rejouer le plafond du programme.
        Elle proposait un « Maximum » borné par le seul reste à payer, que
        ``resolve_redemption`` refusait ensuite dès que
        ``max_redemption_percent`` était plus serré : le caissier lisait un
        montant utilisable, le saisissait, et se voyait répondre
        « Cagnotte inutilisable ».

        On appelle ici la fonction que ``apply_payment_to_sale`` applique
        lui-même, bornée par ``amount_due`` de la même façon : la règle n'existe
        qu'à un seul endroit et l'écran ne peut plus en diverger.
        """
        from apps.sales.services import remaining_loyalty_allowance
        from apps.settings.services import LoyaltyService

        program = LoyaltyService.active_program(obj.organization)
        if program is None:
            return '0.00'

        allowance = min(remaining_loyalty_allowance(obj, program), obj.amount_due)
        return str(max(Decimal('0.00'), allowance))

    @staticmethod
    def _tx_types():
        from apps.settings.models import LoyaltyTransaction
        return LoyaltyTransaction.TransactionType


class SaleUpdateSerializer(SaleDetailSerializer):
    """
    Mise à jour d'une vente : seules les annotations sont modifiables.

    ``SaleDetailSerializer`` servait aussi de serializer d'entrée à ``update`` /
    ``partial_update`` et laissait ``customer``, ``total``, ``amount_paid``,
    ``amount_due``, ``status`` et la devise writables. Un simple PATCH pouvait
    donc réécrire les montants sans toucher ``CustomerBalance``, solder une
    facture sans encaissement, ou déplacer la vente vers un autre client en
    laissant la dette chez l'ancien.

    Les montants d'une vente ne bougent que par un règlement, une annulation ou
    un retour : trois chemins qui passent tous par les services et tiennent la
    dette à jour. Le reste est en lecture seule.
    """

    class Meta(SaleDetailSerializer.Meta):
        read_only_fields = [
            'id', 'reference',
            'session', 'register', 'warehouse',
            'customer', 'sale_type', 'status', 'price_list',
            'subtotal', 'tax_amount', 'discount_amount', 'discount_percentage',
            'loyalty_redemption_amount', 'total',
            'amount_paid', 'amount_due', 'change_amount', 'change_currency',
            'currency', 'exchange_rate',
            'sold_by', 'sale_date', 'is_pos', 'receipt_printed',
            'created_at', 'updated_at',
        ]


class CagnotteLegacyMixin:
    """
    Accepte `points_used` d'un terminal qui ignore encore la cagnotte.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UNE OPÉRATION PEUT DORMIR DANS LA FILE D'UN TERMINAL.                   │
    │                                                                          │
    │ `sale.create` est un acte du journal, et son gestionnaire passe par CE   │
    │ serializer (`apps/sync/handlers.py`) : un caissier qui encaisse hors     │
    │ ligne la veille d'un déploiement pousse son corps APRÈS la bascule. Il   │
    │ porte `points_used`, exprimé en POINTS. Le lire comme un montant le      │
    │ sous-évaluerait d'un facteur `point_value` - le client aurait payé en    │
    │ cagnotte bien moins que ce que le caissier lui a annoncé, et le ticket   │
    │ qu'il tient dirait autre chose que la facture.                           │
    │                                                                          │
    │ On le multiplie donc par `legacy_point_value`, que la migration de       │
    │ bascule a figé sur le programme. Le champ et ce mixin sont droppables    │
    │ ensemble dès que le parc est à jour.                                     │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ SUR `sale.add_payment`, CE MIXIN NE PROTÈGE QUE LE CHEMIN HTTP, et il
      fallait le dire : le gestionnaire du journal appelle
      `apply_payment_to_sale` DIRECTEMENT, en lisant le payload clé par clé,
      sans jamais construire `SalePaymentSerializer`. Un alias posé ici ne
      l'atteint donc pas. Sans conséquence aujourd'hui - le terminal n'envoie
      aucune cagnotte sur cet acte (`features/ventes/actes.ts` ne pose ni
      `points_used` ni `loyalty_amount_used`), et le gestionnaire ne relaie
      d'ailleurs ni l'une ni l'autre clé. ⚠ Le jour où un règlement en cagnotte
      partira du comptoir, c'est le GESTIONNAIRE qu'il faudra câbler, et ce
      mixin n'y suffira pas : il n'est là que pour un appel REST direct.

    ⚠ UN TERMINAL À JOUR N'EMPRUNTE JAMAIS CE CHEMIN : la clé neuve l'emporte
      toujours, même à zéro. Sans quoi un caissier qui RENONCE à la cagnotte
      (0 envoyé explicitement) verrait resurgir un `points_used` d'un corps
      recomposé.
    """

    CLE_LEGACY = 'points_used'

    def to_internal_value(self, data):
        legacy = None
        if hasattr(data, 'get'):
            brut = data.get(self.CLE_LEGACY)
            neuf = data.get('loyalty_amount_used')
            if brut not in (None, '') and neuf in (None, ''):
                legacy = brut

        attrs = super().to_internal_value(data)
        if legacy is None:
            return attrs

        try:
            montant = Decimal(str(legacy))
        except (ArithmeticError, TypeError, ValueError):
            return attrs
        if montant <= 0:
            return attrs

        attrs['loyalty_amount_used'] = (montant * self._facteur_legacy()).quantize(
            Decimal('0.01')
        )
        return attrs

    def _facteur_legacy(self):
        """Valeur d'un point avant la bascule, ou 1 si elle est inconnue."""
        from apps.settings.models import LoyaltyProgram

        request = self.context.get('request')
        org_id = (
            request.headers.get('X-Organization-ID')
            if request is not None else None
        )
        if not org_id:
            return Decimal('1.00')
        valeur = (
            LoyaltyProgram.objects
            .filter(organization_id=org_id)
            .values_list('legacy_point_value', flat=True)
            .first()
        )
        return valeur if valeur and valeur > 0 else Decimal('1.00')


class SaleCreateSerializer(CagnotteLegacyMixin, serializers.ModelSerializer):
    """
    Serializer pour la création de vente (POS).
    Gère la création des items et paiements en une seule requête.
    """
    
    items = SaleItemCreateSerializer(many=True)
    payments = PaymentCreateSerializer(many=True, required=False)
    # Montant de cagnotte à employer sur cette vente, en devise PRINCIPALE.
    # `points_used` reste accepté en alias : voir `CagnotteLegacyMixin`.
    loyalty_amount_used = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False,
        min_value=Decimal('0'), default=Decimal('0'),
    )
    points_used = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, write_only=True,
        min_value=Decimal('0'),
    )
    global_discount_amount = serializers.DecimalField(
        max_digits=15,
        decimal_places=2,
        required=False,
        min_value=Decimal('0'),
        default=Decimal('0'),
    )

    class Meta:
        model = Sale
        fields = [
            'register', 'warehouse', 'customer', 'sale_type', 'price_list',
            'discount_percentage', 'global_discount_amount', 'currency', 'exchange_rate',
            'change_currency',
            'notes', 'internal_notes', 'due_date', 'is_pos',
            'items', 'payments', 'loyalty_amount_used', 'points_used',
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.core.serializer_helpers import scope_fk_to_org
        scope_fk_to_org(
            self, 'customer', 'register', 'warehouse', 'price_list'
        )

    def validate_discount_percentage(self, value):
        v = value if value is not None else Decimal("0")
        if v < 0:
            raise serializers.ValidationError("La remise globale ne peut pas être négative.")
        # Hard-cap absolu à 100% indépendant de la config org : une remise
        # de 100% revient à offrir la vente, au-delà n'a aucun sens métier.
        if v > Decimal("100"):
            raise serializers.ValidationError("La remise globale ne peut pas dépasser 100%.")
        request = self.context.get("request")
        max_p = Decimal("50")
        if request:
            oid = request.headers.get("X-Organization-ID")
            if oid:
                from apps.organizations.models import Organization
                org = Organization.objects.filter(id=oid).first()
                if org:
                    max_p = max_sale_discount_percent(org)
        if v > max_p:
            raise serializers.ValidationError(
                f"La remise globale ne peut pas dépasser {max_p}%."
            )
        return value

    def validate_exchange_rate(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError(
                "Le taux de change de la vente doit être strictement positif."
            )
        return value

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError("Au moins un article est requis.")
        return value

    def validate(self, data):
        """Validations globales de la vente."""
        items = data.get('items', [])
        warehouse = data.get('warehouse')
        is_pos = data.get('is_pos', True)
        register = data.get('register')

        # Vente POS : la caisse est obligatoire
        if is_pos and not register:
            raise serializers.ValidationError({
                'register': "Une caisse est obligatoire pour une vente POS."
            })

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ L'ENTREPÔT SE DÉDUIT DE LA CAISSE AVANT TOUT CONTRÔLE.           │
        # │                                                                  │
        # │ Il ne l'était qu'à l'enregistrement, APRÈS le contrôle de        │
        # │ périmètre de la vue : un caissier qui ne l'envoyait pas lisait   │
        # │ « Un entrepôt est requis pour votre compte », et le verrou        │
        # │ d'inventaire comme le stock se vérifiaient sans entrepôt. Le      │
        # │ contrôle vit ici, pour la vue comme pour le journal du terminal. │
        # └──────────────────────────────────────────────────────────────────┘
        if not warehouse and register is not None and register.warehouse_id:
            warehouse = register.warehouse
            data['warehouse'] = warehouse
        requete = self.context.get('request')
        if requete is not None:
            exiger_entrepot_actionnable_requete(
                requete, getattr(warehouse, 'id', None), allow_none=True,
            )

        # Récupérer l'organisation
        organization_id = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization_id)
        
        # Vérifier si des produits sont bloqués par un inventaire en cours
        from apps.inventory.models import InventorySession
        product_ids = [item['product'].id for item in items]
        request = self.context.get('request')
        wh_filter = None
        if warehouse:
            wh_filter = [warehouse.pk]
        elif request:
            m = get_membership_for_request(request)
            if m:
                scoped = entrepots_actionnables(m)
                if scoped is not None:
                    wh_filter = scoped

        if wh_filter is not None and len(wh_filter) == 0:
            locked_product_ids = set()
        else:
            locked_product_ids = InventorySession.get_all_locked_product_ids(
                org, warehouse_ids=wh_filter
            )
        
        blocked_products = []
        for item in items:
            if item['product'].id in locked_product_ids:
                blocked_products.append(item['product'].name)
        
        if blocked_products:
            # Récupérer les sessions qui bloquent ces produits
            locking_sessions = InventorySession.get_locking_sessions_for_products(
                org, product_ids, warehouse_ids=wh_filter
            )
            session_refs = [s.reference for s in locking_sessions]
            raise serializers.ValidationError({
                'items': f"Les produits suivants sont bloqués par un inventaire en cours ({', '.join(session_refs)}): {', '.join(blocked_products)}. "
                         f"Veuillez attendre la fin de l'inventaire pour effectuer cette vente."
            })
        
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ L'ASSORTIMENT, APRÈS LE VERROU D'INVENTAIRE ET AVANT LE STOCK.  │
        # │                                                                  │
        # │ Un article non disponible dans l'entrepôt de la vente ne s'y    │
        # │ vend pas, stock ou pas. « Stock insuffisant » sur un article    │
        # │ qui ne se vend plus ici enverrait chercher une marchandise que  │
        # │ l'entrepôt n'a pas le droit de vendre.                           │
        # └──────────────────────────────────────────────────────────────────┘
        if warehouse:
            from apps.inventory.assortiment import exiger_disponibles

            exiger_disponibles(product_ids, warehouse.pk)

        # Vérifier le stock si nécessaire.
        # Contrôle d'ergonomie : il refuse tôt et avec un message clair, mais ne
        # garantit rien - la vérité est établie sous verrou dans
        # `SaleStockService.apply_decrement`.
        if warehouse:
            from apps.inventory.models import Stock
            from apps.inventory.packaging import PackagingService

            # ┌──────────────────────────────────────────────────────────────┐
            # │ LE DISPONIBLE D'UNE LIGNE, LE MÊME SUR LES TROIS SURFACES.   │
            # │                                                              │
            # │ Σ (quantité − réservé) des rayons de l'article, pour la      │
            # │ VARIANTE de la ligne (aucune pour une vente sans variante),  │
            # │ dans l'entrepôt de la vente, tous emplacements confondus. Le │
            # │ terminal relit ce disponible dans ses tables tirées : une    │
            # │ règle différente ici, et il imprimerait un ticket refusé.    │
            # │                                                              │
            # │ ⚠ CUMULÉ PAR ARTICLE : deux lignes de 3 sur un rayon de 5    │
            # │ passaient chacune ce contrôle, et la seconde tombait au      │
            # │ décrément, sous un autre message.                            │
            # │                                                              │
            # │ Aucun entrepôt ne vend plus à découvert : le contrôle vaut   │
            # │ pour tous, et son code (`stock_insuffisant`) remonte au      │
            # │ premier niveau de la réponse, où les deux clients le lisent. │
            # └──────────────────────────────────────────────────────────────┘
            from django.db.models import Sum

            demandes = {}
            # Les lots PÉRIMÉS de l'entrepôt, pour tous les articles de la
            # vente, en une requête : ce qu'ils portent ne se vend pas.
            from apps.inventory.peremption import exiger_vendable, quantites_perimees

            perimes = quantites_perimees(
                warehouse.organization_id, warehouse,
                [
                    (i['product'].id, getattr(i.get('variant'), 'id', None))
                    for i in items if i['product'].track_inventory
                ],
            )
            for item in items:
                product = item['product']
                if product.track_inventory:
                    variante = item.get('variant')
                    cle = (product.id, getattr(variante, 'id', None))
                    demandes[cle] = demandes.get(cle, Decimal('0')) + item['quantity']
                    rayons = Stock.objects.filter(
                        product=product, variant=variante, warehouse=warehouse,
                    )
                    cumul = rayons.aggregate(
                        quantite=Sum('quantity'), reserve=Sum('reserved_quantity'),
                        vrac=Sum('loose_quantity'),
                    )
                    available = (cumul['quantite'] or 0) - (cumul['reserve'] or 0)
                    package_quantity = item.get('package_quantity') or 0

                    if demandes[cle] > available:
                        readable = PackagingService.format_quantity(
                            product, max(available, 0), cumul['vrac'] or 0,
                        )
                        message = (
                            f"Stock insuffisant pour {product.name}. "
                            f"Disponible : {readable}."
                        )
                        # Refuser une vente en gros sans dire ce qu'il reste
                        # laisserait le vendeur sans solution devant son client.
                        if package_quantity > 0 and available > 0:
                            message += (
                                f" Vous pouvez vendre ce qu'il reste au détail."
                            )
                        raise serializers.ValidationError({'items': serializers.ErrorDetail(
                            message, code='stock_insuffisant',
                        )})

                    # La marchandise est là, mais une partie est PÉRIMÉE : elle
                    # ne se vend pas, et le caissier doit savoir laquelle.
                    from apps.core.exceptions import LotPerime

                    try:
                        exiger_vendable(product, demandes[cle], available, perimes.get(cle))
                    except LotPerime as refus:
                        raise serializers.ValidationError({'items': serializers.ErrorDetail(
                            str(refus), code='lot_perime',
                        )})

                    # Vente en gros : on ne reconditionne pas des unités déjà
                    # sorties de leur emballage.
                    stock = rayons.first() if package_quantity > 0 else None
                    if stock is not None:
                        PackagingService.assert_sealed_available(
                            stock, product, package_quantity
                        )

        payments = data.get("payments") or []
        for p in payments:
            # Montant effectivement remis : tendered_amount prioritaire, sinon amount.
            amt = p.get("tendered_amount")
            if amt is None:
                amt = p.get("amount")
            if amt is not None and amt < 0:
                raise serializers.ValidationError({
                    "payments": "Les montants de paiement ne peuvent pas être négatifs."
                })
            # Vérification cross-tenant : DRF n'injecte pas le context dans
            # les serializers enfants instanciés via `many=True`, donc le
            # scoping de queryset ne peut pas être fait au niveau de
            # PaymentCreateSerializer. On rattrape ici.
            pm = p.get("payment_method")
            if pm is not None and getattr(pm, 'organization_id', None) and pm.organization_id != org.id:
                raise serializers.ValidationError({
                    'payments': "Mode de paiement invalide pour cette organisation."
                })

        # Idem : vérifier que chaque product appartient bien à l'org.
        for item in items:
            product = item.get('product')
            if product is not None and product.organization_id != org.id:
                raise serializers.ValidationError({
                    'items': f"Produit « {product.name} » invalide pour cette organisation."
                })

        # Règles métier sur le type de vente.
        sale_type = data.get('sale_type', 'retail')
        customer = data.get('customer')

        # Une vente à crédit exige un client identifié et actif.
        if sale_type == 'credit':
            if not customer:
                raise serializers.ValidationError({
                    'customer': "Un client est obligatoire pour une vente à crédit."
                })
            if not getattr(customer, 'is_active', True):
                raise serializers.ValidationError({
                    'customer': (
                        f"Le client « {customer.name} » est suspendu ou désactivé "
                        "et ne peut pas effectuer d'achat à crédit."
                    )
                })
            # `apply_debt` refuse déjà en fin de course, mais le caissier doit
            # l'apprendre avant d'avoir composé tout le panier.
            if not getattr(customer, 'allow_credit', True):
                raise serializers.ValidationError({
                    'customer': (
                        f"Le client « {customer.name} » n'est pas autorisé à "
                        "acheter à crédit. Activez l'autorisation de crédit sur "
                        "sa fiche."
                    )
                })

        # Une vente comptant (retail/wholesale) doit avoir au moins un paiement.
        # Pour différer le règlement, le caissier doit basculer en sale_type='credit'.
        if sale_type in ('retail', 'wholesale') and is_pos:
            total_paid = sum(
                ((p.get('tendered_amount') if p.get('tendered_amount') is not None
                  else p.get('amount')) or Decimal('0') for p in payments),
                Decimal('0'),
            )
            if total_paid <= 0:
                raise serializers.ValidationError({
                    'payments': (
                        "Une vente comptant doit avoir au moins un paiement. "
                        "Utilisez le type « crédit » pour différer le règlement."
                    )
                })

        return data

    def validate_global_discount_amount(self, value):
        v = value if value is not None else Decimal('0')
        if v < 0:
            raise serializers.ValidationError("La remise ne peut pas être négative.")
        return v

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items')
        payments_data = validated_data.pop('payments', [])
        validated_data.pop('points_used', None)
        cagnotte_demandee = validated_data.pop('loyalty_amount_used', 0) or 0
        global_discount_amount_input = validated_data.pop('global_discount_amount', Decimal('0')) or Decimal('0')

        # Générer la référence (le lock sur la dernière vente du jour évite la
        # race condition entre deux requêtes simultanées qui tireraient le même
        # MAX et produiraient une référence en doublon).
        from apps.core.utils import ReferenceGenerator
        organization = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization)

        request = self.context['request']

        # Une vente encaissée hors ligne apporte SA référence, déjà imprimée sur
        # le ticket que le client a emporté. La réécrire ici donnerait deux
        # numéros pour une seule vente, ce qui est précisément le défaut que la
        # numérotation serveur avait été créée pour supprimer. Sa forme
        # (VT-AAAAMMJJ-XXXX-nnnn, avec le code du terminal) ne peut pas entrer en
        # collision avec la série du serveur.
        if not validated_data.get('reference'):
            # Lock pour la génération de référence : on verrouille la dernière
            # vente du jour pour l'org. C'est suffisant car ReferenceGenerator
            # lit le MAX.
            from django.utils import timezone as _tz
            # Le MÊME jour que `generate_sale_reference`, qui est local : en UTC,
            # le verrou portait sur les ventes de la veille entre 23 h et minuit.
            today_prefix = f"VT-{_tz.localdate().strftime('%Y%m%d')}"
            _ = list(
                Sale.objects.select_for_update().filter(
                    organization=org, reference__startswith=today_prefix
                ).order_by('-reference').values_list('id', flat=True)[:1]
            )
            validated_data['reference'] = ReferenceGenerator.generate_sale_reference(org)
        validated_data['organization'] = org
        validated_data['sold_by'] = request.user

        # Récupérer la session active si POS
        if validated_data.get('is_pos') and validated_data.get('register'):
            session = RegisterSession.objects.filter(
                register=validated_data['register'],
                status='open'
            ).first()

            # Vente POS sans session ouverte → refus
            if session is None:
                raise serializers.ValidationError({
                    'register': "Aucune session ouverte sur cette caisse. "
                                "Veuillez ouvrir une session avant d'encaisser."
                })

            # ┌──────────────────────────────────────────────────────────────┐
            # │ ON NE VEND QUE DANS SA PROPRE SESSION, QUEL QUE SOIT LE RÔLE.│
            # │                                                              │
            # │ Un gérant pouvait vendre dans la session d'un caissier : ses │
            # │ ventes entraient dans un tiroir qu'il ne comptait pas, et le │
            # │ Z du caissier annonçait un excédent qu'il n'avait pas        │
            # │ encaissé. Une session se CLÔTURE par tout membre de          │
            # │ l'entrepôt ; elle ne sert à VENDRE qu'à celui qui l'a        │
            # │ ouverte. Les autres ouvrent la leur, sur une autre caisse.   │
            # └──────────────────────────────────────────────────────────────┘
            if session.opened_by_id != request.user.id:
                qui = session.opened_by.full_name if session.opened_by else "un autre utilisateur"
                raise serializers.ValidationError({
                    'register': ErrorDetail(
                        f"Cette caisse est tenue par {qui} : on ne vend que dans sa "
                        "propre session. Ouvrez la vôtre sur une autre caisse.",
                        code='session_d_un_autre',
                    )
                })

            validated_data['session'] = session

            # Si pas de warehouse spécifié, utiliser celui de la caisse
            if not validated_data.get('warehouse') and validated_data['register'].warehouse:
                validated_data['warehouse'] = validated_data['register'].warehouse
        
        # Fallback: utiliser l'entrepôt par défaut si aucun n'est spécifié
        if not validated_data.get('warehouse'):
            from apps.inventory.models import Warehouse
            default_warehouse = Warehouse.objects.filter(
                organization=org,
                is_default=True,
                is_active=True,
                is_deleted=False
            ).first()
            if not default_warehouse:
                default_warehouse = Warehouse.objects.filter(
                    organization=org,
                    is_active=True,
                    is_deleted=False
                ).first()
            if default_warehouse:
                validated_data['warehouse'] = default_warehouse
        
        # Créer la vente
        sale = Sale.objects.create(**validated_data)
        warehouse = sale.warehouse
        
        # Import pour la gestion du stock (FIFO uniquement ici ; la décrémentation
        # est centralisée dans `SaleStockService.apply_decrement` appelée plus bas).
        from apps.inventory import lots
        TWO_PLACES = Decimal('0.01')
        
        # Créer les items - SaleItem.save() calcule et arrondit tous les montants
        for item_data in items_data:
            product = item_data['product']
            variant = item_data.get('variant')
            quantity = item_data['quantity']
            # Priorité : prix fourni par le frontend > prix du variant > prix du produit.
            variant_price = getattr(variant, 'selling_price', None) if variant else None
            unit_price = (
                item_data.get('unit_price')
                or (variant_price if variant_price and variant_price > 0 else None)
                or product.selling_price
            )
            discount_pct = item_data.get('discount_percentage', Decimal('0.00'))
            tax_rate = item_data.get('tax_rate') or (product.tax_rate if product.is_taxable else Decimal('0.00'))
            
            # Déterminer le cost_price via FIFO si le produit a un suivi de stock
            cost_price = product.cost_price
            batch = None
            
            if product.track_inventory and warehouse:
                # Le coût des lots que la sortie PRENDRA, dans son ordre (en date
                # d'abord, échéance la plus proche d'abord) : `lots.planifier`
                # rejoue `lots.sortir` sans rien écrire.
                plan = lots.planifier(org, product, item_data.get('variant'), warehouse, quantity)
                cout_des_lots = lots.cout_du_plan(plan)
                if cout_des_lots is not None:
                    cost_price = cout_des_lots
                    if len(plan) == 1:
                        batch = plan[0][0]
            
            SaleItem.objects.create(
                sale=sale,
                organization=org,
                product=product,
                variant=item_data.get('variant'),
                batch=batch,
                quantity=quantity,
                unit_price=unit_price,
                cost_price=cost_price,
                # Conditionnement : `packaging_factor` est le snapshot posé par
                # le serializer, jamais une valeur du client.
                package_quantity=item_data.get('package_quantity') or Decimal('0.000'),
                package_unit_price=item_data.get('package_unit_price'),
                packaging_factor=item_data.get('packaging_factor'),
                discount_percentage=discount_pct,
                tax_rate=tax_rate,
                notes=item_data.get('notes', ''),
                # La devise ANNONCÉE pour cette ligne. Vide : elle suit la
                # facture, et `ventiler` l'y ramènera. Le TAUX, lui, n'est
                # jamais accepté du client - le serveur le résout.
                price_currency=(item_data.get('price_currency') or ''),
            )
        
        # Relire les valeurs réelles sauvegardées par SaleItem.save().
        # ⚠ MATÉRIALISÉ : `sale.items.all()` est un queryset PARESSEUX, et
        # `ventiler` pose `price_currency` sur chaque ligne avant de les
        # enregistrer en lot. Sur un queryset, chaque parcours rend des objets
        # NEUFS : les valeurs résolues seraient perdues entre la boucle et
        # l'écriture, sans qu'aucune erreur ne le dise.
        saved_items = list(sale.items.all())
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LES LIGNES NE SE SOMMENT PAS SANS REGARDER LEUR DEVISE.          │
        # │                                                                  │
        # │ Ces trois sommes additionnaient `item.subtotal` sans rien         │
        # │ demander : juste tant qu'une vente n'avait qu'une devise, faux    │
        # │ dès qu'une ligne est annoncée en francs sur une facture en        │
        # │ dollars. `ventiler` écrit un sous-total PAR devise - ce que le    │
        # │ client lit sur son ticket - et rend ces trois-là déjà convertis   │
        # │ au taux FIGÉ de chaque ligne.                                     │
        # └──────────────────────────────────────────────────────────────────┘
        from .currency_totals import ventiler
        items_subtotal, items_discount_total, tax_total = ventiler(sale, saved_items)
        
        # Calculer les totaux de la vente
        sale.subtotal = items_subtotal.quantize(TWO_PLACES)
        sale.tax_amount = tax_total.quantize(TWO_PLACES)
        
        # Remise globale (montant fixe prioritaire, sinon pourcentage legacy)
        net_after_item_discounts = items_subtotal - items_discount_total
        global_discount = Decimal('0.00')
        if global_discount_amount_input > 0:
            global_discount = global_discount_amount_input.quantize(TWO_PLACES)
            if global_discount > net_after_item_discounts:
                raise DRFValidationError(
                    "La remise ne peut pas dépasser le montant après remises articles."
                )
            sale.discount_percentage = Decimal('0.00')
        elif sale.discount_percentage > 0:
            global_discount = (net_after_item_discounts * sale.discount_percentage / 100).quantize(TWO_PLACES)
        
        # discount_amount = total de toutes les remises (articles + globale)
        sale.discount_amount = (items_discount_total + global_discount).quantize(TWO_PLACES)

        # Cagnotte : appliquée comme réduction effective AVANT le total. Bornée
        # par le solde du client, par la part de la facture que le programme
        # autorise à régler en cagnotte, et par le total tentatif (pas de total
        # négatif). Le plafond garantit qu'il reste toujours un montant à
        # encaisser en monnaie.
        loyalty_resolution = None
        sale.loyalty_redemption_amount = Decimal('0.00')
        if cagnotte_demandee > 0 and sale.customer:
            from apps.settings.services import LoyaltyService
            tentative_total = (items_subtotal - sale.discount_amount + tax_total).quantize(TWO_PLACES)
            program = LoyaltyService.active_program(org)
            max_redeemable = (
                program.max_redeemable_amount(tentative_total)
                if program else Decimal('0.00')
            )
            loyalty_resolution = LoyaltyService.resolve_redemption(
                sale.customer, org, cagnotte_demandee, max_redeemable,
                target_currency=sale.currency,
            )
            if loyalty_resolution:
                sale.discount_amount = (sale.discount_amount + loyalty_resolution['amount']).quantize(TWO_PLACES)
                sale.loyalty_redemption_amount = loyalty_resolution['amount']

        # total = subtotal - toutes remises + taxes
        sale.total = (items_subtotal - sale.discount_amount + tax_total).quantize(TWO_PLACES)
        if sale.total < 0:
            raise DRFValidationError("Le total de la vente ne peut pas être négatif.")
        sale.amount_due = sale.total

        # Créer les paiements - conversion multi-devise centralisée : chaque
        # règlement peut être dans une devise différente de la facture (le client
        # peut même en cumuler deux). `create_payment` convertit `tendered_amount`
        # (devise du règlement) vers la devise de la vente et remplit `amount`.
        from .services import create_payment, resolve_change
        user = self.context['request'].user
        created_payments = []
        total_paid = Decimal('0.00')
        for payment_data in payments_data:
            payment = create_payment(
                sale, user,
                payment_method=payment_data.get('payment_method'),
                tendered_amount=payment_data.get('tendered_amount'),
                amount=payment_data.get('amount'),
                currency=payment_data.get('currency'),
                exchange_rate=payment_data.get('exchange_rate'),
                reference=payment_data.get('reference', '') or '',
                notes=payment_data.get('notes', '') or '',
            )
            created_payments.append(payment)
            total_paid += payment.amount

        sale.amount_paid = total_paid.quantize(TWO_PLACES)
        sale.amount_due = (sale.total - sale.amount_paid).quantize(TWO_PLACES)

        # Formule UNIQUE, partagée avec `consume_advance` et
        # `apply_payment_to_sale` : elle était écrite cinq fois, et les copies
        # avaient déjà divergé sur le cas `pending`.
        from .services import recalculer_solde_et_statut
        recalculer_solde_et_statut(sale)
        change_amount = sale.change_amount or Decimal('0.00')
        change_currency = sale.change_currency or sale.currency

        sale.save()

        # Mouvements de caisse : une ENTRÉE par règlement (dans la devise
        # réellement remise) + la monnaie rendue en SORTIE. Le tiroir reflète
        # ainsi chaque devise physiquement présente.
        if created_payments:
            from apps.cashbook.services import record_sale_payment_income, record_change
            for payment in created_payments:
                record_sale_payment_income(org, sale, payment, user)
            if change_amount > 0:
                record_change(org, sale, change_amount, change_currency, user)
        
        # ┌─────────────────────────────────────────────────────────────────────┐
        # │ LA MARCHANDISE SORT À L'ÉMISSION, PAYÉE OU NON.                     │
        # │                                                                     │
        # │ La garde était `status == 'completed'`, et le statut ne vient que du │
        # │ montant payé (plus haut) : une vente à crédit sortait en `pending`   │
        # │ et son stock n'était JAMAIS retiré - il ne l'était qu'au règlement.  │
        # │ Le client, lui, était parti avec les articles.                       │
        # │                                                                     │
        # │ C'était en outre incohérent avec le pré-contrôle de stock, qui       │
        # │ s'exécute pour TOUTES les ventes et refuse si le stock manque : le   │
        # │ serveur vérifiait un stock qu'il ne retirait pas.                    │
        # │                                                                     │
        # │ `draft` est exclu - un brouillon n'engage rien - et `cancelled` ne   │
        # │ peut pas se produire ici, mais le dire ferme le cas pour de bon.    │
        # └─────────────────────────────────────────────────────────────────────┘
        #
        # Décrémentation centralisée : FIFO sur les lots + re-check
        # `allow_negative_stock` sous lock + StockMovement, le tout idempotent
        # (`is_committed`). Les deux autres appelants - `apply_payment_to_sale`
        # au basculement vers `completed`, et `register_sale_debt` quand une
        # avance solde tout - deviennent donc des no-op sur une vente déjà
        # décrémentée. Ils RESTENT : ils sont le seul chemin de décrément des
        # ventes déjà en base qui n'ont jamais été décrémentées.
        if sale.status not in ('draft', 'cancelled') and warehouse:
            from .services import SaleStockService
            SaleStockService.apply_decrement(sale, self.context['request'].user)
        
        # Inscrire la dette dès qu'il reste quelque chose à payer, quel que soit
        # le `sale_type` : une vente au détail laissée partiellement payée est
        # une dette réelle. Avant, seul `sale_type='credit'` alimentait le solde,
        # et le reste à payer d'une vente au détail n'apparaissait nulle part
        # dans la gestion de la dette.
        #
        # `amount_due` est déjà net de l'acompte encaissé plus haut.
        #
        # `register_sale_debt` consomme aussi l'avance éventuelle du client dans
        # la devise de la facture : sans cela la vente restait `pending` avec un
        # `amount_due` positif alors que le client ne devait plus rien.
        if sale.customer and sale.amount_due > 0:
            from .services import register_sale_debt

            register_sale_debt(
                sale, self.context['request'].user,
                notes=(
                    f"Vente à crédit {sale.reference}"
                    if sale.sale_type == 'credit'
                    else f"Reste à payer sur vente {sale.reference}"
                ),
            )

        # Persister le débit de cagnotte et sa ligne de registre maintenant que
        # la vente est sauvegardée (FK loyalty_transaction.sale → sale.id).
        from apps.settings.services import LoyaltyService
        if loyalty_resolution:
            LoyaltyService.persist_redemption(
                sale, loyalty_resolution, user=self.context['request'].user,
            )

        # Créditer la cagnotte si applicable
        if sale.status == 'completed' and sale.customer:
            LoyaltyService.award_for_sale(
                sale, user=self.context['request'].user,
            )

        return sale


class SalePaymentSerializer(CagnotteLegacyMixin, serializers.Serializer):
    """Serializer pour ajouter un paiement à une vente existante.

    ``amount`` = montant remis dans ``currency`` (compat historique). Un split
    multi-devise se fait via plusieurs appels ``add-payment`` successifs.
    ``change_currency`` : devise de la monnaie rendue si le règlement solde la vente.
    ``loyalty_amount_used`` : part de la cagnotte à convertir en règlement sur
    cette facture. Contrairement au POS (où la remise précède l'émission de la
    facture), un règlement en cagnotte sur une facture DÉJÀ émise ne modifie pas
    son total : il s'impute comme n'importe quel autre moyen de paiement.
    """

    payment_method = serializers.UUIDField(required=False, allow_null=True)
    amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, default=Decimal('0.00'),
    )
    # Montant de cagnotte à employer sur cette vente, en devise PRINCIPALE.
    # `points_used` reste accepté en alias : voir `CagnotteLegacyMixin`.
    loyalty_amount_used = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False,
        min_value=Decimal('0'), default=Decimal('0'),
    )
    points_used = serializers.DecimalField(
        max_digits=15, decimal_places=2, required=False, write_only=True,
        min_value=Decimal('0'),
    )
    currency = serializers.CharField(max_length=3, required=False, allow_blank=True)
    exchange_rate = serializers.DecimalField(
        max_digits=15, decimal_places=6, required=False
    )
    change_currency = serializers.CharField(max_length=3, required=False, allow_blank=True)
    reference = serializers.CharField(required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        attrs.pop('points_used', None)
        amount = attrs.get('amount') or Decimal('0.00')
        cagnotte = attrs.get('loyalty_amount_used') or 0
        if amount <= 0 and cagnotte <= 0:
            raise serializers.ValidationError(
                "Indiquez un montant à encaisser ou une part de cagnotte à utiliser."
            )
        if amount > 0 and not attrs.get('payment_method'):
            raise serializers.ValidationError(
                {'payment_method': "Moyen de paiement requis pour un règlement en argent."}
            )
        return attrs


# =============================================================================
# SALE RETURN SERIALIZERS
# =============================================================================

class SaleReturnItemSerializer(serializers.ModelSerializer):
    """Serializer pour les articles de retour."""
    
    product_name = serializers.CharField(
        source='original_item.product.name', read_only=True
    )
    
    class Meta:
        model = SaleReturnItem
        fields = [
            'id', 'original_item', 'product_name',
            'quantity', 'unit_price', 'total',
            'reason', 'restock'
        ]
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE PRIX ET LE TOTAL SONT DITS PAR LE SERVEUR, PAS PAR LE CLIENT. │
        # │                                                                  │
        # │ `SaleReturnCreateSerializer.create` les relit sur la ligne de    │
        # │ FACTURE (`original_item.unit_price`) et recalcule le total : ce  │
        # │ que le client enverrait serait jeté. Les laisser obligatoires    │
        # │ faisait donc refuser tout retour dont le corps ne portait pas    │
        # │ deux valeurs que le serveur n'allait pas lire - c'est ce qui     │
        # │ rendait la création IMPOSSIBLE depuis le back-office, alors que  │
        # │ le terminal passait pour les envoyer.                            │
        # │                                                                  │
        # │ Un montant de remboursement ne se prend pas dans une requête :   │
        # │ le prix qui fait foi est celui auquel la marchandise a été       │
        # │ vendue.                                                          │
        # └──────────────────────────────────────────────────────────────────┘
        read_only_fields = ['id', 'unit_price', 'total']


class SaleReturnListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de retours."""
    
    original_sale_reference = serializers.CharField(
        source='original_sale.reference', read_only=True
    )
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    
    class Meta:
        model = SaleReturn
        fields = [
            'id', 'reference', 'original_sale', 'original_sale_reference',
            'return_type', 'status', 'status_display',
            'total_amount', 'refund_amount',
            'return_date'
        ]
        read_only_fields = ['id', 'reference', 'return_date']


class SaleReturnDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'un retour."""
    
    original_sale_reference = serializers.CharField(
        source='original_sale.reference', read_only=True
    )
    created_by_name = serializers.CharField(
        source='created_by.full_name', read_only=True
    )
    approved_by_name = serializers.CharField(
        source='approved_by.full_name', read_only=True
    )
    items = SaleReturnItemSerializer(many=True, read_only=True)
    
    class Meta:
        model = SaleReturn
        fields = [
            'id', 'reference', 'original_sale', 'original_sale_reference',
            'return_type', 'status',
            'total_amount', 'refund_amount', 'reason',
            'created_by', 'created_by_name',
            'approved_by', 'approved_by_name',
            'return_date', 'approved_at',
            'items', 'created_at'
        ]
        read_only_fields = ['id', 'reference', 'return_date', 'created_at']


class SaleReturnCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création de retour."""
    
    items = SaleReturnItemSerializer(many=True)
    
    class Meta:
        model = SaleReturn
        fields = ['original_sale', 'return_type', 'reason', 'items']

    @staticmethod
    def _nombre(valeur):
        """« 2 » plutôt que « 2.000 » : le message est lu par un commerçant."""
        return f"{valeur.normalize():f}" if valeur == valeur.to_integral() else f"{valeur}"

    @staticmethod
    def _deja_rendu(items):
        """
        Quantité déjà rendue par ligne de facture, retours rejetés exclus.

        Une seule requête groupée : une par ligne ferait autant d'allers-retours
        qu'il y a d'articles dans le panier rendu.
        """
        from django.db.models import Sum

        ids = [item['original_item'].id for item in items]
        # ⚠ L'annotation ne peut PAS s'appeler `total` : `SaleItem` porte déjà
        # un champ de ce nom, et Django refuse la collision par un `ValueError`
        # - donc un 500 sur la création de TOUT retour.
        #
        # ⚠ La MÊME expression que celle exposée sur la fiche de vente
        # (`returned_quantity_expression`) : l'écran propose une borne, le
        # serveur la fait respecter, et deux définitions finiraient par
        # accepter ici ce que l'autre annonçait comme impossible.
        lignes = (
            SaleItem.objects.filter(id__in=ids)
            .annotate(_deja=returned_quantity_expression())
            .values_list('id', '_deja')
        )
        return {pk: deja or Decimal('0') for pk, deja in lignes}

    def validate(self, data):
        items = data.get('items', [])
        if not items:
            raise serializers.ValidationError({
                'items': "Au moins un article est requis."
            })

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LA MÊME MARCHANDISE POUVAIT ÊTRE RENDUE DEUX FOIS.               │
        # │                                                                  │
        # │ Le contrôle comparait la quantité rendue à la quantité VENDUE, et │
        # │ ne regardait pas ce qui avait DÉJÀ été rendu sur cette ligne. Un  │
        # │ client rendant deux flacons pouvait donc voir le même retour      │
        # │ enregistré, approuvé, puis recommencé : le stock revenait deux    │
        # │ fois en rayon et la caisse remboursait deux fois une marchandise  │
        # │ vendue une seule fois. Rien ne le signalait, et le rapprochement  │
        # │ ne se ferait qu'à l'inventaire suivant.                           │
        # │                                                                  │
        # │ Les retours REJETÉS ne consomment rien - ils n'ont rien remis en  │
        # │ stock ni remboursé. Les BROUILLONS, si : deux brouillons portant  │
        # │ les mêmes unités seraient tous deux approuvables, et c'est le     │
        # │ même défaut pris une décision plus tard.                          │
        # └──────────────────────────────────────────────────────────────────┘
        # ⚠ LE CUMUL SE FAIT DANS LA BOUCLE, et pas seulement avant elle.
        # `_deja_rendu` photographie l'état AVANT la requête : deux lignes du
        # MÊME envoi désignant la même ligne de facture seraient sinon
        # comparées toutes deux au même reste, et passeraient toutes deux.
        # `SaleReturnItem` n'a aucune contrainte d'unicité, donc rien en aval
        # ne rattraperait le doublon - c'est l'invariant que ce bloc existe
        # pour tenir, contourné par un corps forgé ou rejoué.
        deja_rendu = self._deja_rendu(items)
        reclame_ici = {}
        for item in items:
            original_item = item['original_item']
            rendu = (
                deja_rendu.get(original_item.id, Decimal('0'))
                + reclame_ici.get(original_item.id, Decimal('0'))
            )
            reste = original_item.quantity - rendu
            if item['quantity'] > reste:
                nom = (
                    original_item.product.name
                    if original_item.product_id
                    else original_item.description
                )
                if rendu > 0:
                    raise serializers.ValidationError({
                        'items': (
                            f"{nom} : {self._nombre(rendu)} sur "
                            f"{self._nombre(original_item.quantity)} ont déjà été rendus. "
                            f"Il en reste {self._nombre(reste)} à rendre."
                        )
                    })
                raise serializers.ValidationError({
                    'items': f"Quantité de retour supérieure à la quantité vendue pour {nom}"
                })

            reclame_ici[original_item.id] = (
                reclame_ici.get(original_item.id, Decimal('0')) + item['quantity']
            )

        # Vérifier le périmètre entrepôt sur la vente d'origine
        original_sale = data.get('original_sale')
        request = self.context.get('request')
        if request and original_sale is not None:
            m = get_membership_for_request(request)
            # Un retour remet de la marchandise en rayon : c'est une ACTION dans
            # l'entrepôt de la vente, qui doit être affecté ET actif.
            if m and original_sale.warehouse_id is not None:
                exiger_entrepot_actionnable(
                    m, original_sale.warehouse_id, champ='original_sale',
                )

        return data

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        
        organization = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization)
        
        # Générer la référence
        from django.utils import timezone
        today = timezone.now()
        prefix = f"RET{today.strftime('%Y%m%d')}"
        
        last = SaleReturn.objects.filter(
            organization=org,
            reference__startswith=prefix
        ).order_by('-reference').first()
        
        if last:
            try:
                num = int(last.reference.split('-')[-1]) + 1
            except:
                num = 1
        else:
            num = 1
        
        validated_data['reference'] = f"{prefix}-{num:04d}"
        validated_data['organization'] = org
        validated_data['created_by'] = self.context['request'].user
        
        sale_return = SaleReturn.objects.create(**validated_data)
        
        total_amount = Decimal('0.00')
        for item_data in items_data:
            original_item = item_data['original_item']
            quantity = item_data['quantity']
            unit_price = original_item.unit_price
            total = quantity * unit_price
            
            SaleReturnItem.objects.create(
                sale_return=sale_return,
                organization=org,
                original_item=original_item,
                quantity=quantity,
                unit_price=unit_price,
                total=total,
                reason=item_data.get('reason', ''),
                restock=item_data.get('restock', True)
            )
            
            total_amount += total
        
        sale_return.total_amount = total_amount
        sale_return.refund_amount = total_amount
        sale_return.save()
        
        return sale_return


# =============================================================================
# QUOTATION SERIALIZERS
# =============================================================================

class QuotationItemSerializer(serializers.ModelSerializer):
    """Serializer pour les lignes de devis."""
    
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    
    class Meta:
        model = QuotationItem
        fields = [
            'id', 'product', 'product_name', 'product_sku', 'variant',
            'description', 'quantity', 'unit_price',
            'discount_percentage', 'tax_rate', 'total'
        ]
        read_only_fields = ['id', 'total']


class QuotationListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de devis."""
    
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)
    items_count = serializers.SerializerMethodField()
    
    class Meta:
        model = Quotation
        fields = [
            'id', 'reference', 'customer', 'customer_name',
            'warehouse', 'warehouse_name',
            'status', 'status_display',
            'subtotal', 'total', 'valid_until',
            'items_count', 'created_at'
        ]
        read_only_fields = ['id', 'reference', 'created_at']

    def get_items_count(self, obj):
        return obj.items.count()


class QuotationDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'un devis."""
    
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.full_name', read_only=True)
    warehouse_name = serializers.CharField(source='warehouse.name', read_only=True, default=None)
    items = QuotationItemSerializer(many=True, read_only=True)
    
    class Meta:
        model = Quotation
        fields = [
            'id', 'reference', 'customer', 'customer_name',
            'warehouse', 'warehouse_name',
            'status', 'subtotal', 'tax_amount', 'discount_amount', 'total',
            'valid_until', 'notes', 'terms',
            'created_by', 'created_by_name',
            'converted_sale', 'items',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at']


def entrepot_de_devis_par_defaut(membre):
    """
    L'entrepôt qui s'impose sans être choisi, ou `None`.

    Un membre borné qui n'agit que dans UN entrepôt actif : celui-là. Le
    propriétaire : l'entrepôt principal actif. Entre plusieurs dépôts, on ne
    devine RIEN : deviner rattacherait le devis à la mauvaise boutique.
    """
    from apps.inventory.models import Warehouse

    ids = entrepots_actionnables(membre)
    actifs = Warehouse.objects.filter(
        organization_id=membre.organization_id, is_deleted=False, is_active=True,
    )
    if ids is None:
        return actifs.filter(is_default=True).first()
    candidats = list(actifs.filter(id__in=ids)[:2])
    return candidats[0] if len(candidats) == 1 else None


class QuotationCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création de devis."""
    
    items = QuotationItemSerializer(many=True)
    
    class Meta:
        model = Quotation
        fields = [
            'customer', 'warehouse', 'valid_until', 'notes', 'terms', 'items'
        ]
        extra_kwargs = {'warehouse': {'required': False, 'allow_null': True}}

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError("Au moins un article est requis.")
        return value

    def validate(self, data):
        """
        L'entrepôt d'un devis : celui qu'on désigne, sinon celui qui s'impose.

        ⚠ Toléré ABSENT : un devis créé par un terminal antérieur n'en porte
        pas, et le mettre en quarantaine pour cela serait pire que le laisser
        sans entrepôt (il reste alors visible, comme les devis anciens).
        """
        requete = self.context.get('request')
        membre = get_membership_for_request(requete) if requete is not None else None
        entrepot = data.get('warehouse')
        if entrepot is not None:
            exiger_entrepot_actionnable(membre, entrepot.id)
        elif membre is not None:
            data['warehouse'] = entrepot_de_devis_par_defaut(membre)
        if data.get('warehouse') is not None:
            # Un devis se chiffre sur ce que l'entrepôt VEND : sa conversion
            # serait refusée sur un article qui n'y est pas disponible.
            from apps.inventory.assortiment import exiger_disponibles

            exiger_disponibles(
                [i['product'].id for i in data.get('items') or []], data['warehouse'].id,
                verbe='le chiffrer',
            )
        return data

    def create(self, validated_data):
        items_data = validated_data.pop('items')
        
        organization = self.context['request'].headers.get('X-Organization-ID')
        from apps.organizations.models import Organization
        org = Organization.objects.get(id=organization)
        
        # Générer la référence
        from django.utils import timezone
        today = timezone.now()
        prefix = f"DEV{today.strftime('%Y%m%d')}"
        
        last = Quotation.objects.filter(
            organization=org,
            reference__startswith=prefix
        ).order_by('-reference').first()
        
        if last:
            try:
                num = int(last.reference.split('-')[-1]) + 1
            except:
                num = 1
        else:
            num = 1
        
        validated_data['reference'] = f"{prefix}-{num:04d}"
        validated_data['organization'] = org
        validated_data['created_by'] = self.context['request'].user
        
        quotation = Quotation.objects.create(**validated_data)
        
        subtotal = Decimal('0.00')
        tax_total = Decimal('0.00')
        
        for item_data in items_data:
            product = item_data['product']
            quantity = item_data['quantity']
            unit_price = item_data.get('unit_price') or product.selling_price
            discount_pct = item_data.get('discount_percentage', Decimal('0.00'))
            tax_rate = item_data.get('tax_rate', Decimal('0.00'))
            
            item_subtotal = quantity * unit_price
            discount = item_subtotal * (discount_pct / 100)
            taxable = item_subtotal - discount
            tax = taxable * (tax_rate / 100)
            item_total = taxable + tax
            
            QuotationItem.objects.create(
                quotation=quotation,
                organization=org,
                product=product,
                variant=item_data.get('variant'),
                description=item_data.get('description', ''),
                quantity=quantity,
                unit_price=unit_price,
                discount_percentage=discount_pct,
                tax_rate=tax_rate,
                total=item_total
            )
            
            subtotal += item_subtotal
            tax_total += tax
        
        quotation.subtotal = subtotal
        quotation.tax_amount = tax_total
        quotation.total = subtotal + tax_total
        quotation.save()
        
        return quotation
