"""
Serializers pour le module Livre de Caisse.
"""
from rest_framework import serializers
from django.utils import timezone
from .models import (
    CashCount, CashCountCurrency, CashMovement, Expense, ExpenseCategory,
    IncomeCategory,
)


# =============================================================================
# INCOME CATEGORY SERIALIZERS
# =============================================================================

class IncomeCategoryListSerializer(serializers.ModelSerializer):
    movement_count = serializers.IntegerField(read_only=True, default=0)
    total_amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, read_only=True, default=0
    )

    class Meta:
        model = IncomeCategory
        fields = [
            'id', 'name', 'code', 'description', 'color', 'icon',
            'is_active', 'movement_count', 'total_amount',
        ]
        read_only_fields = ['id']


class IncomeCategoryCreateSerializer(serializers.ModelSerializer):
    """
    Création et modification d'une catégorie de recette.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ `id` EST EXPOSÉ, ET C'EST UNE RÉPARATION.                               │
    │                                                                          │
    │ DRF répond à un POST avec le serializer d'ÉCRITURE. Sans `id`, la        │
    │ réponse ne portait aucun identifiant : la création en ligne d'un type    │
    │ d'entrée au back-office (`cashbook/page.tsx`) lisait `result.data.id`,   │
    │ recevait `undefined`, et ne resélectionnait donc RIEN. Comme             │
    │ `handleCreate` ne valide que le montant et la description, l'entrée      │
    │ partait sans `income_category`, sous un libellé pourtant étoilé.         │
    │                                                                          │
    │ `UUIDModel.id` est `editable=False` : DRF le rend en lecture seule, il   │
    │ n'ouvre aucune écriture.                                                 │
    └──────────────────────────────────────────────────────────────────────────┘
    """

    class Meta:
        model = IncomeCategory
        fields = [
            'id', 'name', 'code', 'description', 'color', 'icon', 'is_active',
        ]
        read_only_fields = ['id']

    def validate(self, data):
        """
        Un nom déjà pris rend 400, jamais 500.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ DRF SAUTE LA CONTRAINTE D'UNICITÉ QUAND UN DE SES CHAMPS MANQUE.    │
        │                                                                      │
        │ `UniqueConstraint(organization, name)` existe en base, mais          │
        │ `organization` est injectée par `TenantViewSetMixin.perform_create`  │
        │ et n'est pas un champ du serializer. `get_unique_together_validators`│
        │ écarte alors la contrainte en silence, et un doublon lève un         │
        │ `IntegrityError` NON RATTRAPÉ : HTTP 500 au back-office, et sur le   │
        │ journal un verdict `rejected` dont le détail est le texte brut de    │
        │ PostgreSQL. Deux fins indignes d'un écran.                            │
        │                                                                      │
        │ ⚠ La contrainte RESTE : ce contrôle ferme la course commune, pas la  │
        │ concurrence. Un `IntegrityError` résiduel continue de rendre          │
        │ `rejected`, ce qui est la bonne fin pour deux terminaux qui créent   │
        │ le même nom à la même seconde.                                        │
        └──────────────────────────────────────────────────────────────────────┘

        `__iexact`, comme les catégories de PRODUITS, et comme le terminal qui
        oppose déjà `toLowerCase` avant l'envoi. C'est volontairement plus
        strict que la contrainte, sensible à la casse : trois surfaces disent
        alors la même chose.
        """
        # L'en-tête de tenant, comme `products/serializers.py` : c'est le seul
        # porteur commun aux deux chemins, la vue comme le journal (qui
        # construit le serializer avec `context={'request': ctx.request}`).
        request = self.context.get('request')
        organisation_id = (
            request.headers.get('X-Organization-ID') if request is not None else None
        ) or getattr(getattr(self.instance, 'organization', None), 'id', None)
        nom = data.get('name', getattr(self.instance, 'name', None))
        if nom and organisation_id:
            doublons = IncomeCategory.objects.filter(
                organization_id=organisation_id, name__iexact=nom,
            )
            if self.instance is not None:
                doublons = doublons.exclude(pk=self.instance.pk)
            if doublons.exists():
                raise serializers.ValidationError({
                    'name': "Il existe déjà une catégorie avec ce même nom."
                })
        return data

class IncomeCategoryDetailSerializer(serializers.ModelSerializer):
    movement_count = serializers.SerializerMethodField()

    class Meta:
        model = IncomeCategory
        fields = [
            'id', 'name', 'code', 'description', 'color', 'icon',
            'is_active', 'movement_count',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_movement_count(self, obj):
        return obj.cash_movements.filter(
            is_cancelled=False,
            direction='in'
        ).count()


# =============================================================================
# EXPENSE CATEGORY SERIALIZERS
# =============================================================================

class ExpenseCategoryListSerializer(serializers.ModelSerializer):
    expense_count = serializers.IntegerField(read_only=True, default=0)
    total_spent = serializers.DecimalField(
        max_digits=15, decimal_places=2, read_only=True, default=0
    )
    nature_display = serializers.CharField(source='get_nature_display', read_only=True)

    class Meta:
        model = ExpenseCategory
        fields = [
            'id', 'name', 'code', 'description', 'color', 'icon',
            'is_active', 'nature', 'nature_display', 'nature_proposee',
            'budget_monthly', 'expense_count', 'total_spent',
        ]
        read_only_fields = ['id', 'nature_proposee']


class ExpenseCategoryCreateSerializer(serializers.ModelSerializer):
    """
    Création et modification d'une catégorie de dépense.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ `id` EST EXPOSÉ, ET C'EST UNE RÉPARATION.                               │
    │                                                                          │
    │ DRF répond à un POST avec le serializer d'ÉCRITURE. Sans `id`, la        │
    │ réponse ne portait aucun identifiant : la création en ligne d'un type    │
    │ d'entrée au back-office (`cashbook/page.tsx`) lisait `result.data.id`,   │
    │ recevait `undefined`, et ne resélectionnait donc RIEN. Comme             │
    │ `handleCreate` ne valide que le montant et la description, l'entrée      │
    │ partait sans `income_category`, sous un libellé pourtant étoilé.         │
    │                                                                          │
    │ `UUIDModel.id` est `editable=False` : DRF le rend en lecture seule, il   │
    │ n'ouvre aucune écriture.                                                 │
    └──────────────────────────────────────────────────────────────────────────┘
    """

    class Meta:
        model = ExpenseCategory
        fields = [
            'id', 'name', 'code', 'description', 'color', 'icon',
            'is_active', 'nature', 'nature_proposee', 'budget_monthly',
        ]
        read_only_fields = ['id', 'nature_proposee']

    def save(self, **kwargs):
        """
        Une écriture EXPLICITE de la nature tranche la proposition.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ `'nature' in initial_data`, JAMAIS « la nature a changé ».          │
        │                                                                      │
        │ Confirmer « Charge » sur une catégorie déjà en charge ne change      │
        │ rien à la valeur, et c'est pourtant une réponse : la question ne     │
        │ doit plus être posée. À l'inverse, un simple renommage n'envoie pas  │
        │ la nature (les deux clients ne la mettent dans le corps que si on y  │
        │ a touché) : la proposition survit, puisque personne n'a répondu.     │
        └──────────────────────────────────────────────────────────────────────┘
        """
        if 'nature' in getattr(self, 'initial_data', {}):
            kwargs['nature_proposee'] = None
        return super().save(**kwargs)

    def validate(self, data):
        """
        Un nom déjà pris rend 400, jamais 500.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ DRF SAUTE LA CONTRAINTE D'UNICITÉ QUAND UN DE SES CHAMPS MANQUE.    │
        │                                                                      │
        │ `UniqueConstraint(organization, name)` existe en base, mais          │
        │ `organization` est injectée par `TenantViewSetMixin.perform_create`  │
        │ et n'est pas un champ du serializer. `get_unique_together_validators`│
        │ écarte alors la contrainte en silence, et un doublon lève un         │
        │ `IntegrityError` NON RATTRAPÉ : HTTP 500 au back-office, et sur le   │
        │ journal un verdict `rejected` dont le détail est le texte brut de    │
        │ PostgreSQL. Deux fins indignes d'un écran.                            │
        │                                                                      │
        │ ⚠ La contrainte RESTE : ce contrôle ferme la course commune, pas la  │
        │ concurrence. Un `IntegrityError` résiduel continue de rendre          │
        │ `rejected`, ce qui est la bonne fin pour deux terminaux qui créent   │
        │ le même nom à la même seconde.                                        │
        └──────────────────────────────────────────────────────────────────────┘

        `__iexact`, comme les catégories de PRODUITS, et comme le terminal qui
        oppose déjà `toLowerCase` avant l'envoi. C'est volontairement plus
        strict que la contrainte, sensible à la casse : trois surfaces disent
        alors la même chose.
        """
        # L'en-tête de tenant, comme `products/serializers.py` : c'est le seul
        # porteur commun aux deux chemins, la vue comme le journal (qui
        # construit le serializer avec `context={'request': ctx.request}`).
        request = self.context.get('request')
        organisation_id = (
            request.headers.get('X-Organization-ID') if request is not None else None
        ) or getattr(getattr(self.instance, 'organization', None), 'id', None)
        nom = data.get('name', getattr(self.instance, 'name', None))
        if nom and organisation_id:
            doublons = ExpenseCategory.objects.filter(
                organization_id=organisation_id, name__iexact=nom,
            )
            if self.instance is not None:
                doublons = doublons.exclude(pk=self.instance.pk)
            if doublons.exists():
                raise serializers.ValidationError({
                    'name': "Il existe déjà une catégorie avec ce même nom."
                })
        return data

class ExpenseCategoryDetailSerializer(serializers.ModelSerializer):
    expense_count = serializers.SerializerMethodField()
    nature_display = serializers.CharField(source='get_nature_display', read_only=True)

    class Meta:
        model = ExpenseCategory
        fields = [
            'id', 'name', 'code', 'description', 'color', 'icon',
            'is_active', 'nature', 'nature_display', 'nature_proposee',
            'budget_monthly', 'expense_count',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_expense_count(self, obj):
        return obj.expenses.filter(
            status__in=['approved', 'paid']
        ).count()


# =============================================================================
# EXPENSE SERIALIZERS
# =============================================================================

class ExpenseListSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    category_color = serializers.CharField(source='category.color', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()
    payment_method_name = serializers.CharField(
        source='payment_method.name', read_only=True, default=None
    )
    warehouse_name = serializers.CharField(
        source='warehouse.name', read_only=True, default=None
    )

    class Meta:
        model = Expense
        fields = [
            'id', 'reference', 'category', 'category_name', 'category_color',
            'warehouse', 'warehouse_name',
            'description', 'amount', 'currency', 'exchange_rate', 'status', 'beneficiary',
            'payment_method', 'payment_method_name', 'payment_reference',
            'expense_date', 'due_date', 'paid_date',
            'is_recurring', 'recurrence_period',
            'created_by', 'created_by_name',
            'approved_by', 'approved_by_name',
            'created_at',
        ]
        read_only_fields = ['id', 'reference', 'created_by', 'approved_by', 'created_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f"{obj.created_by.first_name} {obj.created_by.last_name}".strip() or obj.created_by.email
        return None

    def get_approved_by_name(self, obj):
        if obj.approved_by:
            return f"{obj.approved_by.first_name} {obj.approved_by.last_name}".strip() or obj.approved_by.email
        return None


class ExpenseCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Expense
        fields = [
            'category', 'warehouse', 'description', 'amount', 'currency', 'exchange_rate',
            'beneficiary',
            'payment_method', 'payment_reference',
            'expense_date', 'due_date',
            'is_recurring', 'recurrence_period',
            'notes',
        ]

    def validate_exchange_rate(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Le taux de change doit être supérieur à 0.")
        return value

    def validate(self, data):
        if data.get('is_recurring') and not data.get('recurrence_period'):
            raise serializers.ValidationError({
                'recurrence_period': "La période de récurrence est requise pour une dépense récurrente."
            })
        return data


class ExpenseDetailSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    category_color = serializers.CharField(source='category.color', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()
    payment_method_name = serializers.CharField(
        source='payment_method.name', read_only=True, default=None
    )
    warehouse_name = serializers.CharField(
        source='warehouse.name', read_only=True, default=None
    )
    cash_movements = serializers.SerializerMethodField()

    class Meta:
        model = Expense
        fields = [
            'id', 'reference', 'category', 'category_name', 'category_color',
            'warehouse', 'warehouse_name',
            'description', 'amount', 'currency', 'exchange_rate', 'status', 'beneficiary',
            'payment_method', 'payment_method_name', 'payment_reference',
            'expense_date', 'due_date', 'paid_date',
            'is_recurring', 'recurrence_period',
            'notes', 'attachment',
            'created_by', 'created_by_name',
            'approved_by', 'approved_by_name',
            'cash_movements',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'reference', 'created_by', 'approved_by', 'created_at', 'updated_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f"{obj.created_by.first_name} {obj.created_by.last_name}".strip() or obj.created_by.email
        return None

    def get_approved_by_name(self, obj):
        if obj.approved_by:
            return f"{obj.approved_by.first_name} {obj.approved_by.last_name}".strip() or obj.approved_by.email
        return None

    def get_cash_movements(self, obj):
        movements = obj.cash_movements.filter(is_cancelled=False).select_related(
            'created_by', 'payment_method', 'session__register',
        )
        return ExpenseCashMovementSerializer(movements, many=True).data


class ExpenseUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Expense
        fields = [
            'category', 'warehouse', 'description', 'amount', 'currency', 'exchange_rate',
            'beneficiary',
            'payment_method', 'payment_reference',
            'expense_date', 'due_date',
            'is_recurring', 'recurrence_period',
            'notes',
        ]

    def validate_exchange_rate(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Le taux de change doit être supérieur à 0.")
        return value


# =============================================================================
# CASH MOVEMENT SERIALIZERS
# =============================================================================

class CashMovementListSerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()
    payment_method_name = serializers.CharField(
        source='payment_method.name', read_only=True, default=None
    )
    income_category_name = serializers.CharField(
        source='income_category.name', read_only=True, default=None
    )
    income_category_color = serializers.CharField(
        source='income_category.color', read_only=True, default=None
    )
    expense_category_name = serializers.CharField(
        source='expense_category.name', read_only=True, default=None
    )
    expense_category_color = serializers.CharField(
        source='expense_category.color', read_only=True, default=None
    )
    sale_reference = serializers.CharField(
        source='sale.reference', read_only=True, default=None
    )
    expense_reference = serializers.CharField(
        source='expense.reference', read_only=True, default=None
    )
    customer_name = serializers.CharField(
        source='customer.name', read_only=True, default=None
    )
    supplier_name = serializers.CharField(
        source='supplier.name', read_only=True, default=None
    )
    signed_amount = serializers.DecimalField(
        max_digits=15, decimal_places=2, read_only=True
    )
    direction_display = serializers.CharField(
        source='get_direction_display', read_only=True
    )
    movement_type_display = serializers.CharField(
        source='get_movement_type_display', read_only=True
    )

    class Meta:
        model = CashMovement
        fields = [
            'id', 'reference', 'direction', 'direction_display',
            'movement_type', 'movement_type_display',
            'amount', 'currency', 'exchange_rate', 'signed_amount', 'description',
            'payment_method', 'payment_method_name',
            'income_category', 'income_category_name', 'income_category_color',
            'expense_category', 'expense_category_name', 'expense_category_color',
            'sale', 'sale_reference',
            'expense', 'expense_reference',
            'customer', 'customer_name',
            'supplier', 'supplier_name',
            'balance_after', 'movement_date',
            'is_cancelled',
            'created_by', 'created_by_name',
            'created_at',
        ]
        read_only_fields = ['id', 'reference', 'created_by', 'created_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f"{obj.created_by.first_name} {obj.created_by.last_name}".strip() or obj.created_by.email
        return None


class CashMovementReportSerializer(CashMovementListSerializer):
    """
    Un mouvement dans un rapport : avec le solde de SA devise après lui.

    `running_balance` est calculé par le rapport (`soldes.soldes_courants`),
    depuis l'ouverture de la fenêtre. Il remplace `balance_after` dans les
    rapports, que l'on garde pour les terminaux en service : celui-ci est
    écrit à la création et ment après une vente faite hors ligne, après une
    annulation, et pour un rôle borné.
    """

    running_balance = serializers.SerializerMethodField()

    class Meta(CashMovementListSerializer.Meta):
        fields = CashMovementListSerializer.Meta.fields + ['running_balance']

    def get_running_balance(self, obj):
        from .soldes import en_chaine

        valeur = getattr(obj, 'running_balance', None)
        return None if valeur is None else en_chaine(valeur)

class ExpenseCashMovementSerializer(CashMovementListSerializer):
    """
    La sortie d'argent d'une dépense, vue depuis sa fiche.

    Elle porte de quoi réimprimer le reçu de dépense : `created_by_name` est le
    PAYEUR, `movement_date` l'instant du paiement, et `register_name` la caisse
    dont les billets sont sortis (vide pour un mobile money ou un virement, qui
    ne touchent à aucun tiroir). Le champ n'est pas sur la liste des
    mouvements : il y coûterait une jointure par ligne pour un usage qu'elle
    n'a pas.
    """

    register_name = serializers.CharField(
        source='session.register.name', read_only=True, default=None
    )

    class Meta(CashMovementListSerializer.Meta):
        fields = CashMovementListSerializer.Meta.fields + ['register_name']


class CashMovementCreateSerializer(serializers.ModelSerializer):
    """
    Serializer pour créer un mouvement de caisse manuel.
    Les mouvements liés aux ventes/dépenses sont créés automatiquement.
    """

    class Meta:
        model = CashMovement
        fields = [
            'direction', 'movement_type', 'amount', 'currency', 'exchange_rate',
            'description',
            'payment_method', 'income_category', 'expense_category',
            'customer', 'supplier',
            'movement_date', 'notes',
        ]

    def validate_exchange_rate(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Le taux de change doit être supérieur à 0.")
        return value

    def validate(self, data):
        direction = data.get('direction')
        movement_type = data.get('movement_type')

        # Valider la cohérence direction / type
        in_types = ['sale', 'supplier_refund', 'debt_collection', 'fund_in', 'other_in']
        out_types = ['sale_return', 'expense', 'purchase', 'fund_out', 'other_out', 'change']

        if direction == 'in' and movement_type not in in_types + ['adjustment']:
            raise serializers.ValidationError({
                'movement_type': f"Le type '{movement_type}' n'est pas valide pour une entrée."
            })
        if direction == 'out' and movement_type not in out_types + ['adjustment']:
            raise serializers.ValidationError({
                'movement_type': f"Le type '{movement_type}' n'est pas valide pour une sortie."
            })

        return data


class CashMovementDetailSerializer(CashMovementListSerializer):
    cancelled_by_name = serializers.SerializerMethodField()

    class Meta(CashMovementListSerializer.Meta):
        fields = CashMovementListSerializer.Meta.fields + [
            'notes', 'purchase_order',
            'cancelled_at', 'cancelled_by', 'cancelled_by_name', 'cancel_reason',
            'updated_at',
        ]

    def get_cancelled_by_name(self, obj):
        if obj.cancelled_by:
            return f"{obj.cancelled_by.first_name} {obj.cancelled_by.last_name}".strip() or obj.cancelled_by.email
        return None


# =============================================================================
# COMPTAGE DE CAISSE
# =============================================================================

class CashCountCurrencySerializer(serializers.ModelSerializer):
    """Une devise d'un comptage : attendu, compté, écart."""

    class Meta:
        model = CashCountCurrency
        fields = ['currency', 'expected', 'counted', 'difference']
        read_only_fields = fields


class CashCountSerializer(serializers.ModelSerializer):
    """
    Un comptage, tel qu'on le relit.

    ⚠ `warehouse_names` est NOMMÉ, pas déduit : le ticket et l'écran doivent
      dire sur quels dépôts le comptage portait, et un identifiant ne le dit à
      personne. Une liste vide veut dire « hors dépôt », jamais « tous ».
    """

    counted_by_name = serializers.SerializerMethodField()
    warehouse_names = serializers.SerializerMethodField()
    currencies = CashCountCurrencySerializer(many=True, read_only=True)

    class Meta:
        model = CashCount
        fields = [
            'id', 'reference', 'counted_at', 'counted_by', 'counted_by_name',
            'warehouses', 'warehouse_names', 'notes', 'adjusted', 'currencies',
        ]
        read_only_fields = fields

    def get_counted_by_name(self, obj):
        if not obj.counted_by:
            return None
        complet = f"{obj.counted_by.first_name} {obj.counted_by.last_name}".strip()
        return complet or obj.counted_by.email

    def get_warehouse_names(self, obj):
        return [w.name for w in obj.warehouses.all()]


class CashCountCreateSerializer(serializers.Serializer):
    """
    Ce qu'un écran envoie pour enregistrer un comptage.

    ⚠ CE N'EST PAS UN `ModelSerializer`, et il n'écrit rien lui-même : le
      corps vit dans `comptage.enregistrer_comptage`, que la vue ET l'acte du
      journal appellent. La parité des deux surfaces est structurelle, pas
      surveillée.

    ⚠ `warehouses` ABSENT N'EST PAS `[]`. Absent, la vue résout le périmètre du
      compteur (tous ses dépôts) ; `[]` dit « hors dépôt », ce qu'un membre
      sans affectation compte. Les confondre ferait compter l'argent de toute
      la boutique à qui n'en sert aucune part.
    """

    warehouses = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=True
    )
    #: ``{devise: montant}``. Une devise absente n'est PAS comptée : elle n'est
    #: pas comptée à zéro, et le document écrit « non compté ».
    counts = serializers.DictField(
        child=serializers.DecimalField(max_digits=15, decimal_places=2),
        allow_empty=False,
    )
    notes = serializers.CharField(required=False, allow_blank=True, default='')


class InscrireEcartSerializer(serializers.Serializer):
    """Le motif de l'inscription : il entre en caisse et ne se devine pas."""

    reason = serializers.CharField(min_length=5, trim_whitespace=True)
