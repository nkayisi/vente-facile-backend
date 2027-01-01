from rest_framework import serializers
from .models import ReportTemplate, SavedReport, Dashboard, DashboardWidget


class ReportTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReportTemplate
        fields = [
            'id', 'name', 'code', 'description', 'report_type',
            'query_config', 'columns', 'filters', 'grouping', 'sorting',
            'chart_config', 'is_system', 'is_active', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class SavedReportSerializer(serializers.ModelSerializer):
    template_name = serializers.CharField(source='template.name', read_only=True)
    
    class Meta:
        model = SavedReport
        fields = [
            'id', 'name', 'template', 'template_name', 'parameters',
            'is_scheduled', 'frequency', 'schedule_time', 'schedule_day',
            'recipients', 'last_run', 'next_run', 'created_at'
        ]
        read_only_fields = ['id', 'last_run', 'next_run', 'created_at']


class DashboardWidgetSerializer(serializers.ModelSerializer):
    class Meta:
        model = DashboardWidget
        fields = [
            'id', 'name', 'widget_type', 'config',
            'position_x', 'position_y', 'width', 'height'
        ]


class DashboardSerializer(serializers.ModelSerializer):
    widgets = DashboardWidgetSerializer(many=True, read_only=True)
    
    class Meta:
        model = Dashboard
        fields = [
            'id', 'name', 'description', 'layout',
            'is_default', 'is_shared', 'widgets', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


# ============================================================================
# STATISTICS SERIALIZERS
# ============================================================================

class SalesStatsSerializer(serializers.Serializer):
    """Statistiques des ventes"""
    total_sales = serializers.DecimalField(max_digits=15, decimal_places=2)
    total_orders = serializers.IntegerField()
    average_order_value = serializers.DecimalField(max_digits=15, decimal_places=2)
    # ⚠ `IntegerField` TRONQUAIT, et c'est le TROISIÈME champ de la série.
    # La source est un `Coalesce(Sum('quantity'), ..., output_field=DecimalField())`
    # à trois décimales : une journée à 0,5 kg de farine vendu s'affichait donc
    # « 0 article vendu ». Ses deux voisins `TopProductSerializer.quantity_sold`
    # et `SalesByCategorySerializer.quantity_sold` ont été corrigés et portent
    # le commentaire qui nomme le défaut ; celui-là a été oublié.
    #
    # L'asymétrie était prouvée : le même chiffre exporté passe par
    # `format_quantity()` et garde, lui, ses décimales.
    total_items_sold = serializers.DecimalField(max_digits=15, decimal_places=3)
    completed_sales = serializers.IntegerField()
    pending_sales = serializers.IntegerField()
    cancelled_sales = serializers.IntegerField()
    
    # Comparaison période précédente
    sales_growth = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    orders_growth = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)


class SalesByPeriodSerializer(serializers.Serializer):
    """Ventes par période (jour/semaine/mois)"""
    period = serializers.CharField()
    total = serializers.DecimalField(max_digits=15, decimal_places=2)
    count = serializers.IntegerField()


class TopProductSerializer(serializers.Serializer):
    """Produits les plus vendus"""
    product_id = serializers.UUIDField()
    product_name = serializers.CharField()
    product_sku = serializers.CharField()
    # ⚠ `IntegerField` TRONQUAIT : la source est un `Sum('quantity')` à trois
    # décimales, et une vente de 0,5 kg de farine s'affichait donc « 0 » dans
    # le rapport, pendant que `packages_sold` et `loose_sold` juste en dessous
    # conservaient leurs décimales. Le total mentait, sa ventilation non.
    quantity_sold = serializers.DecimalField(max_digits=15, decimal_places=3)
    # Ce qui est SORTI du rayon, dans les termes de la vente : « 10 casiers +
    # 5 bouteilles ». La somme brute masquait la forme de vente, alors que
    # 10 casiers et 245 bouteilles ne se réapprovisionnent pas pareil.
    quantity_display = serializers.CharField(required=False, allow_blank=True)
    packages_sold = serializers.DecimalField(
        max_digits=15, decimal_places=3, required=False, allow_null=True
    )
    loose_sold = serializers.DecimalField(
        max_digits=15, decimal_places=3, required=False, allow_null=True
    )
    # `null` pour un produit vendu à la pièce : c'est ce qui dit à l'interface
    # s'il y a une ventilation gros/détail à montrer sous la quantité.
    packaging_factor = serializers.IntegerField(allow_null=True, required=False)
    total_revenue = serializers.DecimalField(max_digits=15, decimal_places=2)


class TopCustomerSerializer(serializers.Serializer):
    """Meilleurs clients"""
    customer_id = serializers.UUIDField()
    customer_name = serializers.CharField()
    total_purchases = serializers.DecimalField(max_digits=15, decimal_places=2)
    order_count = serializers.IntegerField()
    current_balance = serializers.DecimalField(max_digits=15, decimal_places=2)


class StockStatsSerializer(serializers.Serializer):
    """Statistiques du stock"""
    total_products = serializers.IntegerField()
    # Les deux valeurs du stock, au prix d'achat et au prix de vente : NULLES
    # pour qui ne porte pas `finances.view` (le propriétaire seul).
    total_stock_value = serializers.DecimalField(
        max_digits=15, decimal_places=2, allow_null=True,
    )
    total_stock_sale_value = serializers.DecimalField(
        max_digits=15, decimal_places=2, allow_null=True,
    )
    low_stock_count = serializers.IntegerField()
    out_of_stock_count = serializers.IntegerField()
    expiring_soon_count = serializers.IntegerField()
    expired_count = serializers.IntegerField()


class CurrencyBalanceSerializer(serializers.Serializer):
    """Solde d'UNE devise du tiroir (montant brut, non converti)."""
    currency = serializers.CharField()
    balance = serializers.DecimalField(max_digits=15, decimal_places=2)


class CashbookStatsSerializer(serializers.Serializer):
    """Statistiques de la caisse.

    Les montants scalaires sont exprimés en devise principale (`currency`) :
    chaque mouvement est converti via son `exchange_rate` avant agrégation.
    `balance_by_currency` donne le détail réel du tiroir, devise par devise.
    """
    currency = serializers.CharField(required=False)
    current_balance = serializers.DecimalField(max_digits=15, decimal_places=2)
    balance_by_currency = CurrencyBalanceSerializer(many=True, required=False)
    total_income = serializers.DecimalField(max_digits=15, decimal_places=2)
    total_expenses = serializers.DecimalField(max_digits=15, decimal_places=2)
    net_flow = serializers.DecimalField(max_digits=15, decimal_places=2)
    pending_expenses = serializers.IntegerField()


class CashFlowByPeriodSerializer(serializers.Serializer):
    """Flux de trésorerie par période"""
    period = serializers.CharField()
    income = serializers.DecimalField(max_digits=15, decimal_places=2)
    expenses = serializers.DecimalField(max_digits=15, decimal_places=2)
    net = serializers.DecimalField(max_digits=15, decimal_places=2)


class CustomerStatsSerializer(serializers.Serializer):
    """Statistiques des clients"""
    total_customers = serializers.IntegerField()
    active_customers = serializers.IntegerField()
    new_customers_period = serializers.IntegerField()
    total_receivables = serializers.DecimalField(max_digits=15, decimal_places=2)
    customers_with_debt = serializers.IntegerField()


class SalesByCategorySerializer(serializers.Serializer):
    """Ventes par catégorie"""
    category_id = serializers.UUIDField(allow_null=True)
    category_name = serializers.CharField()
    total_revenue = serializers.DecimalField(max_digits=15, decimal_places=2)
    # Trois décimales, comme la source : quantiser à deux perdait le gramme.
    quantity_sold = serializers.DecimalField(max_digits=15, decimal_places=3)
    percentage = serializers.DecimalField(max_digits=5, decimal_places=2)


class SalesByPaymentMethodSerializer(serializers.Serializer):
    """Ventes par méthode de paiement"""
    payment_method = serializers.CharField()
    payment_method_name = serializers.CharField()
    total = serializers.DecimalField(max_digits=15, decimal_places=2)
    count = serializers.IntegerField()
    percentage = serializers.DecimalField(max_digits=5, decimal_places=2)


class DashboardSummarySerializer(serializers.Serializer):
    """Résumé global du dashboard"""
    sales = SalesStatsSerializer()
    stock = StockStatsSerializer()
    cashbook = CashbookStatsSerializer()
    customers = CustomerStatsSerializer()


class DailyCashReportSerializer(serializers.Serializer):
    """Rapport journalier de caisse"""
    date = serializers.DateField()
    opening_balance = serializers.DecimalField(max_digits=15, decimal_places=2)
    closing_balance = serializers.DecimalField(max_digits=15, decimal_places=2)
    total_sales = serializers.DecimalField(max_digits=15, decimal_places=2)
    total_sales_count = serializers.IntegerField()
    cash_sales = serializers.DecimalField(max_digits=15, decimal_places=2)
    mobile_money_sales = serializers.DecimalField(max_digits=15, decimal_places=2)
    card_sales = serializers.DecimalField(max_digits=15, decimal_places=2)
    credit_sales = serializers.DecimalField(max_digits=15, decimal_places=2)
    debt_collections = serializers.DecimalField(max_digits=15, decimal_places=2)
    expenses = serializers.DecimalField(max_digits=15, decimal_places=2)
    expenses_count = serializers.IntegerField()
    net_cash_flow = serializers.DecimalField(max_digits=15, decimal_places=2)


class DailyCashMovementSerializer(serializers.Serializer):
    """Mouvement de caisse pour rapport journalier"""
    id = serializers.UUIDField()
    time = serializers.TimeField()
    type = serializers.CharField()
    type_display = serializers.CharField()
    description = serializers.CharField()
    reference = serializers.CharField(allow_null=True)
    amount = serializers.DecimalField(max_digits=15, decimal_places=2)
    direction = serializers.CharField()
    balance_after = serializers.DecimalField(max_digits=15, decimal_places=2)


class ChargeParCategorieSerializer(serializers.Serializer):
    category_id = serializers.CharField()
    name = serializers.CharField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2)
    count = serializers.IntegerField()


class HorsBeneficeSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2)
    count = serializers.IntegerField()


class ProfitMarginSerializer(serializers.Serializer):
    """
    Le bénéfice de la fenêtre, avec son détail. AUCUNE dépense ne le réduit.

    ⚠ UNE MARGE N'A PAS DE BORNE DE CHIFFRES (`max_digits=None`), ET ELLE EST
    NULLABLE. DRF quantise la SORTIE avec `context.prec = max_digits` et lève
    `InvalidOperation` au-delà : à cinq chiffres, une marge de ±1000 % (un CA
    de 10, un loyer de 5 000 sur la journée) rendait 500 ; à douze, un CA d'un
    franc et une charge d'un milliard aussi. `benefice.marge` quantise déjà au
    centième, et la précision par défaut du contexte (28) suffit. Sans CA, une marge n'existe pas : `null`, jamais 0, qui se lirait
    « vendu à prix coûtant ».

    `total_revenue` et `total_cost` sont nets des retours.

    ⚠ DÉPRÉCIÉS (2026-12-20) : `total_expenses`, `charges_*`, `hors_benefice`
    et `net_profit*` ne servent plus que les terminaux déjà en service. Le net
    vaut le bénéfice, les charges zéro, les listes sont vides. À retirer quand
    la version minimale du terminal est relevée.
    """
    currency = serializers.CharField()
    total_revenue = serializers.DecimalField(max_digits=18, decimal_places=2)
    total_cost = serializers.DecimalField(max_digits=18, decimal_places=2)
    gross_profit = serializers.DecimalField(max_digits=18, decimal_places=2)
    gross_margin_percentage = serializers.DecimalField(max_digits=None, decimal_places=2, allow_null=True)
    sales_revenue = serializers.DecimalField(max_digits=18, decimal_places=2)
    sales_cost = serializers.DecimalField(max_digits=18, decimal_places=2)
    sales_count = serializers.IntegerField()
    returns_revenue = serializers.DecimalField(max_digits=18, decimal_places=2)
    returns_cost_restocked = serializers.DecimalField(max_digits=18, decimal_places=2)
    returns_count = serializers.IntegerField()
    lines_without_cost = serializers.IntegerField()
    total_expenses = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    charges_count = serializers.IntegerField(allow_null=True)
    charges_by_category = ChargeParCategorieSerializer(many=True)
    hors_benefice = HorsBeneficeSerializer(many=True)
    charges_non_reparties = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    charges_etablissement_exclues = serializers.BooleanField()
    net_profit = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    net_margin_percentage = serializers.DecimalField(max_digits=None, decimal_places=2, allow_null=True)
    net_profit_unavailable_reason = serializers.CharField(allow_null=True)


class ProductProfitSerializer(serializers.Serializer):
    """Bénéfice par produit"""
    product_id = serializers.UUIDField()
    product_name = serializers.CharField()
    product_sku = serializers.CharField()
    quantity_sold = serializers.DecimalField(max_digits=15, decimal_places=3)
    quantity_display = serializers.CharField(required=False, allow_blank=True)
    # `null` pour un produit vendu à la pièce : c'est ce qui dit à l'interface
    # s'il y a une ventilation gros/détail à montrer sous la quantité.
    packaging_factor = serializers.IntegerField(allow_null=True, required=False)
    # Ce qui est revenu en retour : déjà retiré de la recette et du coût.
    quantity_returned = serializers.DecimalField(max_digits=15, decimal_places=3, required=False)
    total_revenue = serializers.DecimalField(max_digits=18, decimal_places=2)
    total_cost = serializers.DecimalField(max_digits=18, decimal_places=2)
    profit = serializers.DecimalField(max_digits=18, decimal_places=2)
    margin_percentage = serializers.DecimalField(max_digits=None, decimal_places=2, allow_null=True)


class StockDetailSerializer(serializers.Serializer):
    """Détail du stock par produit"""
    product_id = serializers.UUIDField()
    product_name = serializers.CharField()
    product_sku = serializers.CharField()
    category_name = serializers.CharField(allow_null=True)
    current_stock = serializers.DecimalField(max_digits=15, decimal_places=3)
    # Le même stock dans les mots du marchand : « 12 cartons + 3 bouteilles »
    stock_display = serializers.CharField()
    stock_packages = serializers.DecimalField(
        max_digits=15, decimal_places=3, allow_null=True, required=False
    )
    stock_loose = serializers.DecimalField(
        max_digits=15, decimal_places=3, allow_null=True, required=False
    )
    reserved_stock = serializers.DecimalField(max_digits=15, decimal_places=3)
    reserved_display = serializers.CharField(required=False, allow_blank=True)
    available_stock = serializers.DecimalField(max_digits=15, decimal_places=3)
    available_display = serializers.CharField()
    # Nombre d'unités de détail par contenant, ou null pour un produit vendu à
    # la pièce : c'est ce qui dit à l'interface s'il faut lire deux compteurs.
    packaging_factor = serializers.IntegerField(allow_null=True, required=False)
    min_stock_level = serializers.DecimalField(max_digits=15, decimal_places=3, allow_null=True)
    # Le coût et les deux valeurs : NULS hors propriétaire (`finances.view`).
    cost_price = serializers.DecimalField(max_digits=15, decimal_places=2, allow_null=True)
    stock_value = serializers.DecimalField(max_digits=15, decimal_places=2, allow_null=True)
    sale_value = serializers.DecimalField(max_digits=15, decimal_places=2, allow_null=True)
    status = serializers.CharField()


class StockMovementSummarySerializer(serializers.Serializer):
    """Résumé des mouvements de stock"""
    total_in = serializers.DecimalField(max_digits=15, decimal_places=3)
    total_out = serializers.DecimalField(max_digits=15, decimal_places=3)
    sales_out = serializers.DecimalField(max_digits=15, decimal_places=3)
    adjustments_in = serializers.DecimalField(max_digits=15, decimal_places=3)
    adjustments_out = serializers.DecimalField(max_digits=15, decimal_places=3)
    transfers_in = serializers.DecimalField(max_digits=15, decimal_places=3)
    transfers_out = serializers.DecimalField(max_digits=15, decimal_places=3)
    returns_in = serializers.DecimalField(max_digits=15, decimal_places=3)
