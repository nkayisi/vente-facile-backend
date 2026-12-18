from uuid import UUID

from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.exceptions import ValidationError as DRFValidationError
from django.db.models import (
    Sum,
    Count,
    Avg,
    F,
    Q,
    DecimalField,
    ExpressionWrapper,
    Case,
    When,
    Value,
    DateField,
    Prefetch,
)
from django.db.models.functions import (
    Cast, Coalesce, TruncDate, TruncWeek, TruncMonth, TruncHour,
)
from django.utils import timezone
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from apps.core.clock import heure_locale
from apps.core.mixins import TenantQuerysetMixin
from apps.core.api_mixins import ActionPaginationMixin, ExportResponseMixin
from apps.core.api_permissions import IsTenantMember, HasActiveSubscription, HasPermission
from apps.core.warehouse_scope import (
    LECTURE,
    auteur_borne,
    borner_visibilite,
    entrepots_du_perimetre,
    etendue_de_la_requete,
    assert_user_allowed_for_request,
    filter_cash_movement_queryset,
    exiger_entrepot_lisible_requete,
    get_membership_for_request,
)
from apps.organizations.models import OrganizationMembership
from apps.sales.models import Sale, SaleItem, SaleReturn, Payment
from apps.products.models import Product
from apps.inventory.models import Stock, StockBatch, Warehouse
from apps.inventory.packaging import PackagingProfile, PackagingService
from apps.contacts.models import Customer
from apps.settings.services import CurrencyService
from apps.cashbook.models import CashMovement, Expense

# Les deux refus du rapport d'activité, partagés par l'action paginée et par
# l'export : deux surfaces qui refusent le même acte doivent le dire pareil.
USER_ACTIVITY_REQUIS = "Le paramètre 'user' est requis."
USER_ACTIVITY_INCONNU = "Utilisateur introuvable dans cette organisation."
# Agrégations comptables : les montants de caisse/dépenses sont convertis en
# devise principale (montant × exchange_rate) avant d'être sommés. Le livre de
# caisse, lui, reste ventilé par devise - voir apps/cashbook/views.py.
from apps.cashbook.services import (
    balance_in_primary,
    last_balance_by_currency,
    primary_avg,
    primary_sum,
)

from . import benefice
from .models import ReportTemplate, SavedReport, Dashboard
from .serializers import (
    ReportTemplateSerializer,
    SavedReportSerializer,
    DashboardSerializer,
    SalesStatsSerializer,
    SalesByPeriodSerializer,
    TopProductSerializer,
    TopCustomerSerializer,
    StockStatsSerializer,
    CashbookStatsSerializer,
    CashFlowByPeriodSerializer,
    CustomerStatsSerializer,
    SalesByCategorySerializer,
    SalesByPaymentMethodSerializer,
    DashboardSummarySerializer,
    DailyCashReportSerializer,
    DailyCashMovementSerializer,
    ProfitMarginSerializer,
    ProductProfitSerializer,
    StockDetailSerializer,
    StockMovementSummarySerializer,
)


class ReportTemplateViewSet(TenantQuerysetMixin, viewsets.ModelViewSet):
    """ViewSet pour les modèles de rapports"""
    
    queryset = ReportTemplate.objects.all()
    serializer_class = ReportTemplateSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    
    action_permissions = {
        'list': 'reports.view',
        'retrieve': 'reports.view',
        'create': 'reports.create',
        'update': 'reports.create',
        # PATCH était absent quand PUT était là : la modification partielle
        # répondait 403 pendant que la modification complète passait. Une
        # asymétrie de ce genre ne se lit dans aucun message d'erreur.
        'partial_update': 'reports.create',
        'destroy': 'reports.delete',
    }
    
    def perform_create(self, serializer):
        serializer.save(
            organization=self.get_organization(),
            created_by=self.request.user
        )


class DashboardViewSet(TenantQuerysetMixin, viewsets.ModelViewSet):
    """ViewSet pour les dashboards personnalisés"""
    
    queryset = Dashboard.objects.all()
    serializer_class = DashboardSerializer
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    
    action_permissions = {
        'list': 'reports.view',
        'retrieve': 'reports.view',
        'create': 'reports.create',
        'update': 'reports.create',
        # PATCH était absent quand PUT était là : la modification partielle
        # répondait 403 pendant que la modification complète passait. Une
        # asymétrie de ce genre ne se lit dans aucun message d'erreur.
        'partial_update': 'reports.create',
        'destroy': 'reports.delete',
    }
    
    def perform_create(self, serializer):
        serializer.save(
            organization=self.get_organization(),
            created_by=self.request.user
        )


class StatisticsViewSet(ExportResponseMixin, ActionPaginationMixin,
                        TenantQuerysetMixin, viewsets.ViewSet):
    """
    ViewSet pour les statistiques et rapports en temps réel.
    Fournit des endpoints pour différentes métriques de l'entreprise.
    """
    
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    
    action_permissions = {
        # Le résumé alimente la page d'accueil (dashboard) de tous les rôles :
        # accessible via `dashboard.view`, les données restant scopées par rôle
        # (entrepôt pour gérant/magasinier, propres données pour le caissier).
        'summary': 'dashboard.view',
        'sales': 'reports.view',
        'sales_by_period': 'reports.view',
        'sales_by_category': 'reports.view',
        'sales_by_payment_method': 'reports.view',
        'top_products': 'reports.view',
        'top_customers': 'reports.view',
        'stock': 'reports.view',
        'stock_details': 'reports.view',
        'stock_movements_summary': 'reports.view',
        # Sans cette entrée, `HasPermission` refuse l'action à TOUS les rôles
        # (« action non listée = accès refusé »), alors que le frontend l'appelle.
        'product_supplies': 'reports.view',
        'cashbook': 'reports.view',
        'cash_flow': 'reports.view',
        'daily_cash_report': 'reports.view',
        'customers': 'reports.view',
        'receivables': 'reports.view',
        'profit_margins': 'reports.view',
        'product_profits': 'reports.view',
        'sales_by_packaging': 'reports.view',
        'user_activity': 'reports.view',
        'by_warehouse': 'reports.view',
        # Ma propre journée : le caissier n'a pas `reports.view`, et c'est
        # voulu. `dashboard.view` que les quatre rôles portent, l'endpoint
        # n'acceptant aucune cible autre que le demandeur.
        'my_activity': 'dashboard.view',
        # « Ma journée » et son document : la même porte, pour la même raison.
        # La portée se décide dans l'action (`ma_journee.portee_de_la_requete`),
        # qui refuse au caissier tout paramètre autre que lui-même.
        'my_day': 'dashboard.view',
        'my_day_export': 'dashboard.view',
        # Exporter, c'est LIRE : le fichier ne porte rien que l'écran n'affiche
        # déjà, et les mêmes `_scope_*` s'appliquent. Sans cette entrée,
        # `HasPermission` refuse la route à TOUS les rôles, en silence.
        'export': 'reports.view',
    }
    
    def _accessible_warehouse_ids(self, request):
        """Renvoie ``None`` (tout) ou les entrepôts que le rapport MONTRE.

        Un rapport est une lecture, à l'étendue de la requête : la case
        « consulter tous les entrepôts » ne l'ouvre à toute l'organisation que
        si la requête le demande (`all_warehouses` ou un entrepôt précis).
        """
        membership = get_membership_for_request(request)
        if not membership:
            return None
        return entrepots_du_perimetre(
            membership, LECTURE, etendue_de_la_requete(request)
        )

    def _borner(self, qs, request, *, warehouse_field, author_field, include_null=False):
        """
        Le périmètre de LECTURE, par le corps partagé avec les vues et le tirage.

        ┌──────────────────────────────────────────────────────────────────┐
        │ « AUCUN ENTREPÔT » RENDAIT ICI LES LIGNES SANS ENTREPÔT.         │
        │                                                                  │
        │ Les listes rendent `.none()` à un membre sans affectation ; les  │
        │ rapports lui montraient les ventes anciennes sans entrepôt, et   │
        │ le même membre lisait deux choses de son périmètre. Et l'auteur  │
        │ se décidait sur le RÔLE « caissier », là où les ventes le        │
        │ décident sur `sales.view_all` : la case « Voir tout » n'ouvrait   │
        │ pas les rapports.                                                │
        └──────────────────────────────────────────────────────────────────┘
        """
        return borner_visibilite(
            qs,
            get_membership_for_request(request),
            nature=LECTURE,
            # Un rapport part du DÉFAUT du membre : un caissier n'y voit que
            # ses ventes tant qu'il ne choisit pas un collègue ou « tous ».
            etendue=etendue_de_la_requete(request),
            warehouse_field=warehouse_field,
            author_field=author_field,
            include_null_warehouse=include_null,
        )

    def _perimetre_voulu(self, request):
        """
        Le filtre VOLONTAIRE de la requête, déjà opposé au périmètre du rôle.

        Rend `(warehouse_id|None, user_id|None)`.

        ┌──────────────────────────────────────────────────────────────────┐
        │ ON REFUSE, ON N'IGNORE JAMAIS.                                   │
        │                                                                  │
        │ Retirer en silence un entrepôt hors périmètre rendrait un écran  │
        │ qui affiche « Entrepôt B » au-dessus des chiffres de A, et le    │
        │ marchand n'aurait aucun moyen de s'en apercevoir. `ValidationError`│
        │ rend 400, et la forme `{'user': "..."}` est celle que            │
        │ `user_activity` emploie déjà : les deux clients savent la rendre. │
        └──────────────────────────────────────────────────────────────────┘

        Mémoïsé sur la requête : `summary` appelle six `_scope_*`, et valider
        six fois lèverait six fois - ou, pire, cesserait de lever le jour où un
        appelant avalerait la première exception.
        """
        cache = getattr(request, '_reports_perimetre_voulu', None)
        if cache is None:
            wid = request.query_params.get('warehouse') or None
            uid = request.query_params.get('user') or None
            if wid:
                exiger_entrepot_lisible_requete(request, wid)
            if uid:
                assert_user_allowed_for_request(request, uid)
            cache = (wid, uid)
            request._reports_perimetre_voulu = cache
        return cache

    def _vouloir(self, qs, request, *, warehouse_field, user_field):
        """
        Superpose le filtre volontaire au périmètre du rôle, jamais l'inverse.

        ⚠ LE VOLONTAIRE N'HÉRITE PAS DU `| warehouse__isnull=True` que portent
        les `_scope_*`. Cette tolérance est délibérée pour le RÔLE (ventes
        anciennes sans entrepôt, dépenses d'établissement) ; l'étendre au
        filtre ferait entrer les mêmes lignes dans le total de CHAQUE entrepôt,
        et la somme des dépôts dépasserait le total.

        `user_field` à `None` : cette rubrique n'a pas d'auteur (un stock est un
        état, pas un acte). On IGNORE alors l'utilisateur voulu plutôt que de
        rendre `.none()` : un onglet qui affiche zéro parce qu'un filtre d'un
        autre onglet a traîné se lit comme une perte de données.
        """
        wid, uid = self._perimetre_voulu(request)
        if wid:
            qs = qs.filter(**{warehouse_field: wid})
        if uid and user_field:
            qs = qs.filter(**{user_field: uid})
        return qs

    def _scope_sales(self, qs, request):
        """Les ventes lisibles (ventes anciennes sans entrepôt comprises)."""
        qs = self._borner(
            qs, request, warehouse_field='warehouse_id', author_field='sold_by',
            include_null=True,
        )
        return self._vouloir(
            qs, request, warehouse_field='warehouse_id', user_field='sold_by_id'
        )

    def _scope_sale_items(self, qs, request):
        """Les lignes de vente lisibles, par leur vente."""
        qs = self._borner(
            qs, request, warehouse_field='sale__warehouse_id',
            author_field='sale__sold_by', include_null=True,
        )
        return self._vouloir(
            qs, request,
            warehouse_field='sale__warehouse_id', user_field='sale__sold_by_id',
        )

    def _scope_payments(self, qs, request):
        """Les règlements lisibles, par leur vente."""
        qs = self._borner(
            qs, request, warehouse_field='sale__warehouse_id',
            author_field='sale__sold_by', include_null=True,
        )
        return self._vouloir(
            qs, request,
            warehouse_field='sale__warehouse_id', user_field='sale__sold_by_id',
        )

    def _scope_cash_movements(self, qs, request):
        """
        Le périmètre d'un mouvement de caisse, par le helper PARTAGÉ.

        ┌──────────────────────────────────────────────────────────────────┐
        │ CE CORPS TOLÉRAIT CE QUE LE LIVRE DE CAISSE REFUSE.              │
        │                                                                  │
        │ Il portait trois clauses `isnull` de plus que                     │
        │ `CashMovementViewSet`, si bien que le même gérant lisait un solde │
        │ ici et un AUTRE là - deux écrans voisins du même back-office.     │
        │                                                                  │
        │ Le strict l'emporte : un apport sans tiroir est une opération     │
        │ d'établissement, comme un loyer, et elle reste au propriétaire.   │
        │ C'est la règle que `ExpenseViewSet` applique déjà aux dépenses    │
        │ sans entrepôt.                                                    │
        └──────────────────────────────────────────────────────────────────┘
        """
        qs = filter_cash_movement_queryset(
            qs, get_membership_for_request(request), nature=LECTURE,
            etendue=etendue_de_la_requete(request),
        )
        # Le filtre VOLONTAIRE, lui, reste sans clause `isnull` : un apport sans
        # pièce apparaîtrait sinon sous chaque dépôt, et la somme des dépôts
        # dépasserait le total du tiroir.
        #
        # ⚠ ET IL CASCADE, IL N'UNIT PAS. Comparer en OU faisait répondre une
        #   dépense de A payée au tiroir de B aux deux filtres à la fois, donc
        #   compter la même charge deux fois - le défaut que ce commentaire
        #   dénonçait tout en le commettant. Voir `apps/cashbook/entrepot.py`.
        from apps.cashbook.entrepot import expression_entrepot

        wid, uid = self._perimetre_voulu(request)
        if wid:
            qs = qs.annotate(_depot=expression_entrepot()).filter(_depot=wid)
        if uid:
            qs = qs.filter(created_by_id=uid)
        return qs

    def _scope_expenses(self, qs, request):
        """
        Les dépenses lisibles, STRICTES comme `ExpenseViewSet`.

        Une dépense sans entrepôt (loyer, salaires) est une charge
        d'ÉTABLISSEMENT : elle reste au propriétaire et à la case
        « consulter tous ». La tolérance qui vivait ici la montrait à chaque
        gérant, et le rapport contredisait la liste des dépenses.
        """
        qs = self._borner(
            qs, request, warehouse_field='warehouse_id', author_field='created_by'
        )
        return self._vouloir(
            qs, request, warehouse_field='warehouse_id', user_field='created_by_id'
        )

    def _scope_stocks(self, qs, request):
        """Les rayons lisibles. Un stock est un ÉTAT : il n'a pas d'auteur."""
        qs = self._borner(qs, request, warehouse_field='warehouse_id', author_field=None)
        # `user_field=None` : l'utilisateur voulu est ignoré, jamais traduit en
        # `.none()`.
        return self._vouloir(
            qs, request, warehouse_field='warehouse_id', user_field=None
        )

    def _scope_stock_batches(self, qs, request):
        """Les lots lisibles."""
        qs = self._borner(qs, request, warehouse_field='warehouse_id', author_field=None)
        return self._vouloir(
            qs, request, warehouse_field='warehouse_id', user_field=None
        )

    def _scope_stock_movements(self, qs, request):
        """Les mouvements de stock lisibles."""
        qs = self._borner(qs, request, warehouse_field='warehouse_id', author_field=None)
        return self._vouloir(
            qs, request, warehouse_field='warehouse_id', user_field='created_by_id'
        )

    def _parse_date_range(self, request):
        """
        Bornes de la période demandée.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ LE DÉFAUT ÉTAIT `month`, ET `month` EST CALENDAIRE.                  │
        │                                                                      │
        │ Un appel sans paramètre couvrait donc du 1er du mois à aujourd'hui.  │
        │ Relevé le 2 septembre 2026 sur les vraies données : DEUX JOURS,      │
        │ zéro vente - la dernière datait du 31 août - pendant que la même     │
        │ base rendait 18 ventes sur trente jours glissants. Toutes les        │
        │ rubriques annonçaient « Aucune donnée », et le marchand y lit une    │
        │ perte de données. Le défaut revenait les premiers jours de CHAQUE    │
        │ mois, et le terminal, qui n'envoie aucune date, y tombait toujours.  │
        │                                                                      │
        │ Le défaut est désormais GLISSANT sur trente jours. Les périodes      │
        │ calendaires restent offertes et gardent leur sens : le back-office   │
        │ les nomme « Ce mois », « Cette année », et une fenêtre nommée par un │
        │ calendrier doit suivre le calendrier. Ce qui était faux, c'était de  │
        │ l'imposer à qui ne demande rien.                                     │
        └──────────────────────────────────────────────────────────────────────┘

        Deux familles, et les libellés de l'interface disent laquelle :

        - CALENDAIRES : `today`, `week` (depuis lundi), `month` (depuis le 1er),
          `quarter`, `year` (depuis le 1er janvier).
        - GLISSANTES : `last_7_days`, `last_30_days`, `last_12_months`. Seules
          celles-ci s'emboîtent quel que soit le quantième, ce qui est la règle
          déjà retenue pour le tableau de bord (`_periode_glissante`).

        Les DATES EXPLICITES (`date_from` / `date_to`) priment sur tout, et
        c'est ce que le terminal envoie : la fenêtre ne dépend alors plus d'un
        défaut serveur qu'il ne voit pas.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ « AUJOURD'HUI » EST LE JOUR DU MARCHAND, PAS CELUI DE GREENWICH.     │
        │                                                                      │
        │ Les bornes se lisaient en `timezone.now().date()`, donc en UTC,      │
        │ pendant que le filtre `sale_date__date` résout en `TIME_ZONE`        │
        │ (Africa/Kinshasa, UTC+1). Entre 23h et minuit UTC, il est déjà le    │
        │ lendemain à Kinshasa : `end_date` désignait la veille, et TOUTE      │
        │ vente de la première heure du jour sortait de la fenêtre. Le         │
        │ marchand qui ouvre après minuit lit « Aucune donnée » sur les huit   │
        │ onglets, une heure durant, alors qu'il vient d'encaisser.            │
        │                                                                      │
        │ D'où `localdate()` ici et partout où ce module date un jour. C'est   │
        │ la règle déjà posée par `day_bounds()` côté inventaire.              │
        └──────────────────────────────────────────────────────────────────────┘
        """
        period = request.query_params.get('period', 'last_30_days')
        date_from = request.query_params.get('date_from')
        date_to = request.query_params.get('date_to')
        
        today = timezone.localdate()
        
        if date_from and date_to:
            from datetime import datetime

            # Une date malformée est une erreur de l'appelant, pas du serveur :
            # sans ce garde-fou, `strptime` remonte en 500 et masque la cause.
            try:
                start_date = datetime.strptime(date_from, '%Y-%m-%d').date()
                end_date = datetime.strptime(date_to, '%Y-%m-%d').date()
            except ValueError:
                raise DRFValidationError({
                    'date_from': "Dates attendues au format AAAA-MM-JJ.",
                })
            if start_date > end_date:
                raise DRFValidationError({
                    'date_from': "La date de début doit précéder la date de fin.",
                })
        elif period == 'today':
            start_date = today
            end_date = today
        elif period == 'week':
            start_date = today - timedelta(days=today.weekday())
            end_date = today
        elif period == 'month':
            start_date = today.replace(day=1)
            end_date = today
        elif period == 'quarter':
            quarter = (today.month - 1) // 3
            start_date = today.replace(month=quarter * 3 + 1, day=1)
            end_date = today
        elif period == 'year':
            start_date = today.replace(month=1, day=1)
            end_date = today
        elif period == 'last_7_days':
            # Sept jours AUJOURD'HUI INCLUS : `- 7` en ferait huit, et la
            # comparaison à la période précédente porterait sur deux fenêtres
            # inégales, ce qui inventerait une variation.
            start_date = today - timedelta(days=6)
            end_date = today
        elif period == 'last_12_months':
            # Douze mois PLEINS, dont le mois en cours : on part du 1er du mois
            # situé onze mois en arrière. Une fenêtre à cheval rendrait treize
            # seaux dont deux partiels, avec deux étiquettes « sept. » sur le
            # même axe. Même règle qu'au tableau de bord.
            premier = today.replace(day=1)
            recule = premier.year * 12 + (premier.month - 1) - 11
            start_date = premier.replace(year=recule // 12, month=recule % 12 + 1)
            end_date = today
        else:
            # `last_30_days`, et tout ce qui n'est pas reconnu : trente jours
            # glissants, aujourd'hui inclus.
            start_date = today - timedelta(days=29)
            end_date = today
        
        # Période précédente pour comparaison
        period_length = (end_date - start_date).days + 1
        prev_end_date = start_date - timedelta(days=1)
        prev_start_date = prev_end_date - timedelta(days=period_length - 1)
        
        return start_date, end_date, prev_start_date, prev_end_date

    @staticmethod
    def _resolve_activity_member(org, target_id):
        """
        L'employé visé par le rapport d'activité, ou `None`.

        Rend `None` plutôt que de lever : l'action et l'export refusent tous
        deux, mais ils doivent le faire avec LEURS codes (400 puis 404) et avec
        le message porté par `USER_ACTIVITY_REQUIS` / `USER_ACTIVITY_INCONNU`,
        que les deux chemins partagent pour ne pas dériver.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ `is_active` N'EST PAS UN DÉTAIL : SANS LUI, L'IDENTITÉ FUIT.         │
        │                                                                      │
        │ La composition protège les CHIFFRES - `_scope_sales` et ses sœurs    │
        │ bornent au périmètre du demandeur - mais pas le bloc `user` de la    │
        │ réponse, qui porte le nom, l'E-MAIL et le rôle de la cible.          │
        │                                                                      │
        │ Et rien ne rattrapait : `assert_user_allowed_for_membership` cherche │
        │ la cible en `is_active=True`, ne la trouvait pas, et prenait sa      │
        │ branche PERMISSIVE (« un membre introuvable n'est pas notre          │
        │ affaire »). Un gérant du dépôt A visait donc un employé DÉSACTIVÉ du │
        │ dépôt B et recevait 200 avec son adresse.                            │
        │                                                                      │
        │ ⚠ Le commentaire qui justifie cette branche permissive (« un         │
        │ magasinier reçoit déjà la liste complète de l'équipe par sa          │
        │ session ») n'est plus vrai depuis que `build_team_payload` est borné.│
        │ Le roster est désormais plus STRICT que la validation, et c'est le   │
        │ seul sens que le croisement à deux sens ne couvrait pas.             │
        │                                                                      │
        │ On s'aligne donc sur le roster : un membre désactivé n'est ni        │
        │ proposé, ni visable. `USER_ACTIVITY_INCONNU` est la bonne réponse -  │
        │ pour ce demandeur, il n'existe pas.                                  │
        └──────────────────────────────────────────────────────────────────────┘

        ⚠ L'identifiant est LU avant d'atteindre l'ORM. `?user=oops` faisait
        lever `django.core.exceptions.ValidationError` à `.filter()`, que DRF
        ne sait pas traduire : 500. La garde de `warehouse_scope` existe, mais
        elle est en aval - cette méthode la devance.
        """
        if not target_id:
            return None
        try:
            uid = target_id if isinstance(target_id, UUID) else UUID(str(target_id))
        except (TypeError, ValueError):
            return None
        return OrganizationMembership.objects.filter(
            organization=org, user_id=uid, is_active=True
        ).select_related('user').first()

    def _user_activity_data(self, request, org, membership, start_date, end_date, group_by):
        """
        L'activité d'un employé sur la période, déjà quantifiée.

        Le `breakdown` n'a jamais été paginé : cette méthode rend donc la
        période entière, et l'action comme l'export en tirent le même contenu.
        """
        target_user = membership.user

        money = dict(output_field=DecimalField())

        # --- Ventes de l'utilisateur (scopées au périmètre du demandeur) ---
        sales = self._scope_sales(
            Sale.objects.filter(
                organization=org,
                sold_by=target_user,
                sale_date__date__gte=start_date,
                sale_date__date__lte=end_date,
            ),
            request,
        )
        # ⚠ CRÉDIT COMPRIS, comme « Ma journée » (`ma_journee.py`) : une vente à
        # crédit est une vente faite ce jour-là, et l'exclure faisait dire à
        # deux écrans deux chiffres pour la même personne et le même jour.
        completed_sales = sales.exclude(status__in=['draft', 'cancelled'])
        sales_agg = completed_sales.aggregate(
            count=Count('id'),
            total=primary_sum('total'),
        )

        # Ventilation par méthode de paiement
        # L'ENCAISSÉ est celui de la personne qui a REÇU l'argent, à l'heure du
        # règlement, hors cagnotte et avance : la règle de « Ma journée »,
        # écrite une fois dans `ma_journee.paiements_encaisses`.
        from .ma_journee import MOYENS_HORS_ENCAISSE, paiements_encaisses

        wid_voulu, _uid_voulu = self._perimetre_voulu(request)
        payments = paiements_encaisses(
            request, get_membership_for_request(request),
            Payment.objects.filter(
                organization=org,
                status='completed',
                paid_at__date__gte=start_date,
                paid_at__date__lte=end_date,
            ).exclude(payment_method__method_type__in=MOYENS_HORS_ENCAISSE),
            entrepot=wid_voulu, auteur=str(target_user.id),
        ).select_related('payment_method', 'sale')
        by_method = {}
        for p in payments:
            name = p.payment_method.name if p.payment_method else 'Autre'
            # `Payment.amount` est déjà dans la devise de la VENTE : c'est donc
            # le taux de celle-ci qui ramène en principale, pas le sien, qui
            # convertit le billet reçu vers la facture. Sans `select_related`
            # sur la vente, cette ligne ferait une requête par règlement.
            taux = (p.sale.exchange_rate if p.sale_id else None) or Decimal('1')
            by_method[name] = by_method.get(name, Decimal('0')) + p.amount * taux

        # --- Dépenses créées par l'utilisateur ---
        expenses = self._scope_expenses(
            Expense.objects.filter(
                organization=org,
                created_by=target_user,
                expense_date__gte=start_date,
                expense_date__lte=end_date,
            ),
            request,
        )
        # Converti en devise principale : une dépense peut être en USD dans une
        # org CDF, on ne somme jamais des montants bruts de devises différentes.
        expenses_agg = expenses.aggregate(
            count=Count('id'),
            total=primary_sum('amount'),
        )

        # --- Mouvements de caisse créés par l'utilisateur ---
        movements = self._scope_cash_movements(
            CashMovement.objects.filter(
                organization=org,
                created_by=target_user,
                is_cancelled=False,
                movement_date__date__gte=start_date,
                movement_date__date__lte=end_date,
            ),
            request,
        )
        cash_in = movements.filter(direction='in').aggregate(
            total=primary_sum('amount'))['total']
        cash_out = movements.filter(direction='out').aggregate(
            total=primary_sum('amount'))['total']

        # --- Ventilation temporelle des ventes (heure ou jour) ---
        trunc = TruncHour('sale_date') if group_by == 'hour' else TruncDate('sale_date')
        breakdown_qs = (
            completed_sales.annotate(bucket=trunc)
            .values('bucket')
            .annotate(
                count=Count('id'),
                total=primary_sum('total'),
            )
            .order_by('bucket')
        )
        fmt = '%Y-%m-%d %H:00' if group_by == 'hour' else '%Y-%m-%d'
        breakdown = [
            {
                'bucket': row['bucket'].strftime(fmt) if row['bucket'] else '',
                'count': row['count'],
                'total': (row['total'] or Decimal('0')).quantize(Decimal('0.01')),
            }
            for row in breakdown_qs
        ]

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ CET ENDPOINT N'A PAS DE SERIALIZER : IL QUANTIFIE LUI-MÊME.      │
        # │                                                                  │
        # │ Un montant converti est le produit d'une somme par un taux à      │
        # │ douze décimales, et il sortait ici tel quel : la dépense d'un     │
        # │ vendeur s'affichait « 1.5217391315 ». Ses voisins passent par un  │
        # │ serializer qui arrondit ; celui-ci rend un dictionnaire nu.       │
        # └──────────────────────────────────────────────────────────────────┘
        def sou(montant):
            return (montant or Decimal('0')).quantize(Decimal('0.01'))

        return {
            'user': {
                'id': str(target_user.id),
                'name': f"{target_user.first_name} {target_user.last_name}".strip() or target_user.email,
                'email': target_user.email,
                'role': membership.role,
            },
            'period': {
                'start': start_date.strftime('%Y-%m-%d'),
                'end': end_date.strftime('%Y-%m-%d'),
                'group_by': group_by,
            },
            'sales': {
                'count': sales_agg['count'],
                'total': sou(sales_agg['total']),
                'by_payment_method': [
                    {'method': k, 'total': sou(v)} for k, v in by_method.items()
                ],
            },
            'expenses': {
                'count': expenses_agg['count'],
                'total': sou(expenses_agg['total']),
            },
            'cash': {
                'cash_in': sou(cash_in),
                'cash_out': sou(cash_out),
                'net': sou(cash_in - cash_out),
            },
            'breakdown': breakdown,
        }

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        """
        Exporte un onglet de « Rapports & Statistiques », en PDF, classeur ou CSV.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ LE PÉRIMÈTRE ENTIER, JAMAIS LA PAGE AFFICHÉE.                        │
        │                                                                      │
        │ Les deux surfaces fabriquaient leur document à partir des vingt       │
        │ lignes chargées, sous un en-tête qui annonçait le total. Ici les      │
        │ constructeurs de lignes sont appelés SANS pagination.                 │
        └──────────────────────────────────────────────────────────────────────┘

        Ni `ExportableListMixin` ni `filter_queryset` : ce ViewSet n'a pas de
        queryset unique, et un onglet croise jusqu'à trois rubriques. Le
        périmètre vient donc des mêmes `_scope_*` que les actions paginées.
        """
        from .exports import EXPORT_BASENAMES, build_tab_spec

        fmt = self.get_export_format(request)
        tab = (request.query_params.get('tab') or 'overview').strip()

        # Le refus se fait ICI et non dans le constructeur, pour porter le même
        # littéral et la même FORME que l'action paginée : `ValidationError`
        # rendrait une liste là où l'action rend une chaîne, et le back-office
        # branche son message de champ sur cette forme.
        if tab == 'user-activity' and not request.query_params.get('user'):
            return Response(
                {'user': USER_ACTIVITY_REQUIS},
                status=status.HTTP_400_BAD_REQUEST,
            )

        spec = build_tab_spec(self, request, tab)
        return self.render_export(spec, EXPORT_BASENAMES.get(tab, 'rapport'), fmt)

    @action(detail=False, methods=['get'])
    def user_activity(self, request):
        """Rapport d'activité d'un utilisateur sur une période (avec heures).

        Params : ``user`` (id, requis), ``date_from``/``date_to`` ou ``period``,
        ``group_by=hour|day`` (défaut ``day``). Réservé à ``reports.view``
        (owner + gérant) ; les données restent scopées au périmètre du
        demandeur (un gérant ne voit que l'activité dans ses entrepôts).
        """
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        group_by = request.query_params.get('group_by', 'day')

        target_id = request.query_params.get('user')
        if not target_id:
            return Response(
                {'user': USER_ACTIVITY_REQUIS},
                status=status.HTTP_400_BAD_REQUEST,
            )
        membership = self._resolve_activity_member(org, target_id)
        if not membership:
            return Response(
                {'user': USER_ACTIVITY_INCONNU},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(self._user_activity_data(
            request, org, membership, start_date, end_date, group_by
        ))

    @action(detail=False, methods=['get'], url_path='my-activity')
    def my_activity(self, request):
        """Ma propre activité sur la période : ce que J'AI vendu, encaissé, dépensé.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ UNE ACTION À PART, ET SURTOUT PAS `user_activity` ASSOUPLIE.         │
        │                                                                      │
        │ Les huit onglets de Rapports sont gardés par `reports.view`, accordé │
        │ au seul propriétaire et au gérant : un caissier qui ouvre la rubrique │
        │ reçoit 403. Il n'avait donc AUCUNE lecture de sa propre journée, ce   │
        │ qui est la contrepartie du cloisonnement - on ne lui retire pas la    │
        │ lecture de son périmètre en lui retirant celle des autres.            │
        │                                                                      │
        │ Relâcher `user_activity` quand la cible est le demandeur aurait mêlé  │
        │ deux droits dans une seule action : son refus 404 et son message de   │
        │ champ sont un contrat publié, que les deux clients retraduisent. Une  │
        │ action distincte ne touche à rien, et elle N'ACCEPTE AUCUN `user` -   │
        │ le périmètre n'est donc pas une règle à tenir, c'est la forme de      │
        │ l'endpoint.                                                          │
        └──────────────────────────────────────────────────────────────────────┘

        Params : ``date_from``/``date_to`` ou ``period``, ``group_by=hour|day``
        (défaut ``day``). Gardée par ``dashboard.view``, que les quatre rôles
        portent. Le corps est celui de ``user_activity`` : deux lectures de la
        même journée ne doivent pas pouvoir donner deux chiffres.
        """
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        group_by = request.query_params.get('group_by', 'day')

        membership = get_membership_for_request(request)
        if membership is None:
            # `IsTenantMember` l'a déjà exigée ; si elle manque ici, c'est que
            # l'en-tête d'organisation n'a pas été posé. On le DIT plutôt que de
            # lever une erreur de programmation.
            return Response(
                {'detail': "L'en-tête X-Organization-ID est requis."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE FILTRE VOLONTAIRE EST NEUTRALISÉ, ET C'EST CE QUI REND LA     │
        # │ PROMESSE STRUCTURELLE.                                           │
        # │                                                                  │
        # │ Sans cela, le contrat serait incohérent : un `?user=` portant SON │
        # │ propre identifiant passerait la validation et n'aurait aucun      │
        # │ effet, pendant que celui d'un collègue ferait lever 400. Le même  │
        # │ paramètre serait donc tantôt toléré tantôt refusé, sur un endpoint │
        # │ dont la docstring dit n'accepter aucune cible.                    │
        # │                                                                  │
        # │ Et ce dépôt a déjà payé un paramètre qui voyage là où il n'a rien │
        # │ à faire : `?user=` partait sur les quatre appels de l'onglet      │
        # │ Ventes, où personne ne le lit - « un paramètre qui voyage là où   │
        # │ il n'a rien à faire finit par être lu ».                          │
        # │                                                                  │
        # │ On pré-pose le MÉMO de `_perimetre_voulu` plutôt que d'ajouter un │
        # │ mécanisme : le périmètre du RÔLE, lui, reste entier - il est      │
        # │ appliqué avant `_vouloir` dans chaque `_scope_*`.                 │
        # └──────────────────────────────────────────────────────────────────┘
        request._reports_perimetre_voulu = (None, None)

        return Response(self._user_activity_data(
            request, org, membership, start_date, end_date, group_by
        ))

    def _portee_de_la_journee(self, request):
        """La portée de « Ma journée », posée comme filtre volontaire."""
        from .ma_journee import poser_la_portee, portee_de_la_requete

        membership = get_membership_for_request(request)
        if membership is None:
            raise DRFValidationError(
                {'detail': "L'en-tête X-Organization-ID est requis."}
            )
        portee = portee_de_la_requete(request, membership)
        poser_la_portee(request, portee)
        return membership, portee

    @action(detail=False, methods=['get'], url_path='my-day')
    def my_day(self, request):
        """« Ma journée » : ce que la journée a produit, dans la portée choisie.

        Toujours AUJOURD'HUI, au jour du marchand : aucun paramètre de période.
        Params de portée : ``warehouse``, ``all_warehouses``, ``user``,
        ``all_users`` (voir `ma_journee.py`). Sans paramètre : mes opérations.
        """
        from .ma_journee import donnees_de_la_journee

        membership, portee = self._portee_de_la_journee(request)
        return Response(donnees_de_la_journee(
            self, request, self.get_organization(), membership, portee,
        ))

    @action(detail=False, methods=['get'], url_path='my-day-export')
    def my_day_export(self, request):
        """Le rapport de la journée, en PDF, classeur ou CSV.

        La même portée et les mêmes chiffres que `my-day` : le document couvre
        exactement l'écran qui l'a demandé.
        """
        from .ma_journee import build_day_spec, donnees_de_la_journee

        fmt = self.get_export_format(request)
        membership, portee = self._portee_de_la_journee(request)
        org = self.get_organization()
        data = donnees_de_la_journee(self, request, org, membership, portee)
        spec = build_day_spec(self, request, org, data, portee)
        return self.render_export(spec, 'rapport_de_la_journee', fmt)

    @action(detail=False, methods=['get'], url_path='by-warehouse')
    def by_warehouse(self, request):
        """Rapport financier VENTILÉ par entrepôt, caisse comprise.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ LE FILTRE EXISTAIT, LA VENTILATION NON.                             │
        │                                                                      │
        │ Les huit onglets se FILTRENT par entrepôt depuis le lot de           │
        │ septembre, donc un gérant peut lire un dépôt à la fois. Mais aucune  │
        │ action ne rendait une ligne PAR dépôt : comparer deux boutiques      │
        │ demandait de changer le filtre, de relever les chiffres à la main,   │
        │ et de les additionner soi-même - c'est-à-dire de refaire dehors ce   │
        │ que le serveur sait faire, avec le risque d'additionner deux devises.│
        └──────────────────────────────────────────────────────────────────────┘

        ⚠ LA CAISSE N'A PAS D'ENTREPÔT : ELLE SE DÉRIVE, PAR TROIS CHEMINS.
        `CashMovement` ne porte aucun entrepôt ; il se déduit de sa vente, de sa
        dépense, ou de sa session et du comptoir de celle-ci. Les trois chemins
        et leur ORDRE sont ceux de `filter_cash_movement_queryset` : un
        quatrième jeu de règles ferait un quatrième solde.

        ⚠ UN MOUVEMENT RATTACHÉ À RIEN N'ENTRE DANS AUCUNE LIGNE, et c'est
        voulu : un apport sans tiroir est une opération d'ÉTABLISSEMENT, comme
        un loyer. L'imputer à un dépôt gonflerait celui-là ; l'imputer à tous
        ferait que la somme des lignes dépasse le total. Il est donc compté
        dans le TOTAL seulement, et l'écart se lit.

        ⚠ UN LECTEUR BORNÉ NE COMPTE QUE CE QUI DÉRIVE DANS SES ENTREPÔTS, charges
        et caisse. Le périmètre de caisse est un OU des trois chemins : une
        dépense de A payée au tiroir de B le passe pour un gérant de B, mais elle
        dérive en A. Sans la borne, elle entrait dans son total et ressortait sous
        « Sans entrepôt ». Seul un lecteur non borné a donc un écart, et il ne
        porte que l'établissement.

        Tout est en devise PRINCIPALE, au taux FIGÉ sur chaque pièce : un
        rapport dont les chiffres d'hier bougent avec le cours n'est pas
        relisable. C'est la convention de tout `apps/reports/`.

        Params : ``date_from``/``date_to`` ou ``period``. Gardé par
        ``reports.view``, et borné au périmètre du lecteur - un gérant ne voit
        que ses dépôts, le propriétaire les voit tous.
        """
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        lignes, total = self._warehouse_report_rows(request, org, start_date, end_date)
        return Response({
            'currency': CurrencyService.primary_code(org),
            'period': {
                'start': start_date.strftime('%Y-%m-%d'),
                'end': end_date.strftime('%Y-%m-%d'),
            },
            'warehouses': lignes,
            'total': total,
        })

    def _warehouse_report_rows(self, request, org, start_date, end_date):
        """
        Les lignes du rapport par entrepôt, et leur total.

        ⚠ L'ACTION ET L'EXPORT APPELLENT CETTE MÊME MÉTHODE. C'est la règle du
        registre d'exports : deux constructeurs feraient deux rapports, et le
        document finirait par annoncer autre chose que l'écran qui l'a
        déclenché - ce que ce dépôt a déjà payé sur les huit onglets.
        """

        wh_ids = self._accessible_warehouse_ids(request)
        depots = Warehouse.objects.filter(organization=org, is_deleted=False)
        if wh_ids is not None:
            depots = depots.filter(id__in=wh_ids)
        depots = list(depots.order_by('name').values('id', 'name', 'code'))

        # --- Ventes, par entrepôt ---------------------------------------------
        # « Ventes » reste le FACTURÉ TTC : c'est ce que le marchand compare à
        # son tiroir. Le bénéfice, lui, part du CA HORS TAXE (module `benefice`).
        ventes = self._ventes_du_benefice(request, org, start_date, end_date)
        par_vente = {
            r['warehouse_id']: r
            for r in ventes.order_by().values('warehouse_id').annotate(
                n=Count('id'), total=primary_sum('total'),
                ca_ht=Coalesce(Sum(benefice.ca_ht_de_vente_expr()), Decimal('0'),
                               output_field=DecimalField(max_digits=24, decimal_places=6)),
            )
        }
        par_cout = {
            r['sale__warehouse_id']: r['cout']
            for r in SaleItem.objects.filter(sale__in=ventes.order_by().values('id'))
            .order_by().values('sale__warehouse_id').annotate(
                cout=Coalesce(Sum(benefice.cout_de_ligne_expr()), Decimal('0'),
                              output_field=DecimalField(max_digits=24, decimal_places=6)),
            )
        }
        retours = benefice.detail_des_retours(
            self._retours_du_benefice(request, org, start_date, end_date)
        )

        # --- Charges, par entrepôt DÉRIVÉ -------------------------------------
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE « RÉSULTAT » RETIRAIT TOUTE DÉPENSE, BROUILLON COMPRIS.        │
        # │                                                                  │
        # │ Il valait ventes TTC moins TOUTES les dépenses de la période,    │
        # │ sans filtre de statut et sans le coût des articles vendus : une  │
        # │ dépense à peine saisie, rejetée ou annulée le faisait baisser.   │
        # │ C'est ce que les marchands ont vu. Il vaut désormais le bénéfice │
        # │ NET : brut moins les CHARGES payées (sorties de caisse de nature │
        # │ « charge »), par l'entrepôt dérivé.                              │
        # └──────────────────────────────────────────────────────────────────┘
        motif = self._net_indisponible(request)
        charges_de = {} if motif else benefice.charges_par_entrepot(
            self._sorties_du_benefice(request, org, start_date, end_date)
        )

        # --- Caisse, par entrepôt DÉRIVÉ --------------------------------------
        mouvements = self._scope_cash_movements(
            CashMovement.objects.filter(
                organization=org,
                is_cancelled=False,
                movement_date__date__gte=start_date,
                movement_date__date__lte=end_date,
            ),
            request,
        ).annotate(depot=benefice.depot_derive_expr())
        # Même borne que les charges : les colonnes Caisse retombent sur la somme
        # des lignes, et « Sans entrepôt » ne porte que l'établissement.
        if wh_ids is not None:
            mouvements = mouvements.filter(depot__in=wh_ids)
        par_caisse = {}
        for r in mouvements.values('depot', 'direction').annotate(
            total=primary_sum('amount')
        ):
            c = par_caisse.setdefault(r['depot'], {'in': Decimal('0'), 'out': Decimal('0')})
            c[r['direction']] = c.get(r['direction'], Decimal('0')) + (r['total'] or Decimal('0'))

        # --- Valeur du stock, par entrepôt ------------------------------------
        # Règle unique : `avg_cost` sinon `product.cost_price`. La recopier
        # ferait sortir le même stock à deux valeurs selon l'écran.
        # ⚠ LE PÉRIMÈTRE AUSSI ICI, ET SON ABSENCE ÉTAIT UNE FUITE. MESURÉE.
        #
        # Les lignes par dépôt ne lisent que leur propre clé, donc elles
        # étaient justes ; mais le TOTAL somme ce dictionnaire. Sans borne, un
        # gérant d'un seul dépôt lisait 3 182 000 pour un dépôt qui en porte
        # 2 706 000, et un gérant SANS entrepôt lisait la valeur du stock de
        # tout l'établissement - sur un rapport dont le métier est justement de
        # ne montrer que son périmètre.
        stocks_vus = Stock.objects.filter(organization=org)
        if wh_ids is not None:
            # `[]` compris : un membre sans affectation ne voit aucun stock, et
            # `__in=[]` le rend sans qu'on ait à écrire la branche.
            stocks_vus = stocks_vus.filter(warehouse_id__in=wh_ids)
        par_stock = {
            r['warehouse_id']: r['v'] or Decimal('0')
            for r in stocks_vus
            .values('warehouse_id')
            .annotate(v=Sum(Stock.total_value_expression()))
        }

        sou = benefice.sou

        def brut_de(ca_ht, cout, retour):
            return sou(ca_ht) - sou(cout) - retour.get('ca_ht', Decimal('0')) + retour.get('cout_remis', Decimal('0'))

        lignes = []
        for d in depots:
            wid = d['id']
            v = par_vente.get(wid, {})
            c = par_caisse.get(wid, {})
            entrees = c.get('in', Decimal('0'))
            sorties = c.get('out', Decimal('0'))
            gross = brut_de(v.get('ca_ht'), par_cout.get(wid), retours.par_entrepot.get(wid, {}))
            ch_total, ch_nombre = charges_de.get(wid, (Decimal('0'), 0))
            net = None if motif else gross - ch_total
            lignes.append({
                'warehouse_id': str(wid),
                'warehouse_name': d['name'],
                'warehouse_code': d['code'],
                'sales_count': v.get('n', 0),
                'sales_total': sou(v.get('total')),
                'gross_profit': gross,
                'charges_count': None if motif else ch_nombre,
                'charges_total': None if motif else ch_total,
                # Les noms d'origine, pour les terminaux en service : ils les
                # affichent sous « Dépenses » et « Résultat ». Ils valent
                # désormais les CHARGES payées et le bénéfice NET.
                'expenses_count': None if motif else ch_nombre,
                'expenses_total': None if motif else ch_total,
                'cash_in': sou(entrees),
                'cash_out': sou(sorties),
                'cash_net': sou(entrees - sorties),
                'stock_value': sou(par_stock.get(wid)),
                'net_profit': net,
                'result': net,
            })

        # Le TOTAL porte aussi ce qui n'est rattaché à aucun dépôt : ventes
        # anciennes sans entrepôt, charges d'établissement (loyer, salaires),
        # apports sans tiroir. La somme des lignes est donc inférieure au total,
        # et c'est cet écart qui dit qu'il existe des opérations d'établissement.
        chiffres = benefice.chiffres_des_ventes(ventes)
        total_ventes = ventes.aggregate(n=Count('id'), total=primary_sum('total'))
        gross_total = benefice.brut(chiffres, retours)['brut']
        ch_total = sum((t for t, _ in charges_de.values()), Decimal('0'))
        ch_nombre = sum((n for _, n in charges_de.values()), 0)
        net_total = None if motif else gross_total - ch_total
        total_caisse = {
            r['direction']: r['total'] or Decimal('0')
            for r in mouvements.values('direction').annotate(total=primary_sum('amount'))
        }
        t_in = total_caisse.get('in', Decimal('0'))
        t_out = total_caisse.get('out', Decimal('0'))

        return lignes, {
            'sales_count': total_ventes['n'],
            'sales_total': sou(total_ventes['total']),
            'gross_profit': gross_total,
            'charges_count': None if motif else ch_nombre,
            'charges_total': None if motif else ch_total,
            'expenses_count': None if motif else ch_nombre,
            'expenses_total': None if motif else ch_total,
            'cash_in': sou(t_in),
            'cash_out': sou(t_out),
            'cash_net': sou(t_in - t_out),
            'stock_value': sou(sum(par_stock.values(), Decimal('0'))),
            'net_profit': net_total,
            'result': net_total,
            'net_profit_unavailable_reason': motif,
        }

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Résumé global pour le dashboard principal"""
        org = self.get_organization()
        start_date, end_date, prev_start, prev_end = self._parse_date_range(request)
        
        sales_stats = self._get_sales_stats(org, start_date, end_date, prev_start, prev_end, request=request)
        stock_stats = self._get_stock_stats(org, request=request)
        cashbook_stats = self._get_cashbook_stats(org, start_date, end_date, request=request)
        customer_stats = self._get_customer_stats(org, start_date, end_date)
        
        data = {
            'sales': sales_stats,
            'stock': stock_stats,
            'cashbook': cashbook_stats,
            'customers': customer_stats,
        }
        
        serializer = DashboardSummarySerializer(data)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def sales(self, request):
        """Statistiques détaillées des ventes"""
        org = self.get_organization()
        start_date, end_date, prev_start, prev_end = self._parse_date_range(request)
        
        stats = self._get_sales_stats(org, start_date, end_date, prev_start, prev_end, request=request)
        serializer = SalesStatsSerializer(stats)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def sales_by_period(self, request):
        """Ventes groupées par période (jour/semaine/mois) avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        group_by = request.query_params.get('group_by', 'day')
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))
        
        sales = self._scope_sales(
            Sale.objects.filter(
                organization=org,
                sale_date__date__gte=start_date,
                sale_date__date__lte=end_date,
                status__in=benefice.STATUTS_VENDUS
            ),
            request,
        )
        
        if group_by == 'week':
            trunc_func = TruncWeek('sale_date')
        elif group_by == 'month':
            trunc_func = TruncMonth('sale_date')
        else:
            trunc_func = TruncDate('sale_date')
        
        data = sales.annotate(
            period=trunc_func
        ).values('period').annotate(
            total=primary_sum('total'),
            count=Count('id')
        ).order_by('period')
        
        all_data = list(data)
        total_count = len(all_data)
        
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        paginated_data = all_data[start_idx:end_idx]
        
        result = [
            {
                'period': item['period'].strftime('%Y-%m-%d') if item['period'] else '',
                'total': item['total'],
                'count': item['count']
            }
            for item in paginated_data
        ]
        
        serializer = SalesByPeriodSerializer(result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    @action(detail=False, methods=['get'])
    def sales_by_category(self, request):
        """Ventes par catégorie de produit avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))
        
        items = self._scope_sale_items(
            SaleItem.objects.filter(
                sale__organization=org,
                sale__sale_date__date__gte=start_date,
                sale__sale_date__date__lte=end_date,
                sale__status__in=benefice.STATUTS_VENDUS
            ),
            request,
        ).select_related('product__category')
        
        data = items.values(
            'product__category__id',
            'product__category__name'
        ).annotate(
            # Le taux de la LIGNE : `SaleItem.total` est libellé dans
            # `price_currency`, pas forcément dans la devise de la vente.
            total_revenue=primary_sum('total', rate=benefice.taux_de_ligne_expr()),
            quantity_sold=Coalesce(Sum('quantity'), Decimal('0'), output_field=DecimalField())
        ).order_by('-total_revenue')
        
        # Calculer le total pour les pourcentages
        all_data = list(data)
        total_revenue = sum(item['total_revenue'] for item in all_data)
        total_count = len(all_data)
        
        # Pagination
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        paginated_data = all_data[start_idx:end_idx]
        
        result = [
            {
                'category_id': item['product__category__id'],
                'category_name': item['product__category__name'] or 'Sans catégorie',
                'total_revenue': item['total_revenue'],
                'quantity_sold': item['quantity_sold'],
                'percentage': round((item['total_revenue'] / total_revenue * 100) if total_revenue > 0 else 0, 2)
            }
            for item in paginated_data
        ]
        
        serializer = SalesByCategorySerializer(result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    @action(detail=False, methods=['get'])
    def sales_by_payment_method(self, request):
        """Ventes par méthode de paiement avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))
        
        payments = self._scope_payments(
            Payment.objects.filter(
                sale__organization=org,
                paid_at__date__gte=start_date,
                paid_at__date__lte=end_date
            ),
            request,
        ).select_related('payment_method')
        
        data = payments.values(
            'payment_method__id',
            'payment_method__name'
        ).annotate(
            total=primary_sum('amount', rate='sale__exchange_rate'),
            count=Count('id')
        ).order_by('-total')
        
        all_data = list(data)
        total_amount = sum(item['total'] for item in all_data)
        total_count = len(all_data)
        
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        paginated_data = all_data[start_idx:end_idx]
        
        result = [
            {
                'payment_method': str(item['payment_method__id']) if item['payment_method__id'] else 'unknown',
                'payment_method_name': item['payment_method__name'] or 'Inconnu',
                'total': item['total'],
                'count': item['count'],
                'percentage': round((item['total'] / total_amount * 100) if total_amount > 0 else 0, 2)
            }
            for item in paginated_data
        ]
        
        serializer = SalesByPaymentMethodSerializer(result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    @staticmethod
    def _top_product_row(item):
        """
        Traduit une ligne agrégée de ventes en quantité lisible.

        L'agrégation travaille sur ``values()`` : il n'y a donc pas de ``Product``
        sous la main. On en reconstitue le strict nécessaire, un objet léger dont
        ``PackagingService`` ne lit que ``selling_mode``, ``units_per_package``
        et le nom des deux unités.
        """
        packages = Decimal(item.get('packages_sold') or 0)
        packaged_units = Decimal(item.get('packaged_units') or 0)
        quantity = Decimal(item['quantity_sold'] or 0)

        stand_in = PackagingProfile.from_values(item)
        factor = PackagingService.factor(stand_in)

        if factor is None or packages <= 0:
            display = PackagingService.format_quantity(stand_in, quantity)
            packages_out = None if factor is None else Decimal('0')
            loose_out = None if factor is None else quantity
        else:
            # Le vrac ne peut pas être négatif : une ligne dont la part
            # conditionnée dépasse le total signale un facteur modifié après
            # coup, on retombe alors sur la lecture au total.
            loose_out = max(Decimal('0'), quantity - packaged_units)
            display = PackagingService.format_split(stand_in, packages, loose_out)
            packages_out = packages

        return {
            'product_id': item['product__id'],
            'product_name': item['product__name'],
            'product_sku': item['product__sku'],
            'quantity_sold': quantity,
            'quantity_display': display,
            'packages_sold': packages_out,
            'loose_sold': loose_out,
            'packaging_factor': factor,
            'total_revenue': item['total_revenue'],
        }

    def _top_products_values(self, request, org, start_date, end_date):
        """
        Ventes agrégées par produit, ordonnées, SANS pagination.

        ⚠ NE PAS RÉÉCRIRE CE `values()` AILLEURS. `PackagingProfile.from_values`
        y lit `product__selling_mode`, `product__units_per_package` et le nom
        des deux unités ; une clé oubliée rend `factor=None` en SILENCE, et
        toutes les quantités retombent en nombres nus (« 72 » au lieu de
        « 5 casiers + 12 bouteilles »), sans la moindre erreur.
        """
        items = self._scope_sale_items(
            SaleItem.objects.filter(
                sale__organization=org,
                sale__sale_date__date__gte=start_date,
                sale__sale_date__date__lte=end_date,
                sale__status__in=benefice.STATUTS_VENDUS
            ),
            request,
        ).select_related('product')
        
        # `packages_sold` additionne les contenants réellement facturés et
        # `packaged_units` ce qu'ils pèsent en unités de détail : la part vraiment
        # vendue à la pièce est le reste. Redécouper `quantity_sold` au facteur
        # d'aujourd'hui donnerait « 10 casiers » là où le marchand a vendu
        # 5 casiers et 120 bouteilles, et le facteur a pu changer depuis.
        data = items.values(
            'product__id',
            'product__name',
            'product__sku',
            'product__selling_mode',
            'product__units_per_package',
            'product__unit__name',
            'product__packaging_unit__name',
        ).annotate(
            quantity_sold=Coalesce(Sum('quantity'), Decimal('0'), output_field=DecimalField()),
            packages_sold=Coalesce(
                Sum('package_quantity'), Decimal('0'), output_field=DecimalField()
            ),
            packaged_units=Coalesce(
                Sum(F('package_quantity') * F('packaging_factor')),
                Decimal('0'), output_field=DecimalField(),
            ),
            # Le taux de la LIGNE : `SaleItem.total` est libellé dans
            # `price_currency`, pas forcément dans la devise de la vente.
            total_revenue=primary_sum('total', rate=benefice.taux_de_ligne_expr())
        ).order_by('-quantity_sold')

        return data

    @action(detail=False, methods=['get'])
    def top_products(self, request):
        """Top produits les plus vendus avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))

        data = self._top_products_values(request, org, start_date, end_date)
        total_count = data.count()
        start_idx = (page - 1) * page_size
        result = [
            self._top_product_row(item)
            for item in data[start_idx:start_idx + page_size]
        ]

        serializer = TopProductSerializer(result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    def _top_customer_rows(self, request, org, start_date, end_date):
        """Meilleurs clients, ordonnés, sur le PÉRIMÈTRE ENTIER."""
        sales = self._scope_sales(
            Sale.objects.filter(
                organization=org,
                sale_date__date__gte=start_date,
                sale_date__date__lte=end_date,
                status__in=benefice.STATUTS_VENDUS,
                customer__isnull=False
            ),
            request,
        ).select_related('customer')
        
        # Converti en devise principale : un `Sum('total')` brut classait un
        # client à 50 USD derrière un client à 40 000 CDF en comparant des
        # nombres nus. `current_balance` est déjà exprimé en principale.
        from apps.cashbook.services import primary_sum

        data = sales.values(
            'customer__id',
            'customer__name',
            'customer__current_balance'
        ).annotate(
            total_purchases=primary_sum('total'),
            order_count=Count('id')
        ).order_by('-total_purchases')
        
        return [
            {
                'customer_id': item['customer__id'],
                'customer_name': item['customer__name'],
                'total_purchases': item['total_purchases'],
                'order_count': item['order_count'],
                'current_balance': item['customer__current_balance'] or Decimal('0')
            }
            for item in data
        ]

    @action(detail=False, methods=['get'])
    def top_customers(self, request):
        """Meilleurs clients avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))

        rows = self._top_customer_rows(request, org, start_date, end_date)
        total_count = len(rows)
        start_idx = (page - 1) * page_size
        result = rows[start_idx:start_idx + page_size]

        serializer = TopCustomerSerializer(result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    @action(detail=False, methods=['get'])
    def stock(self, request):
        """Statistiques du stock"""
        org = self.get_organization()
        stats = self._get_stock_stats(org, request=request)
        serializer = StockStatsSerializer(stats)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def cashbook(self, request):
        """Statistiques de la caisse"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        stats = self._get_cashbook_stats(org, start_date, end_date, request=request)
        serializer = CashbookStatsSerializer(stats)
        return Response(serializer.data)
    
    def _cash_flow_rows(self, request, org, start_date, end_date, group_by):
        """
        Flux de trésorerie par période, sur le PÉRIMÈTRE ENTIER.

        Extraite de l'action pour que l'export la rejoue sans pagination : un
        fichier qui ne porterait que les vingt lignes affichées mentirait sur
        son propre contenu, sous un en-tête qui annonce le total.
        """
        # Un mouvement ANNULÉ n'a pas bougé le tiroir : le compter dans un flux
        # le ferait sortir deux fois, une fois au départ et une fois à sa
        # contrepassation. Le solde du même rapport, lui, l'écartait déjà.
        movements = self._scope_cash_movements(
            CashMovement.objects.filter(
                organization=org,
                is_cancelled=False,
                movement_date__date__gte=start_date,
                movement_date__date__lte=end_date
            ),
            request,
        )

        if group_by == 'week':
            trunc_func = TruncWeek('movement_date')
        elif group_by == 'month':
            trunc_func = TruncMonth('movement_date')
        else:
            trunc_func = TruncDate('movement_date')

        # Montants convertis en devise principale : un flux de trésorerie est un
        # chiffre comptable unique, il ne peut pas mélanger USD et CDF bruts.
        data = movements.annotate(
            period=trunc_func
        ).values('period').annotate(
            income=primary_sum('amount', filter=Q(direction='in')),
            expenses=primary_sum('amount', filter=Q(direction='out')),
        ).order_by('period')

        return [
            {
                'period': item['period'].strftime('%Y-%m-%d') if item['period'] else '',
                'income': item['income'],
                'expenses': item['expenses'],
                'net': item['income'] - item['expenses']
            }
            for item in data
        ]

    @action(detail=False, methods=['get'])
    def cash_flow(self, request):
        """Flux de trésorerie par période avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        group_by = request.query_params.get('group_by', 'day')
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))

        rows = self._cash_flow_rows(request, org, start_date, end_date, group_by)
        total_count = len(rows)

        start_idx = (page - 1) * page_size
        result = rows[start_idx:start_idx + page_size]

        serializer = CashFlowByPeriodSerializer(result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    @action(detail=False, methods=['get'])
    def customers(self, request):
        """Statistiques des clients"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        stats = self._get_customer_stats(org, start_date, end_date)
        serializer = CustomerStatsSerializer(stats)
        return Response(serializer.data)

    def _receivables_data(self, request, org):
        """
        Balance âgée des créances clients, ventilée par devise.

        Le seul chiffre existant jusqu'ici (`total_receivables`) était la somme
        des `current_balance`, un agrégat converti en devise principale : utile
        pour un total, muet sur l'ancienneté et sur la devise réellement due.
        Un marchand qui doit relancer a besoin de savoir QUI est en retard, de
        COMBIEN et DEPUIS QUAND.

        Tranches calculées depuis `due_date`, avec repli sur `sale_date` quand
        aucune échéance n'a été fixée : une facture sans échéance vieillit
        quand même. Les montants ne sont jamais additionnés entre devises ;
        `total_primary` fournit à part la conversion en devise principale.
        """
        from apps.cashbook.services import primary_sum

        today = timezone.localdate()

        open_invoices = self._scope_sales(
            Sale.objects.filter(
                organization=org,
                status__in=[Sale.Status.PENDING, Sale.Status.PARTIALLY_PAID],
                amount_due__gt=0,
                customer__isnull=False,
            ),
            request,
        ).select_related('customer')

        # Ancienneté : échéance si elle existe, sinon date de vente.
        reference_date = Coalesce('due_date', Cast('sale_date', DateField()))
        open_invoices = open_invoices.annotate(aging_date=reference_date)

        buckets = [
            ('current', None, 0),
            ('d1_30', 1, 30),
            ('d31_60', 31, 60),
            ('d61_90', 61, 90),
            ('d90_plus', 91, None),
        ]

        def bucket_for(days_late):
            if days_late <= 0:
                return 'current'
            if days_late <= 30:
                return 'd1_30'
            if days_late <= 60:
                return 'd31_60'
            if days_late <= 90:
                return 'd61_90'
            return 'd90_plus'

        by_currency = {}
        by_customer = {}

        for sale in open_invoices:
            days_late = (today - sale.aging_date).days
            slot = bucket_for(days_late)

            row = by_currency.setdefault(
                sale.currency,
                {'currency': sale.currency, 'total': Decimal('0.00'),
                 **{name: Decimal('0.00') for name, _, _ in buckets}},
            )
            row[slot] += sale.amount_due
            row['total'] += sale.amount_due

            key = (sale.customer_id, sale.currency)
            entry = by_customer.setdefault(key, {
                'customer_id': str(sale.customer_id),
                'customer_name': sale.customer.name,
                # Le téléphone vient du SERVEUR : le terminal le joignait dans
                # sa base locale et le back-office ne l'avait pas du tout, si
                # bien que son écran de relance ne portait aucun numéro. On
                # relance au téléphone, pas par la pensée.
                'customer_phone': sale.customer.phone or '',
                'currency': sale.currency,
                'amount_due': Decimal('0.00'),
                'invoice_count': 0,
                'oldest_days': 0,
                'overdue_amount': Decimal('0.00'),
            })
            entry['amount_due'] += sale.amount_due
            entry['invoice_count'] += 1
            entry['oldest_days'] = max(entry['oldest_days'], days_late)
            if days_late > 0:
                entry['overdue_amount'] += sale.amount_due

        total_primary = open_invoices.aggregate(
            total=primary_sum('amount_due')
        )['total'] or Decimal('0.00')

        overdue_primary = open_invoices.filter(
            aging_date__lt=today
        ).aggregate(total=primary_sum('amount_due'))['total'] or Decimal('0.00')

        debtors = sorted(
            by_customer.values(), key=lambda e: e['amount_due'], reverse=True,
        )

        return {
            'as_of': str(today),
            'buckets': [name for name, _, _ in buckets],
            'by_currency': sorted(by_currency.values(), key=lambda r: r['currency']),
            'by_customer': debtors,
            'invoice_count': open_invoices.count(),
            'debtor_count': len({cid for cid, _ in by_customer}),
            # Seuls chiffres convertis, et clairement nommés comme tels.
            'total_primary': total_primary,
            'overdue_primary': overdue_primary,
            'primary_currency': CurrencyService.primary_code(org),
        }

    @action(detail=False, methods=['get'])
    def receivables(self, request):
        """Balance âgée des créances clients, ventilée par devise."""
        return Response(self._receivables_data(request, self.get_organization()))
    
    # ========================================================================
    # HELPER METHODS
    # ========================================================================
    
    def _get_sales_stats(self, org, start_date, end_date, prev_start, prev_end, request=None):
        """Calcule les statistiques des ventes (filtrées par périmètre warehouse)."""
        sales = Sale.objects.filter(
            organization=org,
            sale_date__date__gte=start_date,
            sale_date__date__lte=end_date
        )
        if request is not None:
            sales = self._scope_sales(sales, request)
        
        completed_sales = sales.filter(status__in=benefice.STATUTS_VENDUS)
        
        total_sales = completed_sales.aggregate(total=primary_sum('total'))['total']
        
        total_orders = completed_sales.count()
        
        avg_order = completed_sales.aggregate(avg=primary_avg('total'))['avg']
        
        total_items = SaleItem.objects.filter(
            sale__in=completed_sales
        ).aggregate(
            total=Coalesce(Sum('quantity'), Decimal('0'), output_field=DecimalField())
        )['total']
        
        # Période précédente
        prev_sales = Sale.objects.filter(
            organization=org,
            sale_date__date__gte=prev_start,
            sale_date__date__lte=prev_end,
            status__in=benefice.STATUTS_VENDUS
        )
        if request is not None:
            prev_sales = self._scope_sales(prev_sales, request)
        
        prev_total = prev_sales.aggregate(total=primary_sum('total'))['total']
        
        prev_orders = prev_sales.count()
        
        # Calcul de la croissance
        sales_growth = None
        if prev_total > 0:
            sales_growth = round(((total_sales - prev_total) / prev_total) * 100, 2)
        
        orders_growth = None
        if prev_orders > 0:
            orders_growth = round(((total_orders - prev_orders) / prev_orders) * 100, 2)
        
        return {
            'total_sales': total_sales,
            'total_orders': total_orders,
            'average_order_value': round(avg_order, 2),
            'total_items_sold': total_items,
            'completed_sales': sales.filter(status='completed').count(),
            'pending_sales': sales.filter(status__in=['pending', 'partially_paid']).count(),
            'cancelled_sales': sales.filter(status='cancelled').count(),
            'sales_growth': sales_growth,
            'orders_growth': orders_growth,
        }
    
    def _get_stock_stats(self, org, request=None):
        """Calcule les statistiques du stock (filtrées par périmètre warehouse)."""
        products = Product.objects.filter(organization=org, is_active=True)
        
        stocks = Stock.objects.filter(
            organization=org,
            product__is_active=True
        )
        if request is not None:
            stocks = self._scope_stocks(stocks, request)
        
        # ``total_products`` doit refléter ce qui est visible : on compte les
        # produits qui ont au moins une position de stock dans le périmètre.
        if request is not None and self._accessible_warehouse_ids(request) is not None:
            scoped_product_ids = stocks.values_list('product_id', flat=True).distinct()
            total_products = products.filter(id__in=scoped_product_ids).count()
        else:
            total_products = products.count()
        
        # Valeur totale du stock, et décomptes de rupture / stock bas.
        #
        # Tout est agrégé en BASE. Ce bloc hydratait auparavant chaque ligne de
        # stock pour sommer en Python : sur une organisation de 5 000 produits
        # répartis sur trois entrepôts, cela fabriquait quinze mille objets à
        # chaque ouverture du rapport, sans cache ni pagination.
        #
        # La valorisation passe par `Stock.unit_cost_expression()`, donc par la
        # règle unique « ``avg_cost`` s'il est renseigné, sinon le prix d'achat
        # catalogue ». Elle valorisait ici au seul ``cost_price`` : le même
        # stock ressortait à une valeur au tableau de bord et à une autre dans
        # ce rapport.
        total_value = Stock.total_value_for(stocks)

        decomptes = stocks.aggregate(
            out_of_stock=Count('id', filter=Q(quantity__lte=0)),
            low_stock=Count(
                'id',
                filter=Q(quantity__gt=0)
                & Q(product__min_stock_level__isnull=False)
                & Q(product__min_stock_level__gt=0)
                & Q(quantity__lte=F('product__min_stock_level')),
            ),
        )
        out_of_stock = decomptes['out_of_stock']
        low_stock = decomptes['low_stock']
        
        # Lots bientôt périmés (fenêtre de L'ÉTABLISSEMENT) et lots périmés qui
        # portent encore une quantité : ceux-là ne se vendent plus.
        from apps.inventory import peremption

        aujourdhui = timezone.localdate()
        batches = StockBatch.objects.filter(organization=org, quantity__gt=0)
        if request is not None:
            batches = self._scope_stock_batches(batches, request)
        compteurs = batches.aggregate(
            bientot=Count('id', filter=peremption.filtre_etat(
                peremption.BIENTOT, aujourdhui=aujourdhui, jours=peremption.fenetre(org),
            )),
            perimes=Count('id', filter=peremption.filtre_etat(
                peremption.PERIME, aujourdhui=aujourdhui, jours=0,
            )),
        )

        return {
            'total_products': total_products,
            'total_stock_value': total_value,
            'low_stock_count': low_stock,
            'out_of_stock_count': out_of_stock,
            'expiring_soon_count': compteurs['bientot'],
            'expired_count': compteurs['perimes'],
        }
    
    def _get_cashbook_stats(self, org, start_date, end_date, request=None):
        """Calcule les statistiques de la caisse (filtrées par périmètre warehouse)."""
        # Mouvements annulés écartés, comme le solde juste en dessous : sinon les
        # entrées et les sorties de la période ne retombaient pas sur lui.
        movements = CashMovement.objects.filter(
            organization=org,
            is_cancelled=False,
            movement_date__date__gte=start_date,
            movement_date__date__lte=end_date
        )
        if request is not None:
            movements = self._scope_cash_movements(movements, request)
        
        # Convertis en devise principale (montant × taux) : sans cela, une
        # sortie de 10 USD comptait pour 10 CDF. ⚠ `total_expenses` est le nom
        # d'origine du champ et désigne TOUTES les sorties de caisse (achats
        # fournisseurs, monnaie rendue, retraits compris), jamais les charges :
        # les écrans l'appellent « Sorties de caisse ».
        totals = movements.aggregate(
            income=primary_sum('amount', filter=Q(direction='in')),
            expenses=primary_sum('amount', filter=Q(direction='out')),
        )

        # Solde actuel : le tiroir est suivi PAR DEVISE, donc prendre le dernier
        # mouvement toutes devises confondues renvoyait le solde de la devise qui
        # a bougé en dernier. On somme le dernier solde de CHAQUE devise, converti.
        last_movement_qs = CashMovement.objects.filter(
            organization=org, is_cancelled=False
        )
        if request is not None:
            last_movement_qs = self._scope_cash_movements(last_movement_qs, request)

        balances = last_balance_by_currency(last_movement_qs)
        current_balance = sum(
            (bal * rate for bal, rate in balances.values()), Decimal('0')
        )
        balance_by_currency = [
            {'currency': ccy, 'balance': bal}
            for ccy, (bal, _rate) in sorted(balances.items())
        ]

        # Dépenses en attente
        pending_expenses_qs = Expense.objects.filter(
            organization=org,
            status__in=['draft', 'pending', 'approved']
        )
        if request is not None:
            pending_expenses_qs = self._scope_expenses(pending_expenses_qs, request)
        pending_expenses = pending_expenses_qs.count()
        
        return {
            # Scalaires = devise principale (montants convertis).
            'currency': org.currency or 'CDF',
            'current_balance': current_balance,
            # Détail du tiroir : chaque devise avec son solde réel, non converti.
            'balance_by_currency': balance_by_currency,
            'total_income': totals['income'],
            'total_expenses': totals['expenses'],
            'net_flow': totals['income'] - totals['expenses'],
            'pending_expenses': pending_expenses,
        }
    
    def _get_customer_stats(self, org, start_date, end_date):
        """Calcule les statistiques des clients"""
        customers = Customer.objects.filter(organization=org)
        
        total = customers.count()
        active = customers.filter(is_active=True).count()
        
        # Nouveaux clients sur la période
        new_customers = customers.filter(
            created_at__date__gte=start_date,
            created_at__date__lte=end_date
        ).count()
        
        # Total des créances (soldes positifs = dette client)
        receivables = customers.filter(
            current_balance__gt=0
        ).aggregate(
            total=Coalesce(Sum('current_balance'), Decimal('0'), output_field=DecimalField())
        )['total']
        
        customers_with_debt = customers.filter(current_balance__gt=0).count()
        
        return {
            'total_customers': total,
            'active_customers': active,
            'new_customers_period': new_customers,
            'total_receivables': receivables,
            'customers_with_debt': customers_with_debt,
        }
    
    # ========================================================================
    # RAPPORT JOURNALIER DE CAISSE
    # ========================================================================
    
    def _parse_report_date(self, request):
        """
        La date du rapport journalier, ou aujourd'hui.

        ⚠ `strptime` n'était pas gardé : `?date=oops` remontait en **500**, une
        panne serveur là où l'appelant s'est trompé. Le refus est déterministe
        et porte le nom du champ, comme `_parse_date_range` le fait déjà.

        Le corps vit dans `apps.core.report_params` : l'export de caisse avait
        le même défaut sans le même correctif, et deux gardes recopiées finissent
        par refuser dans deux termes différents la même faute de saisie.
        """
        from apps.core.report_params import parse_day

        date_str = request.query_params.get('date')
        if not date_str:
            return timezone.localdate()
        return parse_day(date_str)

    def _daily_cash_data(self, request, org, report_date):
        """
        Synthèse du jour et mouvements du jour.

        Rend `(report_data, movements)` : les agrégats couvrent DÉJÀ la journée
        entière, seule la LISTE était paginée par l'action.
        """
        # Mouvements du jour
        movements = self._scope_cash_movements(
            CashMovement.objects.filter(
                organization=org,
                movement_date__date=report_date
            ),
            request,
        ).order_by('movement_date')
        
        # Soldes d'ouverture / clôture : le tiroir étant suivi PAR DEVISE, on
        # somme le dernier solde de CHAQUE devise converti en principale (avant :
        # le solde de la dernière devise ayant bougé, toutes devises confondues).
        opening_balance = balance_in_primary(
            self._scope_cash_movements(
                CashMovement.objects.filter(
                    organization=org,
                    is_cancelled=False,
                    movement_date__date__lt=report_date,
                ),
                request,
            )
        )

        # Sans mouvement jusqu'à cette date, `balance_in_primary` renvoie 0, ce
        # qui est aussi la valeur d'ouverture : pas de cas particulier à traiter.
        closing_balance = balance_in_primary(
            self._scope_cash_movements(
                CashMovement.objects.filter(
                    organization=org,
                    is_cancelled=False,
                    movement_date__date__lte=report_date,
                ),
                request,
            )
        )

        # Ventes du jour
        sales = self._scope_sales(
            Sale.objects.filter(
                organization=org,
                sale_date__date=report_date,
                status__in=benefice.STATUTS_VENDUS
            ),
            request,
        )
        
        # Montants convertis en devise principale (total × exchange_rate) pour
        # additionner des ventes de devises différentes sans les mélanger.
        total_sales = sales.aggregate(
            total=Coalesce(Sum(F('total') * F('exchange_rate')), Decimal('0'), output_field=DecimalField())
        )['total']
        total_sales_count = sales.count()
        
        # Paiements par type
        payments = self._scope_payments(
            Payment.objects.filter(
                sale__organization=org,
                paid_at__date=report_date
            ),
            request,
        ).select_related('payment_method', 'sale')

        cash_sales = Decimal('0')
        mobile_money_sales = Decimal('0')
        card_sales = Decimal('0')

        for payment in payments:
            method_name = payment.payment_method.name.lower() if payment.payment_method else ''
            # payment.amount est dans la devise de la vente ; on convertit dans la
            # devise principale (sale.exchange_rate = principale par unité de vente)
            # afin de pouvoir additionner des ventes de devises différentes.
            amount_primary = payment.amount * (payment.sale.exchange_rate if payment.sale else Decimal('1'))
            if 'cash' in method_name or 'espèce' in method_name or 'liquide' in method_name:
                cash_sales += amount_primary
            elif 'mobile' in method_name or 'mpesa' in method_name or 'airtel' in method_name or 'orange' in method_name:
                mobile_money_sales += amount_primary
            elif 'card' in method_name or 'carte' in method_name or 'visa' in method_name:
                card_sales += amount_primary
        
        # Ventes à crédit (montant restant dû, converti en devise principale)
        credit_sales = sales.filter(amount_due__gt=0).aggregate(
            total=Coalesce(Sum(F('amount_due') * F('exchange_rate')), Decimal('0'), output_field=DecimalField())
        )['total']
        
        # Mouvements de caisse convertis en devise principale, comme les ventes
        # ci-dessus (un mouvement en USD ne peut pas être sommé brut avec du CDF).
        #
        # ⚠ LES TOTAUX ÉCARTENT LES MOUVEMENTS ANNULÉS, la liste les garde. Un
        # mouvement annulé n'a pas bougé le tiroir : le compter faisait annoncer
        # un flux net que les soldes d'ouverture et de clôture, eux, ne
        # comptaient pas - deux chiffres du même rapport qui se contredisaient.
        # La liste le montre, marqué : c'est ici qu'on vient chercher ce qui a
        # été rectifié.
        actifs = movements.filter(is_cancelled=False)
        debt_collections = actifs.filter(
            movement_type='debt_collection'
        ).aggregate(total=primary_sum('amount'))['total']

        # Dépenses
        expenses_movements = actifs.filter(direction='out')
        expenses_total = expenses_movements.aggregate(total=primary_sum('amount'))['total']
        expenses_count = expenses_movements.count()

        # Flux net
        income = actifs.filter(direction='in').aggregate(total=primary_sum('amount'))['total']
        net_cash_flow = income - expenses_total
        
        report_data = {
            'date': report_date,
            'opening_balance': opening_balance,
            'closing_balance': closing_balance,
            'total_sales': total_sales,
            'total_sales_count': total_sales_count,
            'cash_sales': cash_sales,
            'mobile_money_sales': mobile_money_sales,
            'card_sales': card_sales,
            'credit_sales': credit_sales,
            'debt_collections': debt_collections,
            'expenses': expenses_total,
            'expenses_count': expenses_count,
            'net_cash_flow': net_cash_flow,
        }

        return report_data, movements

    @staticmethod
    def _daily_cash_movement_rows(movements):
        """Les mouvements en lignes lisibles, sans pagination."""
        return [
            {
                'id': m.id,
                # L'heure du MARCHAND : `.time()` d'un instant UTC rendait
                # « 12:28 » une vente faite à 13 h 28 à Kinshasa.
                'time': heure_locale(m.movement_date).time(),
                'type': m.movement_type,
                'type_display': m.get_movement_type_display(),
                # Annulé : listé, marqué, et hors des totaux (voir plus haut).
                'description': (m.description or '') + (' (annulé)' if m.is_cancelled else ''),
                'reference': m.reference,
                'amount': m.amount,
                'direction': m.direction,
                'balance_after': m.balance_after,
            }
            for m in movements
        ]

    @action(detail=False, methods=['get'])
    def daily_cash_report(self, request):
        """Rapport journalier de caisse détaillé"""
        org = self.get_organization()
        report_date = self._parse_report_date(request)
        report_data, movements = self._daily_cash_data(request, org, report_date)

        # Liste des mouvements avec pagination
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))

        all_rows = self._daily_cash_movement_rows(movements)
        total_movements = len(all_rows)
        start_idx = (page - 1) * page_size
        movements_list = all_rows[start_idx:start_idx + page_size]

        return Response({
            'report': DailyCashReportSerializer(report_data).data,
            'movements': {
                'results': DailyCashMovementSerializer(movements_list, many=True).data,
                'count': total_movements,
                'page': page,
                'page_size': page_size,
                'total_pages': (total_movements + page_size - 1) // page_size if page_size > 0 else 0,
            },
        })
    
    # ========================================================================
    # BÉNÉFICES ET MARGES
    # ========================================================================
    
    # ── Le bénéfice : les quatre lectures du module `benefice` ─────────────
    #
    # Le module reçoit des querysets DÉJÀ bornés : c'est ici, et nulle part
    # ailleurs, que le périmètre du lecteur s'applique.

    def _ventes_du_benefice(self, request, org, start_date, end_date):
        """Toute vente émise de la fenêtre, crédit compris, dans le périmètre."""
        return self._scope_sales(
            Sale.objects.filter(
                organization=org,
                sale_date__date__gte=start_date,
                sale_date__date__lte=end_date,
                status__in=benefice.STATUTS_VENDUS,
            ),
            request,
        )

    def _retours_du_benefice(self, request, org, start_date, end_date):
        """
        Les retours approuvés de la fenêtre, sur les ventes LISIBLES.

        ⚠ Par la vente d'origine, jamais par l'auteur du retour : la part que
        retire un retour est celle d'une vente comptée dans le brut. Un retour
        saisi par le gérant sur la vente d'un caissier réduit le brut de ce
        caissier. Et une vente annulée après coup n'est plus vendue : son retour
        ne se retire pas une seconde fois.
        """
        lisibles = self._scope_sales(
            Sale.objects.filter(organization=org, status__in=benefice.STATUTS_VENDUS),
            request,
        )
        return benefice.retours_de_la_fenetre(
            SaleReturn.objects.filter(
                organization=org, original_sale__in=lisibles.order_by().values('id'),
            ),
            start_date, end_date,
        )

    def _sorties_du_benefice(self, request, org, start_date, end_date, *, filtre_entrepot=True):
        """
        Les sorties de caisse de la fenêtre, au périmètre STRICT du livre de caisse.

        L'entrepôt choisi se lit sur l'entrepôt DÉRIVÉ (vente, dépense, caisse),
        jamais par un OU des trois chemins : une dépense de A payée au tiroir de
        B compterait dans les deux. L'utilisateur choisi, lui, ne s'applique
        pas : une charge n'appartient pas à un vendeur (le net n'est alors pas
        calculé, voir `_net_indisponible`).
        """
        qs = filter_cash_movement_queryset(
            CashMovement.objects.filter(organization=org),
            get_membership_for_request(request), nature=LECTURE,
            etendue=etendue_de_la_requete(request),
        )
        qs = benefice.sorties_de_la_fenetre(qs, start_date, end_date)
        # Un lecteur borné ne compte que les charges qui DÉRIVENT dans ses
        # entrepôts : une dépense de A payée à son tiroir est une charge de A.
        lisibles = self._accessible_warehouse_ids(request)
        if lisibles is not None:
            qs = benefice.borner_au_depot_derive(qs, lisibles)
        wid, _ = self._perimetre_voulu(request)
        if wid and filtre_entrepot:
            qs = benefice.filtrer_sur_entrepot(qs, wid)
        return qs

    def _net_indisponible(self, request):
        """Le motif pour lequel le net ne se calcule pas, ou None."""
        _, uid = self._perimetre_voulu(request)
        if uid:
            return benefice.NET_POUR_UN_VENDEUR
        membership = get_membership_for_request(request)
        if membership is not None and auteur_borne(
            membership, LECTURE, etendue_de_la_requete(request)
        ):
            return benefice.NET_SUR_SES_VENTES
        return None

    def _voit_les_charges_d_etablissement(self, request):
        """Un rôle borné à ses entrepôts ne voit pas le loyer ni les salaires."""
        membership = get_membership_for_request(request)
        return membership is None or entrepots_du_perimetre(
            membership, LECTURE, etendue_de_la_requete(request)
        ) is None

    def _profit_margins_data(self, request, org, start_date, end_date):
        """
        Le bénéfice brut et le bénéfice net de la fenêtre, avec leur détail.

        Les noms d'origine (`total_revenue`, `total_cost`, `gross_profit`,
        `total_expenses`, `net_profit`) gardent leur place pour les terminaux
        déjà en service, avec leur sens corrigé : CA et coût NETS des retours,
        `total_expenses` = les seules CHARGES.
        """
        chiffres = benefice.chiffres_des_ventes(
            self._ventes_du_benefice(request, org, start_date, end_date)
        )
        retours = benefice.detail_des_retours(
            self._retours_du_benefice(request, org, start_date, end_date)
        )
        b = benefice.brut(chiffres, retours)

        motif = self._net_indisponible(request)
        # Sans net, aucune charge à lire : les deux requêtes seraient jetées.
        detail = None if motif else benefice.charges(
            self._sorties_du_benefice(request, org, start_date, end_date)
        )
        charges_total = None if motif else detail['total']
        n = None if motif else benefice.net(b['brut'], detail['total'], b['ca_net'])

        non_reparties = None
        wid, _ = self._perimetre_voulu(request)
        if wid and not motif and self._voit_les_charges_d_etablissement(request):
            par_depot = benefice.charges_par_entrepot(self._sorties_du_benefice(
                request, org, start_date, end_date, filtre_entrepot=False,
            ))
            non_reparties = par_depot.get(None, (benefice.ZERO, 0))[0]

        return {
            'currency': CurrencyService.primary_code(org),
            'total_revenue': b['ca_net'],
            'total_cost': b['cout_net'],
            'gross_profit': b['brut'],
            'gross_margin_percentage': b['marge_brute'],
            'sales_revenue': b['ca_ventes'],
            'sales_cost': b['cout_ventes'],
            'sales_count': b['nombre_ventes'],
            'returns_revenue': b['ca_retours'],
            'returns_cost_restocked': b['cout_remis'],
            'returns_count': b['nombre_retours'],
            'lines_without_cost': b['lignes_sans_cout'],
            'total_expenses': charges_total,
            'charges_count': None if motif else detail['nombre'],
            'charges_by_category': [] if motif else detail['par_categorie'],
            'hors_benefice': [] if motif else detail['hors_benefice'],
            'charges_non_reparties': non_reparties,
            'charges_etablissement_exclues': (
                not motif and not self._voit_les_charges_d_etablissement(request)
            ),
            'net_profit': None if motif else n['net'],
            'net_margin_percentage': None if motif else n['marge_nette'],
            'net_profit_unavailable_reason': motif,
        }

    @action(detail=False, methods=['get'])
    def profit_margins(self, request):
        """Calcul des bénéfices et marges globaux"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        data = self._profit_margins_data(request, org, start_date, end_date)
        serializer = ProfitMarginSerializer(data)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'], url_path='sales-by-packaging')
    def sales_by_packaging(self, request):
        """
        Chiffre d'affaires et marge ventilés entre vente en gros et vente au détail.

        La marge n'est pas la même selon la forme de vente : c'est ce que ce
        rapport rend visible. Une ligne mixte (« 2 paquets + 3 bouteilles ») est
        répartie **au prorata** de chaque part, de sorte que la somme des deux
        colonnes égale exactement le chiffre d'affaires de la période.

        La recette est convertie en devise principale au taux figé sur sa vente,
        le coût NON : il vient du catalogue, qui n'a pas de devise. Voir
        l'encadré de `profit_margins`, dont ce rapport est la ventilation.
        """
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)

        sales = self._ventes_du_benefice(
            request, org, start_date, end_date,
        ).prefetch_related(Prefetch('items', queryset=SaleItem.objects.select_related('product')))

        buckets = {
            'wholesale': {'revenue': Decimal('0'), 'cost': Decimal('0'), 'quantity': Decimal('0')},
            'retail': {'revenue': Decimal('0'), 'cost': Decimal('0'), 'quantity': Decimal('0')},
        }

        for sale in sales:
            # Recette HT par ligne, DÉJÀ en devise principale (chaque ligne par
            # son taux) : la somme retombe au sou sur le CA de la vente.
            for item, line_revenue in benefice.recettes_ht_par_ligne(sale, list(sale.items.all())):
                line_cost = benefice.cout_de_ligne(item)

                packaged_units = (
                    (item.package_quantity or Decimal('0')) * (item.packaging_factor or 0)
                )
                if packaged_units <= 0:
                    buckets['retail']['revenue'] += line_revenue
                    buckets['retail']['cost'] += line_cost
                    buckets['retail']['quantity'] += item.quantity
                    continue

                if packaged_units >= item.quantity:
                    buckets['wholesale']['revenue'] += line_revenue
                    buckets['wholesale']['cost'] += line_cost
                    buckets['wholesale']['quantity'] += item.quantity
                    continue

                # Ligne mixte : répartition au prorata du nombre d'unités, pour
                # que les deux colonnes se recollent au total de la vente.
                share = packaged_units / item.quantity
                wholesale_revenue = benefice.sou(line_revenue * share)
                wholesale_cost = benefice.sou(line_cost * share)

                buckets['wholesale']['revenue'] += wholesale_revenue
                buckets['wholesale']['cost'] += wholesale_cost
                buckets['wholesale']['quantity'] += packaged_units
                buckets['retail']['revenue'] += line_revenue - wholesale_revenue
                buckets['retail']['cost'] += line_cost - wholesale_cost
                buckets['retail']['quantity'] += item.quantity - packaged_units

        # Les retours ne se rattachent pas à un canal (une ligne rendue peut être
        # mixte) : ils forment leur propre ligne, NÉGATIVE, pour que le total du
        # rapport retombe exactement sur le bénéfice brut.
        retours = benefice.detail_des_retours(
            self._retours_du_benefice(request, org, start_date, end_date)
        )
        buckets['returns'] = {
            'revenue': -retours.ca_ht, 'cost': -retours.cout_remis,
            'quantity': -sum((p['quantite'] for p in retours.par_produit.values()), Decimal('0')),
        }

        def summarize(key, label):
            revenue = benefice.sou(buckets[key]['revenue'])
            cost = benefice.sou(buckets[key]['cost'])
            profit = revenue - cost
            return {
                'sale_form': key,
                'label': label,
                'revenue': revenue,
                'cost': cost,
                'gross_profit': profit,
                'margin_percentage': benefice.marge(profit, revenue),
                'quantity': buckets[key]['quantity'].quantize(Decimal('0.001')),
            }

        results = [
            summarize('wholesale', 'Vente en gros'),
            summarize('retail', 'Vente au détail'),
        ]
        if retours.nombre:
            results.append(summarize('returns', 'Retours clients'))
        return Response({
            'results': results,
            'total_revenue': sum((r['revenue'] for r in results), Decimal('0')),
            'total_gross_profit': sum((r['gross_profit'] for r in results), Decimal('0')),
        })

    def _product_profit_rows(self, request, org, start_date, end_date):
        """
        Bénéfices par produit, triés, sur le PÉRIMÈTRE ENTIER.

        ┌──────────────────────────────────────────────────────────────────┐
        │ LA SOMME DES LIGNES ÉGALE LE BÉNÉFICE BRUT, AU SOU.              │
        │                                                                  │
        │ La recette d'un produit n'était PAS convertie en devise          │
        │ principale (l'allocation rendait la devise de la facture) : sur   │
        │ un établissement qui facture en francs et en dollars, le tableau  │
        │ additionnait les deux sous le symbole de la principale, et ne     │
        │ retombait jamais sur le « Bénéfice brut » imprimé au-dessus de    │
        │ lui sur la même page. Les recettes viennent désormais de          │
        │ `benefice.recettes_ht_par_ligne`, en principale, et les retours   │
        │ sont retirés de leur produit.                                     │
        └──────────────────────────────────────────────────────────────────┘
        """
        ventes = self._ventes_du_benefice(
            request, org, start_date, end_date,
        ).prefetch_related(Prefetch('items', queryset=SaleItem.objects.select_related('product')))

        product_data = {}

        def ligne_du_produit(product):
            pid = str(product.id)
            if pid not in product_data:
                product_data[pid] = {
                    'product_id': product.id,
                    'product_name': product.name,
                    'product_sku': product.sku,
                    'quantity_sold': Decimal('0'),
                    'quantity_returned': Decimal('0'),
                    'total_revenue': Decimal('0'),
                    'total_cost': Decimal('0'),
                    # Ventilation gros/détail, cumulée depuis les lignes :
                    # elles portent le nombre de contenants facturés et le
                    # facteur en vigueur au moment de la vente.
                    '_product': product,
                    '_packages': Decimal('0'),
                    '_packaged_units': Decimal('0'),
                }
            return product_data[pid]

        for sale in ventes:
            for item, rev in benefice.recettes_ht_par_ligne(sale, list(sale.items.all())):
                data = ligne_du_produit(item.product)
                data['quantity_sold'] += item.quantity
                data['total_revenue'] += rev
                data['total_cost'] += benefice.cout_de_ligne(item)
                packages = Decimal(item.package_quantity or 0)
                data['_packages'] += packages
                data['_packaged_units'] += packages * (item.packaging_factor or 0)

        retours = benefice.detail_des_retours(
            self._retours_du_benefice(request, org, start_date, end_date)
        )
        # Le produit vient du retour lui-même (`select_related`) : relu par
        # `Product.objects`, un article supprimé en douceur depuis la vente
        # perdait son retour, et la somme des lignes ne retombait plus sur le
        # bénéfice brut.
        for pid, r in retours.par_produit.items():
            if r['produit'] is None:
                continue
            data = ligne_du_produit(r['produit'])
            data['total_revenue'] -= r['ca_ht']
            data['total_cost'] -= r['cout_remis']
            data['quantity_returned'] += r['quantite']

        result = []
        for data in product_data.values():
            profit = data['total_revenue'] - data['total_cost']
            product = data.pop('_product')
            packages = data.pop('_packages')
            packaged_units = data.pop('_packaged_units')
            if packages > 0:
                loose = max(Decimal('0'), data['quantity_sold'] - packaged_units)
                display = PackagingService.format_split(product, packages, loose)
            else:
                display = PackagingService.format_quantity(product, data['quantity_sold'])
            result.append({
                **data,
                'quantity_display': display,
                'packaging_factor': PackagingService.factor(product),
                'profit': profit,
                'margin_percentage': benefice.marge(profit, data['total_revenue']),
            })

        # Bénéfice décroissant, puis le nom : sans départage, deux produits à
        # égalité changent de place d'un appel à l'autre, et d'une page à l'autre.
        result.sort(key=lambda x: (-x['profit'], x['product_name'].lower()))
        return result

    @action(detail=False, methods=['get'])
    def product_profits(self, request):
        """Bénéfices par produit avec pagination"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))

        result = self._product_profit_rows(request, org, start_date, end_date)
        total_count = len(result)
        start_idx = (page - 1) * page_size
        paginated_result = result[start_idx:start_idx + page_size]

        serializer = ProductProfitSerializer(paginated_result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    # ========================================================================
    # STOCKS DÉTAILLÉS
    # ========================================================================
    
    def _stock_detail_rows(self, request, org, filter_status=None):
        """
        Stock détaillé par produit, trié, sur le PÉRIMÈTRE ENTIER.

        ⚠ La variable d'état s'appelle `state` et non `status` : ce module
        importe `status` de DRF, et le masquer dans une méthode partagée est un
        piège qui n'apparaît qu'au premier `status.HTTP_*` ajouté plus bas.
        """
        # `product__unit` et `product__packaging_unit` alimentent l'affichage
        # « 12 cartons + 3 bouteilles » : sans eux, deux requêtes par ligne.
        stocks = self._scope_stocks(
            Stock.objects.filter(
                organization=org,
                product__is_active=True
            ),
            request,
        ).select_related(
            'product', 'product__category',
            'product__unit', 'product__packaging_unit',
        )
        
        result = []
        for stock in stocks:
            qty = Decimal(str(stock.quantity))
            reserved = Decimal(str(stock.reserved_quantity))
            available = qty - reserved
            cost = stock.product.cost_price or Decimal('0')
            min_level = stock.product.min_stock_level
            
            # Déterminer le statut
            if qty <= 0:
                state = 'out_of_stock'
            elif min_level and qty <= min_level:
                state = 'low_stock'
            else:
                state = 'available'

            # Filtrer si demandé
            if filter_status:
                if filter_status == 'low' and state != 'low_stock':
                    continue
                elif filter_status == 'out' and state != 'out_of_stock':
                    continue
                elif filter_status == 'available' and state != 'available':
                    continue
            
            # Le stock d'un produit vendu en gros se lit en contenants : « 147 »
            # ne dit pas au gérant s'il peut honorer une commande de 10 cartons.
            # Les deux compteurs sont LUS sur la ligne de stock, jamais
            # reconstitués depuis le total : « 3 casiers + 27 bouteilles » ne
            # doit pas se réécrire « 4 casiers + 3 bouteilles ».
            factor = PackagingService.factor(stock.product)
            packages, loose_split = (
                PackagingService.stored_split(stock, factor)
                if factor is not None else (None, None)
            )

            result.append({
                'product_id': stock.product.id,
                'product_name': stock.product.name,
                'product_sku': stock.product.sku,
                'category_name': stock.product.category.name if stock.product.category else None,
                'current_stock': qty,
                'stock_display': PackagingService.format_stock(stock),
                'stock_packages': packages,
                'stock_loose': loose_split,
                'reserved_stock': reserved,
                'reserved_display': PackagingService.format_base_total(
                    stock.product, reserved
                ),
                'available_stock': available,
                'available_display': PackagingService.format_available(stock),
                'packaging_factor': factor,
                'min_stock_level': min_level,
                'cost_price': cost,
                'stock_value': qty * cost,
                'status': state,
            })
        
        # Trier par statut (ruptures en premier) puis par nom
        status_order = {'out_of_stock': 0, 'low_stock': 1, 'available': 2}
        result.sort(key=lambda x: (status_order.get(x['status'], 3), x['product_name']))
        return result

    @action(detail=False, methods=['get'])
    def stock_details(self, request):
        """Liste détaillée du stock par produit avec pagination"""
        org = self.get_organization()
        filter_status = request.query_params.get('status')  # low, out, available
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))

        result = self._stock_detail_rows(request, org, filter_status)
        total_count = len(result)
        start_idx = (page - 1) * page_size
        paginated_result = result[start_idx:start_idx + page_size]

        serializer = StockDetailSerializer(paginated_result, many=True)
        return Response({
            'results': serializer.data,
            'count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': (total_count + page_size - 1) // page_size if page_size > 0 else 0,
        })
    
    def _stock_movements_summary_data(self, request, org, start_date, end_date):
        """Totaux de mouvements par type. Sans pagination : il n'y a qu'une ligne."""
        from apps.inventory.models import StockMovement

        movements = self._scope_stock_movements(
            StockMovement.objects.filter(
                organization=org,
                created_at__date__gte=start_date,
                created_at__date__lte=end_date
            ),
            request,
        )
        
        # Agrégation par type
        data = {
            'total_in': Decimal('0'),
            'total_out': Decimal('0'),
            'sales_out': Decimal('0'),
            'adjustments_in': Decimal('0'),
            'adjustments_out': Decimal('0'),
            'transfers_in': Decimal('0'),
            'transfers_out': Decimal('0'),
            'returns_in': Decimal('0'),
        }
        
        for m in movements:
            qty = Decimal(str(m.quantity))
            if m.movement_type == 'sale':
                data['total_out'] += qty
                data['sales_out'] += qty
            elif m.movement_type == 'return_in':
                data['total_in'] += qty
                data['returns_in'] += qty
            elif m.movement_type == 'adjustment_in':
                data['total_in'] += qty
                data['adjustments_in'] += qty
            elif m.movement_type == 'adjustment_out':
                data['total_out'] += qty
                data['adjustments_out'] += qty
            elif m.movement_type == 'transfer_in':
                data['total_in'] += qty
                data['transfers_in'] += qty
            elif m.movement_type == 'transfer_out':
                data['total_out'] += qty
                data['transfers_out'] += qty
            elif m.movement_type in ['purchase', 'initial']:
                data['total_in'] += qty

        return data

    @action(detail=False, methods=['get'])
    def stock_movements_summary(self, request):
        """Résumé des mouvements de stock par type"""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        data = self._stock_movements_summary_data(request, org, start_date, end_date)
        serializer = StockMovementSummarySerializer(data)
        return Response(serializer.data)
    
    def _product_supplies_map(self, request, org, start_date, end_date):
        """
        Approvisionnements par produit pour une période donnée.

        Chaque entrée porte le total en unité de détail ET sa lecture en
        contenants (« 10 cartons + 5 bouteilles »). Les contenants viennent des
        champs de saisie figés sur le mouvement, jamais d'une division du total :
        une réception de 5 cartons plus 120 bouteilles ne doit pas se relire
        « 10 cartons ».

        Rendue par identifiant de produit EN CHAÎNE : c'est la clé que l'onglet
        « Produits » croise, et un UUID ne se compare pas à une chaîne.
        """
        from apps.inventory.models import StockMovement
        
        # Récupérer les mouvements d'entrée (approvisionnements) par produit
        supplies = self._scope_stock_movements(
            StockMovement.objects.filter(
                organization=org,
                created_at__date__gte=start_date,
                created_at__date__lte=end_date,
                movement_type__in=['purchase', 'initial', 'transfer_in', 'adjustment_in', 'return_in']
            ),
            request,
        ).values(
            'product_id',
            'product__name',
            'product__selling_mode',
            'product__units_per_package',
            'product__unit__name',
            'product__packaging_unit__name',
        ).annotate(
            total_supply=Coalesce(Sum('quantity'), Decimal('0'), output_field=DecimalField()),
            total_packages=Coalesce(
                Sum('input_package_quantity'), Decimal('0'), output_field=DecimalField()
            ),
            packaged_units=Coalesce(
                Sum(F('input_package_quantity') * F('packaging_factor')),
                Decimal('0'), output_field=DecimalField(),
            ),
        )
        
        result = {}
        for row in supplies:
            profile = PackagingProfile.from_values(row)
            factor = PackagingService.factor(profile)
            quantity = Decimal(row['total_supply'] or 0)
            packages = Decimal(row['total_packages'] or 0)
            packaged_units = Decimal(row['packaged_units'] or 0)

            if factor is not None and packages > 0:
                loose = max(Decimal('0'), quantity - packaged_units)
                display = PackagingService.format_split(profile, packages, loose)
            else:
                loose = quantity if factor is not None else None
                packages = Decimal('0') if factor is not None else None
                display = PackagingService.format_quantity(profile, quantity)

            result[str(row['product_id'])] = {
                'quantity': float(quantity),
                'display': display,
                'packages': float(packages) if packages is not None else None,
                'loose': float(loose) if loose is not None else None,
            }
        return result

    @action(detail=False, methods=['get'])
    def product_supplies(self, request):
        """Approvisionnements par produit, pour la période demandée."""
        org = self.get_organization()
        start_date, end_date, _, _ = self._parse_date_range(request)
        return Response(self._product_supplies_map(request, org, start_date, end_date))
