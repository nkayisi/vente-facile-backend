"""
ViewSets DRF pour l'app Organizations.
"""
import secrets
from rest_framework import viewsets, status, filters
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from datetime import date, timedelta

from apps.core.api_mixins import TenantViewSetMixin, AuditMixin
from apps.core.api_permissions import (
    DENY,
    IsTenantMember, IsTenantAdmin, IsTenantOwner, IsTenantManager,
    HasActiveSubscription, HasPermission, _get_membership
)
from apps.core.services import (
    OrganizationService, PermissionService, refuser_permissions_hors_portee,
)
from apps.subscriptions.services import SubscriptionService
from rest_framework.exceptions import PermissionDenied, ValidationError
from apps.core.adresse import adresse_client
from apps.core.finances import voit_finances_membre
from .logo import logo_du_recu
from .models import Organization, OrganizationMembership, Branch, OrganizationInvitation
from .serializers import (
    OrganizationListSerializer, OrganizationDetailSerializer,
    OrganizationCreateSerializer, OrganizationUpdateSerializer,
    OrganizationMembershipSerializer, MembershipCreateSerializer,
    MemberCreateWithUserSerializer, MembershipUpdateSerializer,
    MembershipPermissionsSerializer,
    BranchListSerializer, BranchDetailSerializer, BranchCreateSerializer,
    OrganizationInvitationSerializer, InvitationCreateSerializer
)


# =============================================================================
# ORGANIZATION VIEWSET
# =============================================================================

#: Longueur des trois périodes glissantes exprimées en jours, bornes incluses.
#: `year` fait bande à part : elle recule de douze MOIS, dont la longueur varie.
_LONGUEUR_EN_JOURS = {'day': 1, 'week': 7, 'month': 30}


def _premier_du_mois_recule(jour, mois):
    """Le 1er du mois situé `mois` mois avant celui de `jour`."""
    rang = jour.year * 12 + (jour.month - 1) - mois
    return date(rang // 12, rang % 12 + 1, 1)


def _cle_de_perimetre(membership, entrepot_voulu, utilisateur_voulu, etendue):
    """
    L'empreinte du périmètre EFFECTIF, pour la clé de cache du tableau de bord.

    Elle se bâtit sur ce qui borne réellement la lecture - le rôle, croisé avec
    le filtre volontaire - jamais sur les paramètres bruts de la requête :
    `?warehouse=` vide et l'absence de paramètre donneraient sinon deux clés
    pour une seule réponse, et un paramètre que le code ignore forkerait le
    cache sans forker les données.

    Condensée, parce qu'une clé de cache a une longueur bornée (250 caractères
    chez memcached) et que vingt entrepôts à 36 caractères la dépassent.
    """
    from hashlib import blake2s

    from apps.core.warehouse_scope import (
        LECTURE,
        auteur_borne,
        empreinte_perimetre,
        entrepots_du_perimetre,
    )

    role = membership.role if membership else 'anonyme'
    # Le périmètre EFFECTIF, étendue comprise : le défaut d'un membre
    # « consulter tous » n'est pas « tous », et un caissier qui demande « Tous
    # les utilisateurs » ne lit pas le même total que sans rien demander.
    ids = entrepots_du_perimetre(membership, LECTURE, etendue) if membership else []
    # `None` (aucune restriction) et `[]` (aucun accès) sont deux situations
    # opposées : les écrire pareil ferait servir la réponse du propriétaire à
    # un membre qui n'a droit à rien.
    portee = 'tous' if ids is None else ','.join(sorted(str(i) for i in ids))
    # Un membre borné par AUTEUR l'est par son identité : sans elle dans la
    # clé, deux caissiers du même dépôt partageraient un total.
    qui = str(membership.user_id) if membership else ''
    borne = '1' if membership and auteur_borne(membership, LECTURE, etendue) else '0'
    # L'empreinte porte la case « consulter tous » et les permissions : sans
    # elle, cocher « Voir tout » servirait 60 s le total d'avant.
    empreinte = empreinte_perimetre(membership) if membership else ''

    brut = (
        f"{role}|{portee}|{qui}|{borne}|{empreinte}"
        f"|{entrepot_voulu or ''}|{utilisateur_voulu or ''}"
    )
    return blake2s(brut.encode('utf-8'), digest_size=8).hexdigest()


def _periode_glissante(period, today):
    """
    Bornes du tableau de bord : ``(début, début précédent, fin précédente)``.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LES QUATRE PÉRIODES SONT GLISSANTES, ET C'EST LA SEULE FAÇON DE LES      │
    │ EMBOÎTER.                                                                │
    │                                                                          │
    │ Elles ne parlaient pas la même langue : `week` était glissante           │
    │ (`today - 6`), `month` et `year` calendaires (le 1er du mois, le 1er     │
    │ janvier). Le 1er septembre, « Mois » couvrait donc UNE SEULE JOURNÉE     │
    │ pendant que « Semaine » remontait au 26 août : une vente du 28 août      │
    │ figurait dans « Semaine » et dans « Année », et disparaissait de         │
    │ « Mois ». Le marchand y lisait une perte de données, et le défaut        │
    │ revenait les six premiers jours de CHAQUE mois.                          │
    │                                                                          │
    │ Tout passer en calendaire n'aurait rien réglé : le 1er septembre, la     │
    │ semaine calendaire commence le 31 août et déborde encore du mois. Seul   │
    │ le glissant garantit `jour ⊆ semaine ⊆ mois ⊆ année`, quel que soit le   │
    │ quantième. Les libellés le disent : « 7 jours », « 30 jours », « 12      │
    │ mois ».                                                                  │
    └──────────────────────────────────────────────────────────────────────────┘

    L'ANNÉE part du 1er d'un mois et non de ``today - 364`` : le graphique
    groupe par mois (``TruncMonth``), et une fenêtre à cheval rendrait treize
    seaux dont deux partiels, avec deux étiquettes « sept. » sur le même axe.

    La borne haute est toujours ``today``, jamais le futur. La période
    précédente s'arrête la veille du début de la courante et a la même
    longueur : sans cela, la variation comparerait deux fenêtres inégales et
    inventerait une hausse.

    **Recopiée dans `mobile/vf-marchand/src/features/tableau-de-bord/series.ts`**
    (`bornes`), et son invariant y est tenu par les mêmes dates témoins.
    La changer d'un côté seulement ferait donner deux chiffres différents au
    même établissement, sans que rien ne le signale.
    """
    if period == 'year':
        debut = _premier_du_mois_recule(today, 11)
        return debut, _premier_du_mois_recule(today, 23), debut - timedelta(days=1)

    jours = _LONGUEUR_EN_JOURS.get(period, _LONGUEUR_EN_JOURS['month'])
    debut = today - timedelta(days=jours - 1)
    fin_precedente = debut - timedelta(days=1)
    return debut, fin_precedente - timedelta(days=jours - 1), fin_precedente


def _dashboard_top_product(row):
    """
    Ligne « produit le plus vendu » du tableau de bord, quantité ventilée.

    Le partage vient des contenants réellement facturés, non d'une division du
    total : 5 casiers plus 120 bouteilles ne se relisent pas « 10 casiers », et
    le facteur d'un produit peut avoir changé depuis la vente.
    """
    from decimal import Decimal

    from apps.inventory.packaging import PackagingProfile, PackagingService

    profile = PackagingProfile.from_values(row)
    factor = PackagingService.factor(profile)
    quantity = Decimal(row['quantity_sold'] or 0)
    packages = Decimal(row.get('packages_sold') or 0)
    packaged_units = Decimal(row.get('packaged_units') or 0)

    if factor is not None and packages > 0:
        loose = max(Decimal('0'), quantity - packaged_units)
        display = PackagingService.format_split(profile, packages, loose)
    else:
        display = PackagingService.format_quantity(profile, quantity)

    return {
        'id': str(row['product__id']),
        'name': row['product__name'],
        'sku': row['product__sku'],
        'quantity': quantity,
        'quantity_display': display,
        'packaging_factor': factor,
        'revenue': str(row['total_revenue']),
    }


from apps.organizations.services import (
    GARDES_PAR_LA_REMISE_A_ZERO,
    RemiseAZeroRefusee,
    reset_trial_data,
)

class OrganizationViewSet(viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des organisations.
    
    Endpoints:
    - GET /organizations/ : Liste des organisations de l'utilisateur
    - POST /organizations/ : Créer une organisation
    - GET /organizations/{id}/ : Détail d'une organisation
    - PUT/PATCH /organizations/{id}/ : Modifier une organisation
    - DELETE /organizations/{id}/ : Supprimer une organisation
    - POST /organizations/{id}/switch/ : Changer d'organisation active
    """
    
    queryset = Organization.objects.all()
    permission_classes = [IsAuthenticated]
    filter_backends = [filters.SearchFilter]
    search_fields = ['name']

    def get_queryset(self):
        """Retourne uniquement les organisations de l'utilisateur."""
        qs = Organization.objects.filter(
            memberships__user=self.request.user,
            memberships__is_active=True,
            is_deleted=False
        ).distinct()
        # ⚠ Sous une prise en main, le marchand n'a qu'UNE organisation : celle
        # pour laquelle le support a pris la main. Le back-office ouvre la
        # première de la liste ; sans ce filtre, il ouvrirait peut-être une autre
        # boutique du même compte, que personne n'a demandé à voir.
        jeton = getattr(self.request, 'auth', None)
        if jeton is not None and hasattr(jeton, 'get') and jeton.get('imp'):
            qs = qs.filter(pk=jeton.get('imp_org'))
        return qs

    def get_object(self):
        """
        ⚠ La LISTE garde les établissements suspendus, avec leur `is_active` :
        c'est ce qui permet au back-office d'afficher l'écran de suspension
        plutôt qu'une page vide. Tout le reste - détail, modification, tableau
        de bord, bascule - est refusé, comme dans le reste de l'API.
        """
        from apps.core.exceptions import EtablissementSuspendu

        organisation = super().get_object()
        if not organisation.is_active:
            raise EtablissementSuspendu(organisation)
        if self.action in ('update', 'partial_update', 'destroy'):
            # ⚠ `IsTenantAdmin` / `IsTenantOwner` jugent le rôle dans
            # l'établissement de l'EN-TÊTE, et `get_queryset` rend tous ceux dont
            # l'utilisateur est membre : le propriétaire d'une boutique A
            # modifiait - ou SUPPRIMAIT - ainsi la fiche d'une boutique B où il
            # n'est que caissier, logo compris. Modifier, c'est modifier
            # l'établissement qu'on tient.
            #
            # On compare à l'appartenance que la permission vient de résoudre
            # (`_get_membership`, mémoïsée sur la requête), jamais à la chaîne
            # brute de l'en-tête : un UUID écrit en majuscules passe la
            # permission et ne doit pas être refusé ici.
            membership = _get_membership(self.request)
            if membership is None or membership.organization_id != organisation.pk:
                raise PermissionDenied(
                    "Ouvrez cet établissement pour en modifier la fiche."
                )
        return organisation

    def get_serializer_class(self):
        if self.action == 'list':
            return OrganizationListSerializer
        elif self.action == 'create':
            return OrganizationCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return OrganizationUpdateSerializer
        return OrganizationDetailSerializer

    def get_permissions(self):
        if self.action in ['update', 'partial_update']:
            return [IsAuthenticated(), IsTenantAdmin()]
        elif self.action == 'destroy':
            return [IsAuthenticated(), IsTenantOwner()]
        return super().get_permissions()

    def perform_create(self, serializer):
        """Crée une organisation avec l'utilisateur comme owner."""
        data = serializer.validated_data
        organization = OrganizationService.create_organization(
            user=self.request.user,
            name=data['name'],
            business_type=data.get('business_type', 'boutique'),
            **{k: v for k, v in data.items() if k not in ['name', 'business_type']}
        )
        serializer.instance = organization

    def perform_destroy(self, instance):
        """Soft delete de l'organisation."""
        instance.soft_delete()

    @action(detail=True, methods=['post'])
    def switch(self, request, pk=None):
        """Change l'organisation active de l'utilisateur."""
        organization = self.get_object()
        
        # Vérifier que l'utilisateur est membre
        if not request.user.memberships.filter(
            organization=organization,
            is_active=True
        ).exists():
            return Response(
                {'error': 'Vous n\'êtes pas membre de cette organisation'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        request.user.active_organization = organization
        request.user.save(update_fields=['active_organization'])
        
        return Response({
            'message': 'Organisation active changée',
            'organization': OrganizationDetailSerializer(organization).data
        })

    @action(detail=True, methods=['get'], url_path='receipt-logo')
    def receipt_logo(self, request, pk=None):
        """
        Le logo à imprimer en tête des tickets, en dataURL PNG.

        Lisible par tout membre : c'est le caissier qui imprime. Sans logo,
        `{"path": null}` - et le ticket sort sans logo. Voir
        `apps/organizations/logo.py`.
        """
        return Response(logo_du_recu(self.get_object()))

    @action(detail=True, methods=['get'])
    def stats(self, request, pk=None):
        """Statistiques de l'organisation."""
        organization = self.get_object()
        
        from apps.products.models import Product
        from apps.contacts.models import Customer, Supplier
        from apps.sales.models import Sale
        from django.db.models import Sum, Count
        
        today = timezone.localdate()
        month_start = today.replace(day=1)
        
        stats = {
            'products': Product.objects.filter(
                organization=organization, is_deleted=False
            ).count(),
            'customers': Customer.objects.filter(
                organization=organization, is_deleted=False
            ).count(),
            'suppliers': Supplier.objects.filter(
                organization=organization, is_deleted=False
            ).count(),
            'members': organization.memberships.filter(is_active=True).count(),
            'branches': organization.branches.filter(is_deleted=False).count(),
            'sales_today': Sale.objects.filter(
                organization=organization,
                status='completed',
                sale_date__date=today
            ).aggregate(
                count=Count('id'),
                total=Sum('total')
            ),
            'sales_month': Sale.objects.filter(
                organization=organization,
                status='completed',
                sale_date__date__gte=month_start
            ).aggregate(
                count=Count('id'),
                total=Sum('total')
            )
        }
        
        return Response(stats)

    @action(detail=True, methods=['post'], url_path='reset-trial')
    def reset_trial(self, request, pk=None):
        """Efface les OPÉRATIONS d'un établissement d'essai. T8 du retour de test.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ TROIS VERROUS, ET IL EN FAUT TROIS.                                 │
        │                                                                      │
        │ 1. Le RÔLE : propriétaire seul. `OrganizationViewSet` ne porte que   │
        │    `IsAuthenticated` et borne par appartenance - un gérant atteint   │
        │    donc cette route, et le contrôle est fait ICI, explicitement.     │
        │ 2. L'ABONNEMENT doit être en essai. Un établissement en production   │
        │    porte des pièces comptables et le papier remis à ses clients.     │
        │ 3. La CONFIRMATION est le nom de l'établissement, saisi : un bouton  │
        │    derrière un simple « êtes-vous sûr » se presse par réflexe.       │
        └──────────────────────────────────────────────────────────────────────┘

        `POST {"dry_run": true}` rend les mêmes comptes SANS rien écrire : c'est
        ce que l'écran montre avant de demander la confirmation. Sur ce chemin,
        la confirmation n'est pas exigée - on ne fait que compter.
        """
        organization = self.get_object()

        membership = OrganizationMembership.objects.filter(
            organization=organization, user=request.user, is_active=True
        ).first()
        if membership is None or membership.role != OrganizationMembership.Role.OWNER:
            return Response(
                {'detail': "Seul le propriétaire peut remettre un essai à zéro."},
                status=status.HTTP_403_FORBIDDEN,
            )

        a_blanc = bool(request.data.get('dry_run'))
        # Un aperçu ne demande pas la confirmation : il ne détruit rien, et
        # l'exiger obligerait à taper le nom pour simplement regarder.
        confirmation = (
            organization.name if a_blanc else request.data.get('confirmation', '')
        )

        try:
            comptes = reset_trial_data(
                organization, confirmation=confirmation, dry_run=a_blanc
            )
        except RemiseAZeroRefusee as refus:
            # Refus DÉTERMINISTE : jamais un 500, et le message dit ce qu'on
            # attend - le nom à saisir, ou pourquoi l'essai est requis.
            return Response({'detail': str(refus)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'dry_run': a_blanc,
            'deleted': comptes,
            'total': sum(comptes.values()),
            # Ce qui RESTE est la moitié du contrat : un marchand qui remet son
            # essai à zéro veut refaire ses ventes, pas resaisir son catalogue.
            'kept': GARDES_PAR_LA_REMISE_A_ZERO,
        })

    @action(detail=True, methods=['get'])
    def dashboard(self, request, pk=None):
        """Statistiques complètes pour le dashboard avec données d'évolution."""
        from django.core.cache import cache
        from django.db.models import Sum, Count, Avg, F, DecimalField
        from django.db.models.functions import TruncDate, TruncWeek, TruncMonth, Coalesce
        from decimal import Decimal
        from apps.products.models import Product
        from apps.contacts.models import Customer, Supplier
        from apps.sales.models import Sale, SaleItem, SaleReturn, Payment
        from apps.inventory.models import Stock
        from apps.cashbook.services import primary_sum
        from apps.reports import benefice
        from apps.settings.services import CurrencyService
        from apps.core.warehouse_scope import (
            LECTURE,
            assert_user_allowed_for_membership,
            borner_visibilite,
            etendue_de_la_requete,
            exiger_entrepot_lisible,
            filter_queryset_by_warehouse_ids,
            membership_for_organization,
        )

        organization = self.get_object()
        period = request.query_params.get('period', 'month')  # day, week, month, year

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE MEMBERSHIP SE RÉSOUT PAR L'URL, PAS PAR L'EN-TÊTE.           │
        # │                                                                  │
        # │ `getDashboardStats` du back-office ne pose que `Authorization` : │
        # │ sans `X-Organization-ID`, `_get_membership` rend `None`, et      │
        # │ `borner_visibilite(qs, None, ...)` rend le                       │
        # │ queryset INTACT. Brancher le helper habituel laisserait donc ce  │
        # │ tableau de bord ouvert à tous, tout en faisant passer un test    │
        # │ qui, lui, envoie l'en-tête.                                      │
        # └──────────────────────────────────────────────────────────────────┘
        membership = membership_for_organization(request, organization)
        if membership is None:
            # `get_queryset` borne déjà aux organisations du demandeur, donc le
            # cas est théorique. Raison de plus pour qu'il échoue BRUYAMMENT :
            # un périmètre qu'on ne sait pas résoudre n'est pas « aucun
            # périmètre », c'est un refus.
            return Response(
                {'detail': "Vous n'êtes pas membre de cette organisation."},
                status=status.HTTP_403_FORBIDDEN,
            )

        entrepot_voulu = request.query_params.get('warehouse') or None
        utilisateur_voulu = request.query_params.get('user') or None
        # Refuser, jamais ignorer : un entrepôt hors périmètre retiré en silence
        # rendrait un écran qui affiche « Entrepôt B » au-dessus des chiffres de A.
        if entrepot_voulu:
            exiger_entrepot_lisible(membership, entrepot_voulu)
        assert_user_allowed_for_membership(membership, utilisateur_voulu)
        # Le DÉFAUT du membre, sauf ce que la requête élargit : un caissier ne
        # voit que ses ventes, un membre « consulter tous » que ses entrepôts.
        etendue = etendue_de_la_requete(request)

        def borner_ventes(queryset):
            """Périmètre du rôle, puis filtre volontaire. Dans cet ordre."""
            queryset = borner_visibilite(
                queryset,
                membership,
                nature=LECTURE,
                etendue=etendue,
                warehouse_field='warehouse_id',
                author_field='sold_by',
                # Même tolérance que `SaleViewSet` pour les ventes anciennes sans
                # entrepôt, donc mêmes chiffres des deux côtés.
                include_null_warehouse=True,
            )
            # ⚠ Le filtre VOLONTAIRE n'hérite pas du `| isnull` ci-dessus : sinon
            # les mêmes ventes sans entrepôt entreraient dans le total de CHAQUE
            # dépôt, et la somme des dépôts dépasserait le total.
            if entrepot_voulu:
                queryset = queryset.filter(warehouse_id=entrepot_voulu)
            if utilisateur_voulu:
                queryset = queryset.filter(sold_by_id=utilisateur_voulu)
            return queryset

        def borner_stocks(queryset):
            """Le stock n'a pas d'auteur : l'utilisateur voulu y est IGNORÉ.

            Rendre `.none()` ferait lire « aucun stock » parce qu'un filtre
            d'un autre écran a traîné, ce qui se lit comme une perte de données.
            """
            queryset = filter_queryset_by_warehouse_ids(
                queryset, membership, nature=LECTURE, etendue=etendue
            )
            if entrepot_voulu:
                queryset = queryset.filter(warehouse_id=entrepot_voulu)
            return queryset

        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE PÉRIMÈTRE ENTRE DANS LA CLÉ DE CACHE, SINON LE CORRECTIF EST │
        # │ PIRE QUE LE MAL.                                                 │
        # │                                                                  │
        # │ Le payload est partagé 60 s. Sans cette clé, un caissier lirait  │
        # │ le total du propriétaire SOUS L'ÉTIQUETTE « vos ventes » - une   │
        # │ fuite plus trompeuse que celle qu'on vient de fermer.            │
        # │                                                                  │
        # │ La clé se bâtit sur le périmètre EFFECTIF, jamais sur les        │
        # │ paramètres bruts : `?warehouse=` vide et l'absence de paramètre   │
        # │ donneraient sinon deux clés pour une seule réponse. Et elle se   │
        # │ condense : vingt entrepôts à 36 caractères dépassent la limite   │
        # │ de 250 caractères d'une clé memcached.                           │
        # └──────────────────────────────────────────────────────────────────┘
        # Le droit aux finances entre aussi dans la clé. `_cle_de_perimetre`
        # porte déjà le compte et ses permissions effectives (donc
        # `finances.view`) : ce drapeau est un SECOND verrou, et le retirer ne
        # fait tomber aucun test (mesuré). Il reste pour que le jour où
        # l'empreinte cesserait de porter les permissions, un payload portant
        # le bénéfice ne soit jamais servi à qui ne le lit pas.
        voit = voit_finances_membre(membership)
        cache_key = (
            f"vf:dash:{organization.id}:{period}:f{int(voit)}:"
            f"{_cle_de_perimetre(membership, entrepot_voulu, utilisateur_voulu, etendue)}"
        )
        cached_payload = cache.get(cache_key)
        if cached_payload is not None:
            return Response(cached_payload)

        today = timezone.localdate()

        # Les quatre périodes sont GLISSANTES et donc emboîtées : voir
        # `_periode_glissante`, qui porte la règle et le motif.
        current_start, previous_start, previous_end = _periode_glissante(period, today)

        # Devise de lecture de TOUT cet écran. Chaque montant y est converti au
        # taux figé sur sa vente : voir l'encadré sur `primary_sum` plus bas.
        primary_currency = CurrencyService.primary_code(organization)
        
        # Ventes période actuelle
        current_sales = borner_ventes(Sale.objects.filter(
            organization=organization,
            status__in=benefice.STATUTS_VENDUS,
            is_deleted=False,
            sale_date__date__gte=current_start,
            sale_date__date__lte=today
        ))
        
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE TABLEAU DE BORD EST UN ÉCRAN EN DEVISE PRINCIPALE.            │
        # │                                                                  │
        # │ Il sommait `Sum('total')` sans regarder `currency` : sur un       │
        # │ établissement qui facture en francs ET en dollars, il ajoutait    │
        # │ 107 000 à 50 et affichait 107 050 sous le symbole de la           │
        # │ principale, `CurrencyProvider` l'ayant posé pour tout le          │
        # │ back-office. Le chiffre n'existait pas, et rien ne le signalait.  │
        # │                                                                  │
        # │ `primary_sum` multiplie par `exchange_rate`, le taux FIGÉ sur la  │
        # │ vente au moment où elle a été faite. Jamais le taux du jour : un  │
        # │ tableau de bord dont les chiffres d'hier bougent avec le cours    │
        # │ n'est pas relisable, et le marchand ne saurait pas lequel croire. │
        # │                                                                  │
        # │ LE COÛT, LUI, N'EST PAS CONVERTI. `SaleItem.cost_price` vient de  │
        # │ `product.cost_price` ou du FIFO, et le catalogue n'a pas de       │
        # │ devise : il est DÉJÀ en principale. Lui appliquer le taux d'une   │
        # │ vente en francs le diviserait par deux mille huit cents, et la    │
        # │ marge affichée passerait de 40 % à 100 %.                         │
        # │                                                                  │
        # │ Le livre de caisse, lui, RESTE multi-devise : il rend la réalité  │
        # │ physique du tiroir, où les liasses ne se mélangent pas.           │
        # └──────────────────────────────────────────────────────────────────┘
        #
        # DEUX agrégats, et c'est OBLIGATOIRE : mêler dans un seul `aggregate`
        # un `Sum` sur la vente et un `Sum` sur `items__…` fait joindre les
        # lignes, et chaque vente est alors comptée UNE FOIS PAR LIGNE. Mesuré
        # sur un mois réel : `Sum('total')` seul rendait 107 356,40, la même
        # somme jointe rendait 217 227,70, soit un facteur 2,02 pour 22 lignes
        # réparties sur 12 ventes. Le chiffre d'affaires ET le nombre de ventes
        # étaient donc gonflés, et le bénéfice avec eux puisqu'il vaut ce total
        # moins un coût, lui correct : la marge affichée passait de 28,4 % à
        # 64,6 %. Un marchand décide sur ce chiffre.
        current_stats = current_sales.aggregate(
            total_sales=primary_sum('total'),
            count=Count('id'),
        )
        current_stats.update(
            SaleItem.objects.filter(sale__in=current_sales).aggregate(
                units_sold=Sum('quantity'),
            )
        )
        
        # Ventes période précédente
        previous_sales = borner_ventes(Sale.objects.filter(
            organization=organization,
            status__in=benefice.STATUTS_VENDUS,
            is_deleted=False,
            sale_date__date__gte=previous_start,
            sale_date__date__lte=previous_end
        ))
        
        # Même séparation pour la période précédente : sans elle, la VARIATION
        # comparerait un total gonflé à un autre, avec des facteurs de jointure
        # différents selon le nombre de lignes de chaque période.
        previous_stats = previous_sales.aggregate(
            total_sales=primary_sum('total'),
            count=Count('id'),
        )
        previous_stats.update(
            SaleItem.objects.filter(sale__in=previous_sales).aggregate(
                units_sold=Sum('quantity'),
            )
        )
        
        # Calcul des variations
        def calc_variation(current, previous):
            if not previous or previous == 0:
                return 100 if current else 0
            return round(((current - previous) / previous) * 100, 1)
        
        # Le produit d'un montant par un taux à douze décimales en rend autant :
        # on arrête à deux, comme tout montant affiché. Le calcul, lui, s'est
        # fait en pleine précision.
        def en_principale(montant):
            return (montant or Decimal('0')).quantize(Decimal('0.01'))

        current_total = en_principale(current_stats['total_sales'])
        previous_total = en_principale(previous_stats['total_sales'])
        current_count = current_stats['count'] or 0
        previous_count = previous_stats['count'] or 0
        current_units = current_stats['units_sold'] or 0
        previous_units = previous_stats['units_sold'] or 0
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE BÉNÉFICE BRUT DU TABLEAU DE BORD EST CELUI DES RAPPORTS.      │
        # │                                                                  │
        # │ Il valait le CA TTC moins le coût des seules ventes RÉGLÉES,     │
        # │ sans repli sur le coût du catalogue : la TVA gonflait la marge,  │
        # │ une vente à crédit n'y entrait pas, une ligne sans coût comptait │
        # │ pour cent pour cent, et un retour ne s'en retirait jamais. Le    │
        # │ même mot désignait deux chiffres d'un écran à l'autre. Il vient  │
        # │ désormais du module `apps/reports/benefice.py`, comme les        │
        # │ Rapports, et une dépense ne le touche jamais.                    │
        # └──────────────────────────────────────────────────────────────────┘
        # Le propriétaire seul le lit (`apps/core/finances.py`) : pour un autre
        # membre, ni les retours ni le coût des articles ne sont même lus.
        brut = None
        if voit:
            retours_de_la_periode = benefice.detail_des_retours(
                benefice.retours_de_la_fenetre(
                    SaleReturn.objects.filter(
                        organization=organization,
                        original_sale__in=borner_ventes(Sale.objects.filter(
                            organization=organization,
                            status__in=benefice.STATUTS_VENDUS,
                            is_deleted=False,
                        )).order_by().values('id'),
                    ),
                    current_start, today,
                )
            )
            brut = benefice.brut(
                benefice.chiffres_des_ventes(current_sales), retours_de_la_periode,
            )
        
        # Clients
        total_customers = Customer.objects.filter(
            organization=organization, is_deleted=False
        ).count()
        
        new_customers_current = Customer.objects.filter(
            organization=organization,
            is_deleted=False,
            created_at__date__gte=current_start
        ).count()
        
        new_customers_previous = Customer.objects.filter(
            organization=organization,
            is_deleted=False,
            created_at__date__gte=previous_start,
            created_at__date__lte=previous_end
        ).count()
        
        # Données pour le graphique d'évolution des ventes. L'année groupe par
        # MOIS (elle en couvre douze, d'où le départ au 1er d'un mois dans
        # `_periode_glissante`), tout le reste par jour. Les trois branches
        # d'origine écrivaient la même requête à deux détails près, dont un
        # commentaire annonçant des heures que `TruncDate` ne produisait pas.
        troncature = TruncMonth('sale_date') if period == 'year' else TruncDate('sale_date')
        sales_evolution = current_sales.annotate(
            period=troncature
        ).values('period').annotate(
            total=primary_sum('total'),
            count=Count('id')
        ).order_by('period')
        
        # Formater les données d'évolution
        evolution_data = []
        for item in sales_evolution:
            evolution_data.append({
                'date': item['period'].isoformat() if item['period'] else None,
                'total': str(en_principale(item['total'])),
                'count': item['count'] or 0
            })
        
        # Top produits vendus. `packages_sold` cumule les contenants réellement
        # facturés : « 10 casiers + 5 bouteilles » se lit tout autrement que
        # « 245 unités » quand il s'agit de décider d'un réassort.
        top_products = SaleItem.objects.filter(
            sale__in=current_sales
        ).values(
            'product__id', 'product__name', 'product__sku',
            'product__selling_mode', 'product__units_per_package',
            'product__unit__name', 'product__packaging_unit__name',
        ).annotate(
            quantity_sold=Sum('quantity'),
            packages_sold=Coalesce(
                Sum('package_quantity'), Decimal('0'), output_field=DecimalField()
            ),
            packaged_units=Coalesce(
                Sum(F('package_quantity') * F('packaging_factor')),
                Decimal('0'), output_field=DecimalField(),
            ),
            # Le taux de la LIGNE : celle annoncée dans une autre devise que
            # sa facture porte le sien, les autres prennent celui de la vente.
            total_revenue=Coalesce(
                Sum(F('total') * benefice.taux_de_ligne_expr()),
                Decimal('0'),
                output_field=DecimalField(max_digits=24, decimal_places=6),
            )
        ).order_by('-quantity_sold')[:10]
        
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ `Payment.amount` EST DÉJÀ DANS LA DEVISE DE LA VENTE.            │
        # │                                                                  │
        # │ Ce n'est PAS le billet reçu : celui-là est `tendered_amount`,     │
        # │ exprimé dans `Payment.currency`, et c'est lui qui entre           │
        # │ physiquement au tiroir. Pour ramener un règlement en principale,  │
        # │ le taux qui compte est donc celui de la VENTE, pas celui du       │
        # │ règlement (qui, lui, convertit le billet vers la facture).        │
        # └──────────────────────────────────────────────────────────────────┘
        paiements_periode = Payment.objects.filter(
            sale__in=current_sales,
            status='completed'
        )
        reglement_converti = Coalesce(
            Sum(F('amount') * F('sale__exchange_rate')),
            Decimal('0'),
            output_field=DecimalField(max_digits=24, decimal_places=6),
        )

        # Ventes par méthode de paiement
        by_payment_method = paiements_periode.values(
            'payment_method__name'
        ).annotate(
            total=reglement_converti,
            count=Count('id')
        ).order_by('-total')

        # Encaissements par DEVISE du billet reçu. C'est la question première
        # d'un établissement multi-devise - « en quelle monnaie l'argent est
        # entré » - et elle ne se lit nulle part ailleurs sur cet écran, qui est
        # tout entier converti. La PART se calcule sur le montant converti, sans
        # quoi 7 728 FC et 132 775 $ ne seraient pas comparables et l'anneau
        # mentirait ; le montant natif, lui, est celui que le caissier a compté.
        #
        # `tendered_amount` est nullable pour compatibilité : les anciennes
        # lignes mono-devise sont backfillées à `amount`, et le repli n'est juste
        # que dans ce cas précis - devise du règlement égale à celle de la vente.
        by_currency = paiements_periode.values('currency').annotate(
            native_total=Coalesce(
                Sum(Coalesce(F('tendered_amount'), F('amount'))),
                Decimal('0'),
                output_field=DecimalField(max_digits=24, decimal_places=6),
            ),
            primary_total=reglement_converti,
            count=Count('id'),
        ).order_by('-primary_total')
        
        # Stock bas
        from apps.inventory.assortiment import q_ligne_disponible

        low_stock_count = borner_stocks(Stock.objects.filter(
            q_ligne_disponible(),
            organization=organization,
            quantity__lte=F('product__reorder_point'),
            product__track_inventory=True,
            product__is_deleted=False
        )).count()
        
        # Valeur totale du stock - agrégée en base (une seule requête) au lieu de
        # charger tous les stocks en mémoire et sommer en Python. La règle de
        # coût unitaire vit dans `Stock.unit_cost_expression()` : elle était
        # recopiée ici, et `reports/summary` en appliquait une troisième,
        # différente. Un même stock s'affichait donc à deux valeurs.
        #
        # Les deux valeurs, au prix d'achat et au prix de vente, en UN agrégat,
        # et pour le propriétaire seul.
        valeurs_stock = Stock.totaux_valorises(
            borner_stocks(Stock.objects.filter(
                organization=organization,
                product__is_deleted=False,
            ))
        ) if voit else None

        payload = {
            'cards': {
                'total_sales': {
                    'value': str(current_total),
                    'variation': calc_variation(float(current_total), float(previous_total)),
                    'previous': str(previous_total)
                },
                'total_customers': {
                    'value': total_customers,
                    'new_count': new_customers_current,
                    'variation': calc_variation(new_customers_current, new_customers_previous)
                },
                'units_sold': {
                    'value': current_units,
                    'variation': calc_variation(current_units, previous_units),
                    'previous': previous_units
                },
                # Le bénéfice BRUT, avant charges : ventes HT nettes des
                # retours, moins le coût des articles vendus. `margin` est
                # rapportée au CA HT net, et `null` sans CA.
                #
                # ⚠ `null` ENTIER hors propriétaire : la carte disparaît.
                'gross_profit': {
                    'value': str(brut['brut']),
                    'margin': (
                        None if brut['marge_brute'] is None
                        else round(float(brut['marge_brute']), 1)
                    ),
                    'revenue_ht': str(brut['ca_net']),
                    'returns_count': brut['nombre_retours'],
                    'lines_without_cost': brut['lignes_sans_cout'],
                } if brut is not None else None,
            },
            'charts': {
                'sales_evolution': evolution_data,
                'by_payment_method': [
                    {
                        'name': p['payment_method__name'] or 'Non défini',
                        'value': str(en_principale(p['total'])),
                        'count': p['count'],
                    }
                    for p in by_payment_method
                ],
                'by_currency': [
                    {
                        'code': c['currency'] or primary_currency,
                        'native_total': str(en_principale(c['native_total'])),
                        'primary_total': str(en_principale(c['primary_total'])),
                        'count': c['count'],
                    }
                    for c in by_currency
                ],
                'top_products': [
                    _dashboard_top_product(p) for p in top_products
                ]
            },
            'inventory': {
                'low_stock_count': low_stock_count,
                # Nulles hors propriétaire (`apps/core/finances.py`).
                'stock_value': str(valeurs_stock['achat']) if valeurs_stock else None,
                'stock_sale_value': str(valeurs_stock['vente']) if valeurs_stock else None,
            },
            'period': period,
            # La devise de lecture de tout l'écran. Exposée plutôt que devinée :
            # le frontend étiquetterait sinon des montants convertis avec le
            # symbole que son contexte porte, sans jamais savoir s'ils le sont.
            'currency': primary_currency,
            'date_range': {
                'start': current_start.isoformat(),
                'end': today.isoformat()
            }
        }

        cache.set(cache_key, payload, timeout=60)
        return Response(payload)


# =============================================================================
# MEMBERSHIP VIEWSET
# =============================================================================

class OrganizationMembershipViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des membres d'organisation.
    
    Hiérarchie des rôles :
    - owner (Admin) peut gérer : manager, stock_keeper, cashier
    - manager (Gérant) peut gérer : stock_keeper, cashier
    - stock_keeper et cashier ne peuvent gérer personne
    
    Endpoints:
    - GET /memberships/ : Liste des membres
    - POST /memberships/ : Ajouter un membre existant (par email)
    - POST /memberships/create_user/ : Créer un nouvel utilisateur + l'ajouter
    - GET /memberships/{id}/ : Détail d'un membre
    - PUT/PATCH /memberships/{id}/ : Modifier le rôle / activer/désactiver
    - DELETE /memberships/{id}/ : Retirer un membre
    """
    
    queryset = OrganizationMembership.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ['role', 'is_active']
    search_fields = ['user__email', 'user__first_name', 'user__last_name']
    ordering = ['user__email']
    
    select_related_fields = ['user', 'organization', 'invited_by']
    
    action_permissions = {
        'list': 'users.view',
        'retrieve': 'users.view',
        'create': 'users.create',
        'create_user': 'users.create',
        'update': 'users.edit',
        'partial_update': 'users.edit',
        'destroy': 'users.deactivate',
        'manage_permissions': 'users.edit',
        'reset_password': 'users.edit',
        # Ouvert à TOUT membre : c'est le rôle, et non une permission, qui
        # décide de ce que `build_team_payload` rend. Voir `team()` plus bas.
        'team': '*',
    }

    @action(detail=False, methods=['get'])
    def team(self, request):
        """
        `GET /api/v1/memberships/team/`

        L'équipe pour un filtre « Utilisateur », côté back-office.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ POURQUOI PAS `GET /memberships/` TOUT COURT.                        │
        │                                                                      │
        │ La liste exige `users.view`, accordé au seul propriétaire et au      │
        │ gérant. Or la règle donne le filtre utilisateur au MAGASINIER aussi, │
        │ qui y recevrait donc 403 au chargement de chaque page. Ouvrir la     │
        │ liste complète pour autant lui livrerait emails, permissions         │
        │ effectives et dernière connexion, dont il n'a aucun usage.           │
        │                                                                      │
        │ Cette action rend EXACTEMENT le payload de la session, par le même   │
        │ constructeur : deux surfaces, un seul corps.                         │
        └──────────────────────────────────────────────────────────────────────┘

        Un caissier reçoit `{'visible': False, 'members': []}` : ses deux
        filtres sont verrouillés sur lui-même, la liste ne lui servirait à rien.
        """
        from apps.users.devices import build_team_payload

        organization = self.get_organization()
        membership = _get_membership(request)
        return Response(build_team_payload(organization, membership))

    def get_serializer_class(self):
        if self.action == 'create':
            return MembershipCreateSerializer
        elif self.action == 'create_user':
            return MemberCreateWithUserSerializer
        elif self.action in ['update', 'partial_update']:
            return MembershipUpdateSerializer
        return OrganizationMembershipSerializer

    def get_queryset(self):
        from apps.core.warehouse_scope import membership_targets_q, nature_de_la_requete

        queryset = super().get_queryset()
        organization = self.get_organization()
        if organization:
            queryset = queryset.filter(organization=organization).prefetch_related(
                'assigned_warehouses'
            )
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ UN GÉRANT NE GÈRE QUE SON ÉQUIPE.                                │
        # │                                                                  │
        # │ Il voyait, modifiait et désactivait les membres de toutes les    │
        # │ boutiques. Il ne voit plus que ceux qui partagent un de ses      │
        # │ entrepôts, plus le propriétaire ; en lecture, la case « consulter│
        # │ tous les entrepôts » lui ouvre l'équipe entière. Le prédicat est │
        # │ celui du sélecteur d'équipe : un seul corps, deux emplois.       │
        # └──────────────────────────────────────────────────────────────────┘
        demandeur = _get_membership(self.request)
        if demandeur is not None:
            cibles = membership_targets_q(
                demandeur, nature=nature_de_la_requete(self.request),
            )
            if cibles is not None:
                queryset = queryset.filter(cibles).distinct()
        return queryset

    def _check_role_hierarchy(self, request, target_role):
        """
        Vérifie que l'utilisateur courant peut gérer le rôle cible.
        Retourne (ok, error_response).
        """
        membership = _get_membership(request)
        if not membership:
            return False, Response(
                {'detail': "Vous n'êtes pas membre de cette organisation."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        if not membership.can_manage_role(target_role):
            return False, Response(
                {'detail': f"Vous n'avez pas la permission de gérer le rôle '{dict(OrganizationMembership.Role.choices).get(target_role, target_role)}'."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        return True, None

    def create(self, request, *args, **kwargs):
        """Ajoute un membre existant par email."""
        organization = self.get_organization()
        serializer = MembershipCreateSerializer(
            data=request.data,
            context={'organization': organization, 'demandeur': _get_membership(request)},
        )
        serializer.is_valid(raise_exception=True)
        
        email = serializer.validated_data['email']
        role = serializer.validated_data['role']
        warehouse_ids = serializer.validated_data['warehouse_ids']
        
        # Vérifier la hiérarchie des rôles
        ok, error = self._check_role_hierarchy(request, role)
        if not ok:
            return error
        
        # Empêcher de créer un owner
        if role == 'owner':
            return Response(
                {'detail': "Impossible de créer un autre administrateur principal."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            SubscriptionService.assert_can_add_user(organization)
        except ValidationError as e:
            return Response(e.detail, status=status.HTTP_400_BAD_REQUEST)

        # Chercher l'utilisateur
        from apps.users.models import User
        user = User.objects.filter(email=email).first()
        
        if not user:
            return Response(
                {'detail': "Aucun utilisateur trouvé avec cet email. Utilisez 'Créer un utilisateur' pour créer un nouveau compte."},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Vérifier s'il est déjà membre
        existing = OrganizationMembership.objects.filter(
            user=user, organization=organization
        ).first()
        if existing:
            if existing.is_active:
                return Response(
                    {'detail': "Cet utilisateur est déjà membre de l'organisation."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            # Réactiver le membre
            existing.role = role
            existing.is_active = True
            existing.save()
            PermissionService.assign_role_permissions(user, organization, role)
            OrganizationService.sync_membership_assigned_warehouses(
                existing, warehouse_ids, organization
            )
            return Response(
                OrganizationMembershipSerializer(existing).data,
                status=status.HTTP_200_OK
            )
        
        membership = OrganizationService.add_member(
            organization=organization,
            user=user,
            role=role,
            invited_by=request.user,
            warehouse_ids=warehouse_ids,
        )
        return Response(
            OrganizationMembershipSerializer(membership).data,
            status=status.HTTP_201_CREATED
        )

    @action(detail=False, methods=['post'], url_path='create-user')
    def create_user(self, request):
        """
        Crée un nouvel utilisateur et l'ajoute à l'organisation.
        L'admin peut créer manager, stock_keeper, cashier.
        Le gérant peut créer stock_keeper, cashier uniquement.
        """
        organization = self.get_organization()
        serializer = MemberCreateWithUserSerializer(
            data=request.data,
            context={'organization': organization, 'demandeur': _get_membership(request)},
        )
        serializer.is_valid(raise_exception=True)
        
        role = serializer.validated_data['role']
        warehouse_ids = serializer.validated_data['warehouse_ids']
        
        # Vérifier la hiérarchie des rôles
        ok, error = self._check_role_hierarchy(request, role)
        if not ok:
            return error
        
        # Empêcher de créer un owner
        if role == 'owner':
            return Response(
                {'detail': "Impossible de créer un autre administrateur principal."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            SubscriptionService.assert_can_add_user(organization)
        except ValidationError as e:
            return Response(e.detail, status=status.HTTP_400_BAD_REQUEST)

        # Créer l'utilisateur
        from apps.users.models import User
        from django.db import transaction
        
        with transaction.atomic():
            user = User.objects.create(
                email=serializer.validated_data['email'],
                first_name=serializer.validated_data['first_name'],
                last_name=serializer.validated_data['last_name'],
                phone=serializer.validated_data.get('phone', ''),
                is_active=True,
            )
            user.set_password(serializer.validated_data['password'])
            user.active_organization = organization
            user.save()
            
            membership = OrganizationService.add_member(
                organization=organization,
                user=user,
                role=role,
                invited_by=request.user,
                warehouse_ids=warehouse_ids,
            )
        
        return Response(
            OrganizationMembershipSerializer(membership).data,
            status=status.HTTP_201_CREATED
        )

    def update(self, request, *args, **kwargs):
        """Met à jour le rôle d'un membre."""
        membership = self.get_object()
        
        # Empêcher de modifier le owner
        if membership.role == 'owner':
            return Response(
                {'detail': "Impossible de modifier l'administrateur principal."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Empêcher de se modifier soi-même
        if membership.user == request.user:
            return Response(
                {'detail': "Vous ne pouvez pas modifier votre propre rôle."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        organization = self.get_organization()
        serializer = MembershipUpdateSerializer(
            data=request.data,
            context={
                'organization': organization,
                'membership': membership,
                'demandeur': _get_membership(request),
            },
        )
        serializer.is_valid(raise_exception=True)
        
        new_role = serializer.validated_data.get('role', membership.role)
        is_active = serializer.validated_data.get('is_active', membership.is_active)
        warehouse_ids = serializer.validated_data.get('warehouse_ids')
        extra_permissions = serializer.validated_data.get('extra_permissions')
        consulte_tout = serializer.validated_data.get('consult_all_warehouses')
        
        # Vérifier la hiérarchie pour le rôle actuel ET le nouveau rôle
        current_membership = _get_membership(request)
        if not current_membership:
            return Response(
                {'detail': "Vous n'êtes pas membre de cette organisation."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Vérifier qu'on peut gérer le rôle actuel du membre
        if not current_membership.can_manage_role(membership.role):
            return Response(
                {'detail': "Vous n'avez pas la permission de modifier cet utilisateur."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Vérifier qu'on peut attribuer le nouveau rôle
        if new_role != membership.role:
            if not current_membership.can_manage_role(new_role):
                return Response(
                    {'detail': f"Vous n'avez pas la permission d'attribuer le rôle '{dict(OrganizationMembership.Role.choices).get(new_role, new_role)}'."},
                    status=status.HTTP_403_FORBIDDEN
                )

        # ⚠ LA CASE AU SEUL PROPRIÉTAIRE : elle ouvre la lecture de TOUS les
        #   entrepôts, c'est-à-dire précisément ce que l'isolation ferme. Un
        #   gérant qui pourrait la cocher se l'ouvrirait par un subordonné.
        if (
            consulte_tout is not None
            and consulte_tout != membership.consult_all_warehouses
            and current_membership.role != OrganizationMembership.Role.OWNER
        ):
            return Response(
                {
                    'detail': "Seul le propriétaire peut ouvrir ou fermer la "
                              "consultation de tous les entrepôts.",
                    'code': 'reserve_au_proprietaire',
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if extra_permissions is not None:
            refuser_permissions_hors_portee(
                current_membership, membership, extra_permissions,
            )
        
        PermissionService.remove_all_permissions(membership.user, membership.organization)
        
        membership.role = new_role
        membership.is_active = is_active
        if extra_permissions is not None:
            membership.extra_permissions = extra_permissions
        if consulte_tout is not None:
            membership.consult_all_warehouses = consulte_tout
        membership.save()
        
        if is_active:
            PermissionService.assign_role_permissions(
                membership.user, membership.organization, new_role
            )

        if warehouse_ids is not None:
            OrganizationService.sync_membership_assigned_warehouses(
                membership, warehouse_ids, organization
            )
        
        return Response(OrganizationMembershipSerializer(membership).data)

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """Réinitialise le mot de passe d'un membre (admin / gérant selon hiérarchie).

        Réservé aux rôles qui peuvent gérer le membre cible (owner → tous ;
        gérant → magasinier/caissier). On ne réinitialise pas l'administrateur
        principal ni son propre compte (utiliser « changer mon mot de passe »).
        """
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError as DjangoValidationError

        membership = self.get_object()

        if membership.role == OrganizationMembership.Role.OWNER:
            return Response(
                {'detail': "Impossible de réinitialiser le mot de passe de l'administrateur principal."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if membership.user_id == request.user.id:
            return Response(
                {'detail': "Utilisez « changer mon mot de passe » pour votre propre compte."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        current_membership = _get_membership(request)
        if not current_membership or not current_membership.can_manage_role(membership.role):
            return Response(
                {'detail': "Vous n'avez pas la permission de gérer cet utilisateur."},
                status=status.HTTP_403_FORBIDDEN,
            )

        new_password = (request.data or {}).get('new_password') or ''
        try:
            validate_password(new_password, user=membership.user)
        except DjangoValidationError as exc:
            return Response({'new_password': list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        user = membership.user
        user.set_password(new_password)
        user.save(update_fields=['password'])

        # Invalide les refresh tokens en cours pour forcer une reconnexion.
        try:
            from rest_framework_simplejwt.token_blacklist.models import (
                OutstandingToken, BlacklistedToken,
            )
            for token in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=token)
        except Exception:
            pass  # token_blacklist non installé/migré : non bloquant

        from apps.users.models import UserActivity
        UserActivity.objects.create(
            user=request.user,
            organization=membership.organization,
            action=UserActivity.ActionType.UPDATE,
            resource_type='user',
            resource_id=str(user.id),
            details={'event': 'password_reset_by_admin', 'target_user_id': str(user.id)},
            ip_address=adresse_client(request),
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
        )
        return Response({'detail': 'Mot de passe réinitialisé avec succès.'})

    @action(detail=True, methods=['get', 'patch'], url_path='permissions')
    def manage_permissions(self, request, pk=None):
        """
        GET: Retourne les permissions du membre (rôle, extra, effectives).
        PATCH: Met à jour les permissions additionnelles du membre.
        """
        membership = self.get_object()
        
        if request.method == 'GET':
            return Response({
                'role': membership.role,
                'role_display': membership.get_role_display(),
                'role_permissions': PermissionService.get_role_permissions(membership.role),
                'extra_permissions': membership.extra_permissions or [],
                'effective_permissions': PermissionService.get_effective_permissions(membership),
                'all_permissions': PermissionService.get_all_permissions(),
            })
        
        # PATCH: modifier les permissions additionnelles
        # Empêcher de modifier le owner
        if membership.role == 'owner':
            return Response(
                {'detail': "Impossible de modifier les permissions de l'administrateur principal."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        current_membership = _get_membership(request)
        if not current_membership:
            return Response(
                {'detail': "Vous n'êtes pas membre de cette organisation."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Seuls owner et manager peuvent modifier les permissions
        if current_membership.role not in ['owner', 'manager']:
            return Response(
                {'detail': "Vous n'avez pas la permission de modifier les permissions."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Vérifier qu'on peut gérer le rôle du membre cible
        if not current_membership.can_manage_role(membership.role):
            return Response(
                {'detail': "Vous n'avez pas la permission de modifier cet utilisateur."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        serializer = MembershipPermissionsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        refuser_permissions_hors_portee(
            current_membership, membership, serializer.validated_data['extra_permissions'],
        )
        
        membership.extra_permissions = serializer.validated_data['extra_permissions']
        membership.save(update_fields=['extra_permissions', 'updated_at'])
        
        return Response({
            'role': membership.role,
            'role_display': membership.get_role_display(),
            'role_permissions': PermissionService.get_role_permissions(membership.role),
            'extra_permissions': membership.extra_permissions,
            'effective_permissions': PermissionService.get_effective_permissions(membership),
        })

    def destroy(self, request, *args, **kwargs):
        """Retire un membre de l'organisation."""
        membership = self.get_object()
        
        # Empêcher de retirer le owner
        if membership.role == 'owner':
            return Response(
                {'detail': "Impossible de retirer l'administrateur principal."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Empêcher de se retirer soi-même
        if membership.user == request.user:
            return Response(
                {'detail': "Vous ne pouvez pas vous retirer vous-même."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Vérifier la hiérarchie
        current_membership = _get_membership(request)
        if current_membership and not current_membership.can_manage_role(membership.role):
            return Response(
                {'detail': "Vous n'avez pas la permission de retirer cet utilisateur."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        OrganizationService.remove_member(membership.organization, membership.user)
        
        return Response(status=status.HTTP_204_NO_CONTENT)


# =============================================================================
# BRANCH VIEWSET
# =============================================================================

class BranchViewSet(TenantViewSetMixin, AuditMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des branches/succursales.
    
    Endpoints:
    - GET /branches/ : Liste des branches
    - POST /branches/ : Créer une branche
    - GET /branches/{id}/ : Détail d'une branche
    - PUT/PATCH /branches/{id}/ : Modifier une branche
    - DELETE /branches/{id}/ : Supprimer une branche
    """
    
    queryset = Branch.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasActiveSubscription, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ['is_active', 'is_main']
    search_fields = ['name', 'code', 'city']
    ordering = ['name']
    
    select_related_fields = ['manager']
    
    action_permissions = {
        'list': 'organization.view',
        'retrieve': 'organization.view',
        'create': 'organization.edit',
        'update': 'organization.edit',
        'partial_update': 'organization.edit',
        'destroy': 'organization.edit',
    }

    def get_serializer_class(self):
        if self.action == 'list':
            return BranchListSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return BranchCreateSerializer
        return BranchDetailSerializer

    def perform_create(self, serializer):
        """Vérifie les limites d'abonnement avant création."""
        organization = self.get_organization()
        SubscriptionService.assert_can_add_branch(organization)
        serializer.save(organization=organization)


# =============================================================================
# INVITATION VIEWSET
# =============================================================================

class OrganizationInvitationViewSet(TenantViewSetMixin, viewsets.ModelViewSet):
    """
    ViewSet pour la gestion des invitations.
    
    Endpoints:
    - GET /invitations/ : Liste des invitations
    - POST /invitations/ : Créer une invitation
    - DELETE /invitations/{id}/ : Annuler une invitation
    - POST /invitations/{id}/resend/ : Renvoyer une invitation
    """
    
    queryset = OrganizationInvitation.objects.all()
    permission_classes = [IsAuthenticated, IsTenantMember, HasPermission]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ['status', 'role']
    search_fields = ['email']
    ordering = ['-created_at']
    
    select_related_fields = ['organization', 'invited_by']
    
    action_permissions = {
        'list': 'users.view',
        'retrieve': 'users.view',
        'create': 'users.create',
        'destroy': 'users.deactivate',
        'resend': 'users.create',
        # Une invitation se renvoie (`resend`) ou s'annule (`destroy`). La
        # modifier changerait le rôle promis à une adresse déjà prévenue.
        'update': DENY,
        'partial_update': DENY,
    }

    def get_serializer_class(self):
        if self.action == 'create':
            return InvitationCreateSerializer
        return OrganizationInvitationSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        organization = self.get_organization()
        if organization:
            queryset = queryset.filter(organization=organization)
        return queryset

    def create(self, request, *args, **kwargs):
        """Crée une nouvelle invitation."""
        serializer = InvitationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        organization = self.get_organization()
        email = serializer.validated_data['email']
        role = serializer.validated_data['role']
        
        # Vérifier si déjà membre
        from apps.users.models import User
        user = User.objects.filter(email=email).first()
        if user and organization.memberships.filter(user=user, is_active=True).exists():
            return Response(
                {'error': 'Cet utilisateur est déjà membre'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Vérifier si invitation en cours
        existing = OrganizationInvitation.objects.filter(
            organization=organization,
            email=email,
            status='pending'
        ).first()
        
        if existing:
            return Response(
                {'error': 'Une invitation est déjà en cours pour cet email'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            SubscriptionService.assert_can_add_user(organization)
        except ValidationError as e:
            return Response(e.detail, status=status.HTTP_400_BAD_REQUEST)
        
        invitation = OrganizationInvitation.objects.create(
            organization=organization,
            email=email,
            role=role,
            token=secrets.token_urlsafe(32),
            invited_by=request.user,
            expires_at=timezone.now() + timedelta(days=7)
        )

        from apps.core.email_service import send_invitation_email
        send_invitation_email(invitation)

        return Response(
            OrganizationInvitationSerializer(invitation).data,
            status=status.HTTP_201_CREATED
        )

    @action(detail=True, methods=['post'])
    def resend(self, request, pk=None):
        """Renvoie une invitation."""
        invitation = self.get_object()
        
        if invitation.status != 'pending':
            return Response(
                {'error': 'Cette invitation n\'est plus en attente'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Prolonger l'expiration
        invitation.expires_at = timezone.now() + timedelta(days=7)
        invitation.save()

        from apps.core.email_service import send_invitation_email
        send_invitation_email(invitation)

        return Response({'message': 'Invitation renvoyée'})
