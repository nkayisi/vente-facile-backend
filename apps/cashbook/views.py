"""
ViewSets pour le module Livre de Caisse.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from django.db.models import Sum, Count, Q, F, DecimalField
from django.db.models.functions import Coalesce, TruncDate, TruncMonth
from django.utils import timezone
from rest_framework import viewsets, filters, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend

from apps.core.api_mixins import (
    TenantViewSetMixin,
    AuditMixin,
    ExportableListMixin,
    ExportResponseMixin,
    WarehouseAssertCreateMixin,
    WarehouseScopedQuerysetMixin,
)
from apps.core.report_params import (
    format_day,
    month_label,
    parse_day,
    parse_entier,
    parse_month,
    parse_year,
)
from rest_framework.exceptions import ValidationError as DRFValidationError
from apps.core.warehouse_scope import (
    filter_cash_movement_queryset,
    get_membership_for_request,
    nature_de_la_requete,
)
from apps.core.api_permissions import IsTenantMember, HasPermission

from .filters import CashMovementFilter, ExpenseFilter
from .comptage_documents import (
    BASENAME_FICHE,
    BASENAME_JOURNAL,
    build_cash_count_journal,
    build_cash_count_sheet,
)
from .models import (
    CashCount, CashMovement, Expense, ExpenseCategory, IncomeCategory,
)
from .serializers import (
    IncomeCategoryListSerializer, IncomeCategoryCreateSerializer,
    IncomeCategoryDetailSerializer,
    ExpenseCategoryListSerializer, ExpenseCategoryCreateSerializer,
    ExpenseCategoryDetailSerializer,
    ExpenseListSerializer, ExpenseCreateSerializer,
    ExpenseDetailSerializer, ExpenseUpdateSerializer,
    CashMovementListSerializer, CashMovementCreateSerializer,
    CashMovementDetailSerializer, CashMovementReportSerializer,
    CashCountSerializer, CashCountCreateSerializer, InscrireEcartSerializer,
)
from .soldes import (
    dans_les_jours,
    devises_du_rapport,
    ordre_des_devises,
    periodes,
    rapport_par_devise,
    soldes,
    soldes_avant,
    soldes_courants,
    taux_du_jour,
    totaux_par_devise,
)

def _bornes_de_la_requete(params):
    """
    `?date_from=` et `?date_to=` d'une liste de mouvements, en journées du
    marchand et INCLUSES (voir `soldes.dans_les_jours`).

    Une date illisible rend 400 en nommant son champ : passée telle quelle au
    filtre `__date`, elle faisait lever Django, donc un 500.
    """
    date_from = params.get('date_from')
    date_to = params.get('date_to')
    return dans_les_jours(
        parse_day(date_from, champ='date_from') if date_from else None,
        parse_day(date_to, champ='date_to') if date_to else None,
    )


# =============================================================================
# INCOME CATEGORY VIEWSET
# =============================================================================

class IncomeCategoryViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    CRUD pour les catégories d'entrées de caisse.
    """

    queryset = IncomeCategory.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['is_active']
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'created_at']
    ordering = ['name']

    action_permissions = {
        'list': 'cashbook.view',
        'retrieve': 'cashbook.view',
        'create': 'cashbook.manage_categories',
        'update': 'cashbook.manage_categories',
        'partial_update': 'cashbook.manage_categories',
        'destroy': 'cashbook.manage_categories',
    }

    def get_serializer_class(self):
        if self.action == 'list':
            return IncomeCategoryListSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return IncomeCategoryCreateSerializer
        return IncomeCategoryDetailSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        # Annoter avec le nombre de mouvements et le total des entrées.
        # `total_amount` est CONVERTI en devise principale (montant × taux) :
        # une catégorie peut agréger des entrées de devises différentes, qu'on
        # ne peut pas additionner brutes. Le détail par devise est disponible
        # dans les rapports de caisse (`summary`, `daily-report`…).
        in_filter = Q(cash_movements__is_cancelled=False, cash_movements__direction='in')
        queryset = queryset.annotate(
            movement_count=Count('cash_movements', filter=in_filter),
            total_amount=Coalesce(
                Sum(
                    F('cash_movements__amount') * F('cash_movements__exchange_rate'),
                    filter=in_filter,
                    output_field=DecimalField(max_digits=24, decimal_places=6),
                ),
                Decimal('0'),
                output_field=DecimalField(max_digits=24, decimal_places=6),
            ),
        )
        return queryset


# =============================================================================
# EXPENSE CATEGORY VIEWSET
# =============================================================================

class ExpenseCategoryViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    CRUD pour les catégories de dépenses.
    """

    queryset = ExpenseCategory.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['is_active']
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'created_at']
    ordering = ['name']

    action_permissions = {
        'list': 'cashbook.view',
        'retrieve': 'cashbook.view',
        'create': 'cashbook.manage_categories',
        'update': 'cashbook.manage_categories',
        'partial_update': 'cashbook.manage_categories',
        'destroy': 'cashbook.manage_categories',
    }

    def get_serializer_class(self):
        if self.action == 'list':
            return ExpenseCategoryListSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return ExpenseCategoryCreateSerializer
        return ExpenseCategoryDetailSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        # `?a_confirmer=1` : les catégories dont la nature attend la réponse du
        # propriétaire (le bandeau des deux surfaces les compte).
        if self.request.query_params.get('a_confirmer') in ('1', 'true'):
            queryset = queryset.filter(nature_proposee__isnull=False)
        # Annoter avec le nombre de dépenses et le total dépensé.
        # `total_spent` est CONVERTI en devise principale (montant × taux) pour
        # rester comparable à `budget_monthly`, qui est exprimé en principale.
        paid_filter = Q(expenses__status__in=['approved', 'paid'])
        queryset = queryset.annotate(
            expense_count=Count('expenses', filter=paid_filter),
            total_spent=Coalesce(
                Sum(
                    F('expenses__amount') * F('expenses__exchange_rate'),
                    filter=paid_filter,
                    output_field=DecimalField(max_digits=24, decimal_places=6),
                ),
                Decimal('0'),
                output_field=DecimalField(max_digits=24, decimal_places=6),
            ),
        )
        return queryset

    def perform_destroy(self, instance):
        """
        On ne supprime pas une catégorie qui porte des sorties de caisse.

        `CashMovement.expense_category` est en `SET_NULL` : supprimer la
        catégorie viderait la rubrique de chaque sortie manuelle qui la porte,
        et ces sorties quitteraient le bénéfice net (une sortie sans catégorie
        n'est pas une charge) sans que personne ne le décide. Les dépenses, elles,
        sont déjà protégées par `PROTECT`, que le gestionnaire d'exceptions rend
        en 409.
        """
        if instance.direct_cash_movements.exists():
            raise DRFValidationError({
                'detail': (
                    "Cette catégorie porte des sorties de caisse : désactivez-la "
                    "plutôt, l'historique la garde."
                ),
                'code': 'categorie_employee',
            })
        super().perform_destroy(instance)


# =============================================================================
# EXPENSE VIEWSET
# =============================================================================

class ExpenseViewSet(
    WarehouseAssertCreateMixin,
    WarehouseScopedQuerysetMixin,
    TenantViewSetMixin,
    AuditMixin,
    viewsets.ModelViewSet,
):
    """
    CRUD pour les dépenses + actions d'approbation et de paiement.
    
    Workflow :
    1. Créer une dépense (draft)
    2. Soumettre pour approbation (pending)
    3. Approuver (approved) : propriétaire ou gérant, jamais sur la sienne
    4. Payer (paid) : l'auteur, le gérant ou le propriétaire. C'est ICI que
       l'argent sort, du tiroir de celui qui paie s'il paie en espèces.

    Ou directement : payer une dépense en brouillon ou en attente, ce qui vaut
    une approbation (réservé à qui peut approuver).
    """

    queryset = Expense.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = ExpenseFilter
    search_fields = ['reference', 'description', 'beneficiary', 'notes']
    ordering_fields = ['expense_date', 'amount', 'created_at']
    ordering = ['-expense_date']

    select_related_fields = ['category', 'warehouse', 'payment_method', 'created_by', 'approved_by']

    # ┌──────────────────────────────────────────────────────────────────────┐
    # │ LA VISIBILITÉ PASSE PAR LE MIXIN, COMME PARTOUT AILLEURS.            │
    # │                                                                      │
    # │ Cette vue appelait `restrict_visibility_for_request`, qui bornait le │
    # │ caissier par son RÔLE et oubliait le périmètre d'ACTION : un membre  │
    # │ qui consulte tous les entrepôts aurait pu approuver la dépense d'un  │
    # │ dépôt qui ne lui est pas affecté. Le mixin lit en LECTURE, agit en   │
    # │ ACTION, et borne l'auteur par `sales.view_all`.                      │
    # │                                                                      │
    # │ ⚠ STRICTE sur l'entrepôt : une dépense d'établissement (loyer,       │
    # │ salaires) reste au propriétaire et à la case « consulter tous ». Un  │
    # │ membre borné par auteur voit toutefois les SIENNES sans entrepôt.    │
    # └──────────────────────────────────────────────────────────────────────┘
    warehouse_scope_field = 'warehouse_id'
    warehouse_scope_include_null = False
    author_scope_field = 'created_by'

    warehouse_write_required = False
    warehouse_write_allow_none = True

    action_permissions = {
        'list': 'cashbook.view',
        'retrieve': 'cashbook.view',
        'create': 'cashbook.create_expense',
        'update': 'cashbook.create_expense',
        'partial_update': 'cashbook.create_expense',
        'destroy': 'cashbook.delete_expense',
        'submit': 'cashbook.create_expense',
        'approve': 'cashbook.approve_expense',
        'reject': 'cashbook.approve_expense',
        # Le caissier paie SA dépense approuvée ; payer celle d'un autre, ou
        # payer sans approbation, demande en plus le droit d'approuver, que
        # le service vérifie (`DroitsDepense`).
        'pay': 'cashbook.pay_expense',
        'cancel': 'cashbook.approve_expense',
        'stats': 'cashbook.view',
    }

    def get_serializer_class(self):
        if self.action == 'list':
            return ExpenseListSerializer
        elif self.action == 'create':
            return ExpenseCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return ExpenseUpdateSerializer
        return ExpenseDetailSerializer

    def get_queryset(self):
        queryset = super().get_queryset()

        # Filtres de date
        date_from = self.request.query_params.get('date_from')
        date_to = self.request.query_params.get('date_to')
        if date_from:
            queryset = queryset.filter(expense_date__gte=date_from)
        if date_to:
            queryset = queryset.filter(expense_date__lte=date_to)

        return queryset

    def create(self, request, *args, **kwargs):
        """
        Créer une dépense et rendre le DÉTAIL complet (avec `id` et `reference`).

        ┌──────────────────────────────────────────────────────────────────────┐
        │ SANS CET OVERRIDE, LE REÇU DE DÉPENSE SORTAIT SANS NUMÉRO.          │
        │                                                                      │
        │ DRF répond à un POST avec le serializer d'ÉCRITURE, et               │
        │ `ExpenseCreateSerializer` ne déclare ni `id`, ni `reference`, ni     │
        │ `category_name`, ni `payment_method_name`. Or le back-office bâtit   │
        │ son ticket thermique avec ces quatre-là : les quatre valaient        │
        │ `undefined`, le papier sortait sans numéro ni catégorie, et le       │
        │ fichier s'appelait `depense-undefined.pdf`. `createExpense` annonce  │
        │ pourtant `Promise<ApiResponse<Expense>>` - axios rend `any`, et      │
        │ TypeScript n'avait rien à dire.                                       │
        │                                                                      │
        │ Le chemin du JOURNAL rendait déjà `ExpenseDetailSerializer` : les    │
        │ deux surfaces reçoivent désormais le même corps, ce qui est la       │
        │ définition même de la parité de §5.5.                                 │
        └──────────────────────────────────────────────────────────────────────┘

        Calqué sur `SaleViewSet.create`.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        expense = self.perform_create(serializer)
        expense.refresh_from_db()
        return Response(
            ExpenseDetailSerializer(expense).data, status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer):
        """
        Le corps vit dans `services.create_expense`, que le journal appelle aussi.

        Il REND l'instance : `create()` en a besoin pour répondre par la fiche
        détaillée, et le contrat de DRF ne l'interdit pas.
        """
        from .services import create_expense

        return create_expense(
            serializer,
            organization=self.get_organization(),
            user=self.request.user,
            request=self.request,
        )

    def perform_update(self, serializer):
        expense = self.get_object()
        if expense.status not in ['draft', 'pending']:
            from rest_framework.exceptions import ValidationError
            raise ValidationError("Seules les dépenses en brouillon ou en attente peuvent être modifiées.")
        if 'warehouse' in serializer.validated_data:
            self._assert_warehouse_on_save(serializer)
        # Une modification de devise doit re-résoudre le taux : on repart de la
        # devise du payload si fournie, sinon de celle déjà enregistrée.
        organization = self.get_organization()
        if 'currency' not in serializer.validated_data:
            serializer.validated_data['currency'] = expense.currency
        from .services import resolve_currency_rate, _taux_du_client

        currency, exchange_rate = resolve_currency_rate(
            organization,
            serializer.validated_data.get('currency'),
            _taux_du_client(serializer),
        )
        serializer.save(currency=currency, exchange_rate=exchange_rate)

    # ┌──────────────────────────────────────────────────────────────────────┐
    # │ LES CINQ TRANSITIONS VIVENT DANS `cashbook.services`.               │
    # │                                                                      │
    # │ Elles étaient écrites ici, donc hors d'atteinte du journal : un      │
    # │ terminal ne pouvait ni approuver ni payer une dépense, et les y      │
    # │ rejouer aurait demandé de les réécrire. Le CONTRAT DE RÉPONSE ne     │
    # │ bouge pas - `{'detail': ...}` en 400, la fiche détaillée en 200 - le │
    # │ back-office y branchant déjà ses messages. `code` s'y ajoute : c'est │
    # │ sur lui qu'un écran dit quoi faire (« ouvrez votre caisse »).        │
    # └──────────────────────────────────────────────────────────────────────┘

    def _transition(self, fonction, *args, **kwargs):
        from .services import TransitionRefusee
        expense = self.get_object()
        try:
            fonction(expense, *args, **kwargs)
        except TransitionRefusee as exc:
            return Response(
                {'detail': str(exc), 'code': exc.code},
                status=status.HTTP_400_BAD_REQUEST,
            )
        expense.refresh_from_db()
        return Response(ExpenseDetailSerializer(expense).data)

    def _droits(self):
        """Les droits de celui qui agit, calculés comme le journal les calcule."""
        from .services import droits_depense
        return droits_depense(get_membership_for_request(self.request))

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        """Soumettre une dépense pour approbation."""
        from .services import submit_expense
        return self._transition(submit_expense, request.user)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approuver une dépense. L'argent ne sort qu'au paiement."""
        from .services import approve_expense
        return self._transition(approve_expense, request.user, droits=self._droits())

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Rejeter une dépense."""
        from .services import reject_expense
        return self._transition(
            reject_expense, request.data.get('reason', ''), request.user,
            droits=self._droits(),
        )

    @action(detail=True, methods=['post'])
    def pay(self, request, pk=None):
        """
        Payer une dépense : l'argent sort ici, du tiroir de celui qui paie.
        En brouillon ou en attente, payer vaut une approbation.
        """
        from .services import pay_expense
        return self._transition(
            pay_expense,
            request.user,
            payment_method_id=request.data.get('payment_method'),
            payment_reference=request.data.get('payment_reference', ''),
            droits=self._droits(),
        )

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """Annuler une dépense et son mouvement de caisse."""
        from .services import cancel_expense
        return self._transition(
            cancel_expense, request.user, request.data.get('reason', '')
        )

    @action(detail=False, methods=['get'])
    def stats(self, request):
        """
        Statistiques des dépenses, sur EXACTEMENT le périmètre de la liste.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ CETTE ACTION AGRÉGEAIT CE QUE LA LISTE REFUSE.                       │
        │                                                                      │
        │ Elle réimplémentait une TROISIÈME variante du périmètre -            │
        │ `Q(warehouse_id__in=…) | Q(warehouse__isnull=True)` - là où          │
        │ `get_queryset` appliquait `restrict_visibility_for_request` et sa    │
        │ portée par CRÉATEUR. Deux conséquences, toutes deux silencieuses :   │
        │                                                                      │
        │ - un CAISSIER a `cashbook.view`, et cette action lui est ouverte :   │
        │   il y lisait les dépenses de tous ses collègues du même dépôt,      │
        │   agrégées, alors que `GET /expenses/` les lui refuse une à une ;    │
        │ - les dépenses d'établissement (sans entrepôt) y étaient TOLÉRÉES    │
        │   pour un gérant, quand la liste les réserve au propriétaire.        │
        │                                                                      │
        │ Le correctif n'ajoute pas un filtre, il SUPPRIME la copie :          │
        │ `get_queryset` porte déjà l'organisation, le rôle et les bornes de   │
        │ date. Il ne reste ici que le statut, qui est propre à la statistique.│
        └──────────────────────────────────────────────────────────────────────┘
        """
        organization = self.get_organization()
        queryset = self.get_queryset().filter(status__in=['approved', 'paid'])

        from .services import primary_sum
        primary = organization.currency or 'CDF'

        # Totaux PAR DEVISE (le tiroir ne mélange jamais les devises) ET total
        # converti en devise principale (chiffre comptable, pour le budget/P&L).
        by_currency = list(
            queryset.values('currency').annotate(
                total=Sum('amount', default=Decimal('0.00')),
                count=Count('id'),
            ).order_by('currency')
        )
        totals = queryset.aggregate(
            total_primary=primary_sum('amount'),
            count=Count('id'),
        )

        # Par catégorie (ventilé par devise)
        by_category = queryset.values(
            'currency', 'category__name', 'category__color'
        ).annotate(
            total=Sum('amount', default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('-total')

        # Par mois (ventilé par devise)
        by_month = queryset.annotate(
            month=TruncMonth('expense_date')
        ).values('month', 'currency').annotate(
            total=Sum('amount', default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('month', 'currency')

        return Response({
            'currency': primary,
            'by_currency': by_currency,
            'total_primary': totals['total_primary'],
            # `total` = rétro-compat : désormais le total CONVERTI en devise
            # principale, plus jamais une somme de devises hétérogènes.
            'total': totals['total_primary'],
            'count': totals['count'],
            'by_category': list(by_category),
            'by_month': list(by_month),
        })


# =============================================================================
# CASH MOVEMENT VIEWSET
# =============================================================================

class CashMovementViewSet(ExportResponseMixin, TenantViewSetMixin,
                          viewsets.ModelViewSet):
    """
    ViewSet pour les mouvements de caisse.
    
    Les mouvements liés aux ventes et dépenses sont créés automatiquement.
    Ce ViewSet permet aussi de créer des mouvements manuels
    (apports de fonds, retraits, ajustements, etc.).

    Filtrage par entrepôt : un mouvement est visible si
    - le membre est ``owner``, OU
    - la vente liée appartient au périmètre du membre, OU
    - la dépense liée appartient au périmètre du membre.
    """

    queryset = CashMovement.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = CashMovementFilter
    search_fields = ['reference', 'description', 'notes']
    ordering_fields = ['movement_date', 'amount', 'created_at']
    ordering = ['-movement_date']

    select_related_fields = [
        'payment_method', 'sale', 'expense', 'customer', 'supplier',
        'created_by', 'cancelled_by',
    ]

    action_permissions = {
        'list': 'cashbook.view',
        'retrieve': 'cashbook.view',
        # Exporter, c'est LIRE. Sans cette ligne, `HasPermission` refuse la
        # route à TOUS les rôles, en silence.
        'export_report': 'cashbook.view_reports',
        'create': 'cashbook.create_movement',
        'update': 'cashbook.create_movement',
        'partial_update': 'cashbook.create_movement',
        'destroy': 'cashbook.delete_movement',
        'cancel': 'cashbook.cancel_movement',
        'summary': 'cashbook.view',
        'daily_report': 'cashbook.view_reports',
        'monthly_report': 'cashbook.view_reports',
        'annual_report': 'cashbook.view_reports',
        'custom_report': 'cashbook.view_reports',
        'bilan': 'cashbook.view_reports',
        'balance': 'cashbook.view',
    }

    http_method_names = ['get', 'post', 'head', 'options']

    def get_serializer_class(self):
        if self.action == 'list':
            return CashMovementListSerializer
        elif self.action == 'create':
            return CashMovementCreateSerializer
        return CashMovementDetailSerializer

    def _scope_cash_movements_to_membership(self, queryset):
        """Le périmètre d'un mouvement de caisse, par le helper PARTAGÉ.

        Le corps vivait ici, et `reports/_scope_cash_movements` en tenait une
        seconde version, plus tolérante : deux soldes pour le même tiroir. Il
        vit désormais dans `apps.core.warehouse_scope`, que les deux appellent.
        """
        from apps.core.warehouse_scope import TOUT, etendue_de_la_requete

        return filter_cash_movement_queryset(
            queryset,
            get_membership_for_request(self.request),
            nature=nature_de_la_requete(self.request),
            # Une liste (et le solde qu'on en tire) part du défaut ; une fiche
            # se cherche dans tout ce qui est lisible.
            etendue=(
                TOUT if getattr(self, 'detail', False)
                else etendue_de_la_requete(self.request)
            ),
        )

    # ------------------------------------------------------------------
    # Agrégation PAR DEVISE (jamais de somme inter-devises, jamais de
    # conversion : une caisse multi-devise reflète le tiroir physique où
    # chaque devise se cumule séparément). Les soldes se calculent dans
    # `apps.cashbook.soldes`, et nulle part ailleurs.
    # ------------------------------------------------------------------
    def _primary_currency(self):
        return (self.get_organization().currency or 'CDF')

    def _base_de_caisse(self):
        """Tout l'historique lisible : non annulé, dans le périmètre du rôle."""
        return self._scope_cash_movements_to_membership(
            CashMovement.objects.filter(
                organization=self.get_organization(), is_cancelled=False,
            )
        )

    def get_queryset(self):
        queryset = super().get_queryset()

        queryset = self._scope_cash_movements_to_membership(queryset)

        return queryset.filter(_bornes_de_la_requete(self.request.query_params))

    def perform_create(self, serializer):
        """Le corps vit dans `services.create_manual_cash_movement`, partagé avec le journal."""
        from .services import create_manual_cash_movement

        create_manual_cash_movement(
            serializer,
            organization=self.get_organization(),
            user=self.request.user,
        )

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """Annuler un mouvement de caisse. Le corps vit dans `services`."""
        from .services import TransitionRefusee, cancel_cash_movement
        movement = self.get_object()
        try:
            cancel_cash_movement(movement, request.user, request.data.get('reason', ''))
        except TransitionRefusee as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CashMovementDetailSerializer(movement).data)

    @action(detail=False, methods=['get'])
    def balance(self, request):
        """
        Solde actuel de la caisse, ventilé PAR DEVISE (tiroir physique).

        Le solde est la SOMME des mouvements lisibles, plus le dernier
        `balance_after` : celui-ci ment après une vente faite hors ligne, après
        une annulation et pour un rôle borné (voir `apps/cashbook/soldes.py`).
        C'est aussi le calcul de la clôture des rapports : l'accueil du livre
        de caisse et le rapport du jour disent le même chiffre.
        """
        primary = self._primary_currency()
        scoped_qs = self._base_de_caisse()

        balances = soldes(scoped_qs)
        today_totals = totaux_par_devise(
            scoped_qs.filter(dans_les_jours(timezone.localdate(), timezone.localdate()))
        )

        by_currency = []
        for ccy in ordre_des_devises(primary, balances, today_totals):
            t = today_totals.get(ccy) or {}
            tin = t.get('total_in', Decimal('0.00'))
            tout = t.get('total_out', Decimal('0.00'))
            by_currency.append({
                'currency': ccy,
                'balance': balances.get(ccy, Decimal('0.00')),
                'today_in': tin,
                'today_out': tout,
                'today_net': tin - tout,
            })

        # Champs scalaires = devise principale uniquement (rétro-compat ; plus
        # jamais une somme mélangée de devises différentes).
        primary_row = next((r for r in by_currency if r['currency'] == primary), None)
        return Response({
            'by_currency': by_currency,
            'currency': primary,
            'balance': primary_row['balance'] if primary_row else Decimal('0.00'),
            'today_in': primary_row['today_in'] if primary_row else Decimal('0.00'),
            'today_out': primary_row['today_out'] if primary_row else Decimal('0.00'),
            'today_net': primary_row['today_net'] if primary_row else Decimal('0.00'),
        })

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Résumé des mouvements avec totaux par type et direction."""
        organization = self.get_organization()
        queryset = self._scope_cash_movements_to_membership(
            CashMovement.objects.filter(organization=organization, is_cancelled=False)
        )

        queryset = queryset.filter(_bornes_de_la_requete(request.query_params))

        primary = self._primary_currency()

        # Totaux PAR DEVISE (jamais de somme inter-devises).
        by_currency = [
            {'currency': devise, **totaux}
            for devise, totaux in sorted(totaux_par_devise(queryset).items())
        ]

        # Par type de mouvement (ventilé par devise).
        by_type = queryset.values(
            'currency', 'movement_type', 'direction'
        ).annotate(
            total=Sum('amount', default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('currency', '-total')

        # Par jour (ventilé par devise).
        by_day = queryset.annotate(
            day=TruncDate('movement_date')
        ).values('day', 'currency').annotate(
            total_in=Sum('amount', filter=Q(direction='in'), default=Decimal('0.00')),
            total_out=Sum('amount', filter=Q(direction='out'), default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('day', 'currency')

        # Scalaires = devise principale (rétro-compat).
        primary_totals = next(
            (r for r in by_currency if r['currency'] == primary),
            {'total_in': Decimal('0.00'), 'total_out': Decimal('0.00'),
             'net': Decimal('0.00'), 'count': 0},
        )
        return Response({
            'currency': primary,
            'total_in': primary_totals['total_in'],
            'total_out': primary_totals['total_out'],
            'net': primary_totals['net'],
            'count': primary_totals['count'],
            'by_currency': by_currency,
            'by_type': list(by_type),
            'by_day': list(by_day),
        })

    # ------------------------------------------------------------------
    # Les rapports de caisse : UNE fenêtre, UN calcul
    # ------------------------------------------------------------------
    #
    # ┌──────────────────────────────────────────────────────────────────┐
    # │ L'ÉCRAN ET LE DOCUMENT AVAIENT DEUX FENÊTRES.                    │
    # │                                                                  │
    # │ Les quatre actions JSON lisaient leurs paramètres elles-mêmes :  │
    # │ date brute passée à l'ORM, `int()` non gardé (500 sur une faute  │
    # │ de frappe), année prise en UTC. L'export, lui, passait par        │
    # │ `_report_window`. Tout passe désormais par `_rapport_de_caisse`, │
    # │ et le fichier ne peut plus dire autre chose que l'écran.         │
    # └──────────────────────────────────────────────────────────────────┘

    @staticmethod
    def _movements_by_day(movements):
        """Totaux par jour, ventilés par devise."""
        return movements.order_by().annotate(
            day=TruncDate('movement_date')
        ).values('day', 'currency').annotate(
            total_in=Sum('amount', filter=Q(direction='in'), default=Decimal('0.00')),
            total_out=Sum('amount', filter=Q(direction='out'), default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('day', 'currency')

    @staticmethod
    def _movements_by_month(movements):
        """Totaux par mois, ventilés par devise."""
        return movements.order_by().annotate(
            month=TruncMonth('movement_date')
        ).values('month', 'currency').annotate(
            total_in=Sum('amount', filter=Q(direction='in'), default=Decimal('0.00')),
            total_out=Sum('amount', filter=Q(direction='out'), default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('month', 'currency')

    def _report_window(self, request, scope) -> 'FenetreDeCaisse':
        """
        La fenêtre d'un rapport de caisse, et ce qu'elle recouvre.

        `base_qs` porte TOUT l'historique lisible (pour l'ouverture),
        `movements` la période, `debut` et `fin` ses bornes, incluses.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ ⚠ ICI, `filter_queryset` N'EST JAMAIS APPELÉ.                       │
        │                                                                      │
        │ Seul le périmètre du RÔLE s'applique                                 │
        │ (`_scope_cash_movements_to_membership`). Tout `?warehouse=` ou       │
        │ `?user=` envoyé sur ces rapports serait donc IGNORÉ, en silence - et │
        │ l'en-tête du document n'en dit rien non plus.                        │
        │                                                                      │
        │ Ce n'est pas un défaut aujourd'hui : aucune des deux surfaces ne les │
        │ envoie (`app/dashboard/cashbook/reports` n'a pas de                  │
        │ `PerimeterFilters`, `caisse/rapports.tsx` pas de `usePerimetre`).    │
        │ C'est un PIÈGE : le jour où l'une des deux reçoit le composant, le   │
        │ filtre sera mort-né et le document plus large que l'écran qui l'a    │
        │ déclenché. Poser un filtre ici, c'est d'abord le faire mordre -      │
        │ puis écrire les deux lignes de `perimeter_filters` dans l'en-tête.   │
        └──────────────────────────────────────────────────────────────────────┘
        """
        import calendar
        import datetime

        base_qs = self._base_de_caisse()
        p = request.query_params
        aujourdhui = timezone.localdate()

        if scope == 'daily':
            jour = parse_day(p['date']) if p.get('date') else aujourdhui
            return FenetreDeCaisse(
                scope=scope,
                libelle=f"Journée du {format_day(jour.isoformat())}",
                base_qs=base_qs,
                # ⚠ Un ordre TOTAL : le solde courant de chaque mouvement en
                # dépend, et deux mouvements de la même seconde ne doivent pas
                # changer de place d'une page à l'autre.
                movements=base_qs.filter(dans_les_jours(jour, jour)).select_related(
                    'payment_method', 'sale', 'expense', 'customer', 'supplier',
                    'created_by', 'income_category', 'expense_category',
                ).order_by('movement_date', 'created_at', 'id'),
                debut=jour,
                fin=jour,
            )

        if scope == 'monthly':
            annee = parse_year(p.get('year'), aujourdhui.year)
            mois = parse_month(p.get('month'), aujourdhui.month)
            debut = datetime.date(annee, mois, 1)
            fin = datetime.date(annee, mois, calendar.monthrange(annee, mois)[1])
            return FenetreDeCaisse(
                scope=scope,
                libelle=month_label(f"{annee:04d}-{mois:02d}"),
                base_qs=base_qs,
                movements=base_qs.filter(dans_les_jours(debut, fin)),
                debut=debut,
                fin=fin,
            )

        if scope == 'annual':
            annee = parse_year(p.get('year'), aujourdhui.year)
            debut = datetime.date(annee, 1, 1)
            fin = datetime.date(annee, 12, 31)
            return FenetreDeCaisse(
                scope=scope,
                libelle=f"Année {annee}",
                base_qs=base_qs,
                movements=base_qs.filter(dans_les_jours(debut, fin)),
                debut=debut,
                fin=fin,
            )

        debut, fin = p.get('date_from'), p.get('date_to')
        if not debut or not fin:
            raise DRFValidationError(
                {'detail': "Les paramètres date_from et date_to sont requis."}
            )
        debut = parse_day(debut, champ='date_from')
        fin = parse_day(fin, champ='date_to')
        if debut > fin:
            raise DRFValidationError(
                {'date_to': "La date de fin doit suivre la date de début."}
            )
        return FenetreDeCaisse(
            scope=scope,
            libelle=f"Du {format_day(debut.isoformat())} au {format_day(fin.isoformat())}",
            base_qs=base_qs,
            movements=base_qs.filter(dans_les_jours(debut, fin)),
            debut=debut,
            fin=fin,
        )

    def _rapport_de_caisse(self, request, scope) -> 'RapportDeCaisse':
        """
        Ouverture, totaux et colonnes d'un rapport, pour l'écran comme pour le
        document : le seul endroit où ils se calculent.
        """
        fenetre = self._report_window(request, scope)
        principale = self._primary_currency()
        ouverture = soldes_avant(fenetre.base_qs, fenetre.debut)
        totaux = totaux_par_devise(fenetre.movements)
        devises = devises_du_rapport(principale, ouverture, totaux)
        return RapportDeCaisse(
            fenetre=fenetre,
            principale=principale,
            ouverture=ouverture,
            totaux=totaux,
            devises=devises,
            by_currency=rapport_par_devise(devises, ouverture, totaux),
        )

    def _champs_communs(self, rapport) -> dict:
        """
        Les champs que portent les quatre rapports.

        `currencies` nomme les colonnes de l'écran (une par devise, la
        principale en tête). `by_type` reste servi pour les terminaux en
        service, qui l'affichent encore ; les écrans neufs ne le lisent plus.
        Le bilan a son propre point d'accès (`/bilan/`).
        """
        zero = Decimal('0.00')
        ligne = next(
            (r for r in rapport.by_currency if r['currency'] == rapport.principale),
            {'opening_balance': zero, 'closing_balance': zero,
             'total_in': zero, 'total_out': zero, 'net': zero},
        )
        by_type = rapport.fenetre.movements.order_by().values(
            'currency', 'movement_type', 'direction'
        ).annotate(
            total=Sum('amount', default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('currency', 'direction', '-total')
        return {
            'currency': rapport.principale,
            'currencies': rapport.devises,
            'opening_balance': ligne['opening_balance'],
            'closing_balance': ligne['closing_balance'],
            'total_in': ligne['total_in'],
            'total_out': ligne['total_out'],
            'net': ligne['net'],
            'by_currency': rapport.by_currency,
            'by_type': list(by_type),
        }

    def _portee(self, request):
        """La portée demandée (`daily` par défaut), ou un refus qui la nomme."""
        from apps.cashbook.reports import SCOPE_BASENAMES

        scope = (request.query_params.get('scope') or 'daily').strip()
        if scope not in SCOPE_BASENAMES:
            raise DRFValidationError({
                'scope': "Portée inconnue. Attendu : "
                         + ', '.join(sorted(SCOPE_BASENAMES)) + '.',
            })
        return scope

    @staticmethod
    def _portee_du_bilan(scope):
        """Le bilan ne se tire pas sur une journée : refus nommé."""
        from apps.cashbook.bilan import PORTEES_DU_BILAN, REFUS_PORTEE

        if scope not in PORTEES_DU_BILAN:
            raise DRFValidationError({'scope': REFUS_PORTEE})

    @staticmethod
    def _tri(request):
        """Le tri du bilan (alphabétique par défaut), ou un refus qui le nomme."""
        from apps.cashbook.bilan import TRI_DEFAUT, TRIS

        tri = (request.query_params.get('tri') or TRI_DEFAUT).strip()
        if tri not in TRIS:
            raise DRFValidationError({
                'tri': "Tri inconnu. Attendu : " + ', '.join(TRIS) + '.',
            })
        return tri

    def _taux(self, rapport):
        """Le taux du jour des devises du rapport, pour convertir ses SOLDES."""
        return taux_du_jour(self.get_organization(), rapport.devises, rapport.principale)

    def _bilan(self, rapport, tri):
        """Le bilan de la fenêtre d'un rapport : mêmes colonnes, même report."""
        from apps.cashbook.bilan import construire_bilan

        fenetre = rapport.fenetre
        return construire_bilan(
            fenetre.movements,
            devises=rapport.devises, ouverture=rapport.ouverture,
            principale=rapport.principale, scope=fenetre.scope,
            libelle=fenetre.libelle, debut=fenetre.debut, fin=fenetre.fin,
            taux=self._taux(rapport), tri=tri,
        )

    @action(detail=False, methods=['get'], url_path='bilan')
    def bilan(self, request):
        """
        L'Actif, le Passif et la Synthèse de caisse d'un mois, d'une année ou
        d'une période : la fenêtre « Bilan de caisse ».

        Les trois vues sont rendues ensemble (`vues`) : elles lisent les mêmes
        lignes, et la fenêtre qui passe de l'une à l'autre n'a rien à redemander.
        """
        from apps.cashbook.bilan import bilan_en_json

        scope = self._portee(request)
        self._portee_du_bilan(scope)
        tri = self._tri(request)
        rapport = self._rapport_de_caisse(request, scope)
        return Response(bilan_en_json(self._bilan(rapport, tri)))

    @staticmethod
    def _nets_convertis(movements, *, par_mois):
        """
        Le net de chaque jour (ou mois), en devise principale, au taux FIGÉ :
        la colonne « Net converti » des documents de période.
        """
        from .soldes import CHAMP_CONVERTI, cle_de_periode, montant_converti

        tronc = TruncMonth('movement_date') if par_mois else TruncDate('movement_date')
        lignes = movements.order_by().annotate(borne=tronc).values('borne').annotate(
            net=Sum(montant_converti(), output_field=CHAMP_CONVERTI),
        )
        cles = {}
        for l in lignes:
            if l['borne'] is None:
                continue
            cles[cle_de_periode(l['borne'], par_mois=par_mois)] = l['net'] or Decimal('0')
        return cles

    @action(detail=False, methods=['get'], url_path='export-report')
    def export_report(self, request):
        """
        Les rapports de caisse, en PDF, classeur ou CSV.

        `?vue=` choisit le document : `mouvements` (par défaut, le rapport de
        l'onglet), `actif`, `passif` ou `synthese` (mois, année ou période
        seulement). `?tri=` range les motifs d'un bilan.

        ┌──────────────────────────────────────────────────────────────────┐
        │ LE JOURNALIER PORTE LA JOURNÉE ENTIÈRE.                          │
        │                                                                  │
        │ Le document dessiné dans le navigateur ne mettait dans son        │
        │ tableau que `movements.results`, c'est-à-dire les vingt lignes    │
        │ paginées à l'écran, sous une synthèse qui annonçait tout le jour. │
        │ Ici la liste n'est pas paginée.                                   │
        └──────────────────────────────────────────────────────────────────┘
        """
        from apps.cashbook.reports import (
            VUES_DOCUMENT,
            basename,
            build_bilan_cash_report,
            build_daily_cash_report,
            build_period_cash_report,
        )

        fmt = self.get_export_format(request)
        scope = self._portee(request)
        vue = (request.query_params.get('vue') or 'mouvements').strip()
        if vue not in VUES_DOCUMENT:
            raise DRFValidationError({
                'vue': "Vue inconnue. Attendu : " + ', '.join(VUES_DOCUMENT) + '.',
            })
        if vue != 'mouvements':
            self._portee_du_bilan(scope)
        tri = self._tri(request)

        organization = self.get_organization()
        rapport = self._rapport_de_caisse(request, scope)
        movements = rapport.fenetre.movements
        commun = {'by_currency': rapport.by_currency, 'currency': rapport.principale}

        if vue != 'mouvements':
            spec = build_bilan_cash_report(
                organization, scope=scope, vue=vue, bilan=self._bilan(rapport, tri), **commun,
            )
        elif scope == 'daily':
            tous = list(movements)
            soldes_courants(tous, rapport.ouverture)
            spec = build_daily_cash_report(
                organization, libelle=rapport.fenetre.libelle, movements=tous,
                devises=rapport.devises, taux=self._taux(rapport), **commun,
            )
        else:
            par_mois = scope == 'annual'
            seaux = (
                self._movements_by_month(movements) if par_mois
                else self._movements_by_day(movements)
            )
            spec = build_period_cash_report(
                organization, scope=scope, libelle=rapport.fenetre.libelle,
                periodes=periodes(seaux, rapport.devises, rapport.ouverture,
                                  par_mois=par_mois),
                nets_convertis=self._nets_convertis(movements, par_mois=par_mois),
                devises=rapport.devises, taux=self._taux(rapport), **commun,
            )

        return self.render_export(spec, basename(scope, vue), fmt)

    @action(detail=False, methods=['get'], url_path='daily-report')
    def daily_report(self, request):
        """
        Rapport journalier détaillé.

        Le solde courant de chaque mouvement (`running_balance`) est calculé
        sur la JOURNÉE ENTIÈRE, depuis l'ouverture, PUIS la liste est paginée :
        calculé sur une page, il repartirait de zéro à la page suivante.
        """
        rapport = self._rapport_de_caisse(request, 'daily')
        p = request.query_params
        page = parse_entier(
            p.get('page'), 1, champ='page', mini=1, maxi=1_000_000,
            message="Numéro de page attendu (1 ou plus).",
        )
        page_size = parse_entier(
            p.get('page_size'), 20, champ='page_size', mini=1, maxi=500,
            message="Taille de page attendue entre 1 et 500.",
        )

        tous = list(rapport.fenetre.movements)
        soldes_courants(tous, rapport.ouverture)
        total = len(tous)
        debut = (page - 1) * page_size

        return Response({
            **self._champs_communs(rapport),
            'date': rapport.fenetre.debut.isoformat(),
            'movements': {
                'results': CashMovementReportSerializer(
                    tous[debut:debut + page_size], many=True,
                ).data,
                'count': total,
                'page': page,
                'page_size': page_size,
                'total_pages': (total + page_size - 1) // page_size,
            },
        })

    @staticmethod
    def _depenses_par_categorie(movements):
        """Le détail des dépenses par catégorie, que le terminal affiche."""
        return list(movements.order_by().filter(
            movement_type='expense',
            expense__isnull=False,
        ).values(
            'currency', 'expense__category__name', 'expense__category__color'
        ).annotate(
            total=Sum('amount', default=Decimal('0.00')),
            count=Count('id'),
        ).order_by('-total'))

    def _rapport_de_periode(self, request, scope, *, par_mois):
        """
        Le corps commun aux rapports mensuel, annuel et personnalisé.

        `periods` est le détail par jour (ou par mois) DÉJÀ pivoté : chaque
        devise sur chaque période, son solde reporté. C'est ce que lisent les
        écrans neufs, une colonne par devise ; `by_day` / `by_month` et
        `expense_by_category` restent servis pour les terminaux en service.
        """
        rapport = self._rapport_de_caisse(request, scope)
        movements = rapport.fenetre.movements
        seaux = list(
            self._movements_by_month(movements) if par_mois
            else self._movements_by_day(movements)
        )
        return rapport, {
            **self._champs_communs(rapport),
            'count': movements.count(),
            'expense_by_category': self._depenses_par_categorie(movements),
            'periods': periodes(seaux, rapport.devises, rapport.ouverture, par_mois=par_mois),
        }, seaux

    @action(detail=False, methods=['get'], url_path='monthly-report')
    def monthly_report(self, request):
        """Rapport mensuel avec totaux par jour."""
        rapport, corps, seaux = self._rapport_de_periode(request, 'monthly', par_mois=False)
        return Response({
            **corps,
            'year': rapport.fenetre.debut.year,
            'month': rapport.fenetre.debut.month,
            'by_day': seaux,
        })

    @action(detail=False, methods=['get'], url_path='annual-report')
    def annual_report(self, request):
        """Rapport annuel avec totaux par mois."""
        rapport, corps, seaux = self._rapport_de_periode(request, 'annual', par_mois=True)
        return Response({
            **corps,
            'year': rapport.fenetre.debut.year,
            'by_month': seaux,
        })

    @action(detail=False, methods=['get'], url_path='custom-report')
    def custom_report(self, request):
        """Rapport personnalisé sur une période donnée."""
        rapport, corps, seaux = self._rapport_de_periode(request, 'custom', par_mois=False)
        return Response({
            **corps,
            'date_from': rapport.fenetre.debut.isoformat(),
            'date_to': rapport.fenetre.fin.isoformat(),
            'by_day': seaux,
        })


@dataclass(frozen=True)
class FenetreDeCaisse:
    """Une fenêtre de rapport : sa portée, son libellé, ses mouvements, ses bornes."""

    scope: str
    libelle: str
    base_qs: Any
    movements: Any
    debut: date
    fin: date


@dataclass(frozen=True)
class RapportDeCaisse:
    """Ce que les rapports, le bilan et leurs documents lisent tous."""

    fenetre: FenetreDeCaisse
    principale: str
    ouverture: dict
    totaux: dict
    devises: list
    by_currency: list


class CashCountViewSet(ExportableListMixin, TenantViewSetMixin, viewsets.ModelViewSet):
    """
    Les comptages de caisse : constater ce qu'il y a dans le tiroir.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UN COMPTAGE EST UNE TRACE : IL NE SE MODIFIE NI NE SE SUPPRIME.          │
    │                                                                          │
    │ `http_method_names` ferme `put`, `patch` et `delete`. Un tiroir faux      │
    │ qu'on peut corriger après coup ne prouve plus rien, et c'est précisément │
    │ ce qu'un comptage existe pour prouver. Ce qui se corrige, c'est la       │
    │ CAISSE, par l'inscription de l'écart - un second geste, motivé.          │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ DRF VÉRIFIE LES PERMISSIONS AVANT LA MÉTHODE : sans fermeture explicite,
      un `DELETE` rendrait 403 (« vous n'avez pas le droit ») au lieu de 405
      (« cette écriture n'existe pas »). La seconde réponse est la vraie.
    """

    queryset = CashCount.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['counted_at']
    ordering = ['-counted_at']
    select_related_fields = ['counted_by']
    prefetch_related_fields = ['warehouses', 'currencies']

    action_permissions = {
        'list': 'cashbook.view',
        'retrieve': 'cashbook.view',
        'create': 'cashbook.count',
        # L'aperçu AVANT la saisie : sans lui, le compteur taperait à l'aveugle.
        # Même droit que le comptage : il porte les mêmes chiffres.
        'attendu': 'cashbook.count',
        'inscrire_ecart': 'cashbook.count',
        # Les deux documents sont des LECTURES : le journal des comptages et la
        # fiche d'un comptage ne montrent rien de plus que la liste et le
        # détail, et c'est un gérant qui les classe, pas forcément celui qui a
        # compté. Même droit qu'eux, donc.
        'export': 'cashbook.view',
        'export_fiche': 'cashbook.view',
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ `'*'` SUR LES TROIS ÉCRITURES FERMÉES, ET C'EST LE MESSAGE.      │
        # │                                                                  │
        # │ DRF vérifie les permissions AVANT de chercher son gestionnaire : │
        # │ non listées, elles tombent sur « action non listée = accès       │
        # │ refusé » et rendent 403, c'est-à-dire « il vous manque un droit »│
        # │ là où la vérité est « cette écriture n'existe pas ». Ouvertes    │
        # │ ici, c'est `http_method_names` qui répond, et il répond 405.     │
        # │ Aucune écriture n'est possible pour autant : le gestionnaire a   │
        # │ été retiré, il n'y a rien à appeler. Précédent : `StockViewSet`  │
        # │ `.create` (lot 4 du chantier de parité).                         │
        # └──────────────────────────────────────────────────────────────────┘
        'update': '*',
        'partial_update': '*',
        'destroy': '*',
    }

    http_method_names = ['get', 'post', 'head', 'options']
    export_basename = BASENAME_JOURNAL

    def get_serializer_class(self):
        if self.action == 'create':
            return CashCountCreateSerializer
        if self.action == 'inscrire_ecart':
            return InscrireEcartSerializer
        return CashCountSerializer

    def get_queryset(self):
        """
        Ce qu'un membre lit : les SIENS, plus ceux faits dans ses dépôts.

        ⚠ UNE LECTURE S'UNIT, et c'est ce qui garantit de ne rien perdre : un
          comptage appartient à son auteur ET à son dépôt. Un gérant doit voir
          ce que ses caissiers ont compté chez lui ; un caissier doit retrouver
          le sien même après un changement d'affectation.

        ⚠ UN COMPTAGE SANS DÉPÔT NE SE VOIT QUE DE SON AUTEUR (et du
          propriétaire, qui n'est borné par rien) : c'est une opération
          d'établissement, la règle du livre de caisse.

        ⚠ `.distinct()` EST OBLIGATOIRE : `warehouses__in` traverse un M2M, et
          un comptage portant deux dépôts du périmètre sortirait en double -
          ce dont la pagination dépend.
        """
        from apps.core.warehouse_scope import (
            LECTURE, TOUT, entrepots_du_perimetre, etendue_de_la_requete,
        )

        queryset = super().get_queryset()
        membership = get_membership_for_request(self.request)
        depots = entrepots_du_perimetre(
            membership, LECTURE,
            # Une LISTE part du défaut, une FICHE se cherche dans tout ce qui
            # est lisible : sans quoi un comptage qu'on a le droit de relire
            # répondrait « introuvable » dès qu'un filtre d'écran a resserré la
            # liste. ⚠ Une lecture sans étendue LÈVE (`_verifier_etendue`).
            etendue=(
                TOUT if getattr(self, 'detail', False)
                else etendue_de_la_requete(self.request)
            ),
        )
        if depots is None:
            return queryset
        return queryset.filter(
            Q(counted_by=self.request.user) | Q(warehouses__id__in=depots)
        ).distinct()

    def _entrepots_du_comptage(self, membership, demandes):
        """Les dépôts du comptage, par le MÊME corps que le journal."""
        from .comptage import entrepots_du_comptage

        return entrepots_du_comptage(membership, demandes)

    @action(detail=False, methods=['get'])
    def attendu(self, request):
        """
        L'aperçu avant la saisie : ce que le livre annonce, par devise.

        `?warehouse=<id>` borne à un dépôt ; sans lui, tous ceux du compteur.
        """
        from . import comptage as regles

        membership = get_membership_for_request(request)
        demande = request.query_params.get('warehouse')
        depots = self._entrepots_du_comptage(
            membership, [demande] if demande else None
        )
        lignes = regles.attendu(self.get_organization(), request.user, depots)
        return Response({
            'warehouses': [str(d) for d in depots],
            'currencies': [
                {
                    'currency': code,
                    'cash_in': str(v['cash_in']),
                    'cash_out': str(v['cash_out']),
                    'expected': str(v['expected']),
                }
                for code, v in sorted(lignes.items())
            ],
        })

    def create(self, request, *args, **kwargs):
        """Enregistre un comptage, par le service que le journal appelle aussi."""
        from . import comptage as regles
        from .services import TransitionRefusee

        entree = self.get_serializer(data=request.data)
        entree.is_valid(raise_exception=True)
        membership = get_membership_for_request(request)
        depots = self._entrepots_du_comptage(
            membership, entree.validated_data.get('warehouses')
        )
        try:
            comptage = regles.enregistrer_comptage(
                self.get_organization(),
                auteur=request.user,
                entrepots=depots,
                comptes=entree.validated_data['counts'],
                notes=entree.validated_data.get('notes', ''),
            )
        except regles.NoteRequise as exc:
            # ⚠ `{'notes': …}` ET NON `{'detail': …}` : c'est le contrat du Z,
            #   sur lequel le back-office branche son message SOUS le champ.
            #   Les confondre ferait disparaître l'erreur là où personne ne la
            #   lit. C'est pourquoi `NoteRequise` est une exception distincte.
            return Response({'notes': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except TransitionRefusee as exc:
            return Response(
                {'detail': str(exc), 'code': exc.code},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            CashCountSerializer(comptage).data, status=status.HTTP_201_CREATED
        )

    def build_export_spec(self, request, queryset):
        """Le journal des comptages : le périmètre FILTRÉ, jamais la page."""
        return build_cash_count_journal(
            queryset.prefetch_related('warehouses', 'currencies'),
            self.get_organization(),
        )

    @action(detail=True, methods=['get'], url_path='export')
    def export_fiche(self, request, pk=None):
        """
        La fiche d'UN comptage, en PDF, classeur ou CSV.

        ⚠ LE NOM DE L'ACTION DIFFÈRE DE CELUI DE LA LISTE, et il le faut : les
          deux routes ne se heurtent pas (`/cash-counts/export/` et
          `/cash-counts/{id}/export/`), mais deux méthodes du même nom sur la
          même classe se remplaceraient, et le journal disparaîtrait sans un
          mot.
        """
        comptage = self.get_object()
        fmt = self.get_export_format(request)
        spec = build_cash_count_sheet(
            comptage,
            list(comptage.currencies.all()),
            self.get_organization(),
        )
        return self.render_export(spec, f"{BASENAME_FICHE}_{comptage.reference}", fmt)

    @action(detail=True, methods=['post'], url_path='inscrire-ecart')
    def inscrire_ecart(self, request, pk=None):
        """Aligne la caisse sur ce comptage : un ajustement par devise en écart."""
        from . import comptage as regles
        from .services import TransitionRefusee

        comptage = self.get_object()
        entree = self.get_serializer(data=request.data)
        entree.is_valid(raise_exception=True)
        try:
            regles.inscrire_ecart(
                comptage, auteur=request.user, motif=entree.validated_data['reason']
            )
        except TransitionRefusee as exc:
            return Response(
                {'detail': str(exc), 'code': exc.code},
                status=status.HTTP_400_BAD_REQUEST,
            )
        comptage.refresh_from_db()
        return Response(CashCountSerializer(comptage).data)
