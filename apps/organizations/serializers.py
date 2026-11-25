"""
Serializers DRF pour l'app Organizations.
"""
from django.core.files.storage import default_storage
from django.db import transaction
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from apps.settings.currency_validation import PRINCIPALE_FIGEE, valider_code_devise
from .logo import normaliser_logo
from .models import Organization, OrganizationMembership, Branch, OrganizationInvitation


def _get_max_sale_discount_percent(organization):
    """
    Plafond de remise RÉSOLU, tel que le serveur l'opposera à la vente.

    Exposé plutôt que déduit du champ `settings` brut, pour la même raison que
    `max_redemption_percent_ceiling` : la règle (valeur réglée, défaut à 50,
    plancher à 0, plafond à 100) vit dans `apps.sales.sale_validation` et nulle
    part ailleurs. La laisser reconstruire par chaque surface, c'est l'écrire
    trois fois et diverger au premier cas limite - le POS web la codait en dur
    à 50, et le terminal bornait à 100.

    Conséquence concrète des deux côtés : un marchand qui abaisse son plafond à
    20 voyait le comptoir accepter 45 %, puis le serveur refuser la vente
    ENTIÈRE, après l'annonce du prix au client.
    """
    from apps.sales.sale_validation import max_sale_discount_percent
    return max_sale_discount_percent(organization)


def _get_default_currency_info(organization):
    """Helper to get the primary currency info for an organization."""
    from apps.settings.models import OrganizationCurrency
    try:
        primary = OrganizationCurrency.objects.select_related('currency').get(
            organization=organization,
            is_primary=True
        )
        return {
            'code': primary.currency.code,
            'name': primary.currency.name,
            'symbol': primary.currency.symbol,
            'decimal_places': primary.currency.decimal_places,
        }
    except OrganizationCurrency.DoesNotExist:
        # Pas de ligne principale : on interroge la table avant d'abandonner.
        #
        # ⚠ Ce repli portait la même liste `{CDF, USD, EUR}` que
        # `CurrencyService.get_display_info`, mot pour mot, et avec le même
        # défaut : pour toute autre devise il rendait `symbol=code` et
        # `decimal_places=2`, donc un XAF s'affichait à deux décimales. Le client
        # tire ses décimales de ce champ : la faute se voyait au comptoir.
        from apps.settings.services import CurrencyService

        return CurrencyService.infos_par_code(organization.currency)


# =============================================================================
# ORGANIZATION SERIALIZERS
# =============================================================================

class OrganizationListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes d'organisations.

    Porte l'identité imprimable (adresse, téléphone, mentions légales) parce que
    c'est cette liste que consomme le front pour construire l'en-tête des reçus :
    le POS et le détail de vente alimentent leur contexte `organization` depuis
    `GET /organizations/`, puis lisent `organization.address` et
    `organization.phone`. Tant que ces champs manquaient ici, ils valaient
    `undefined` et tous les tickets sortaient avec le seul nom de la boutique.
    """

    business_type_display = serializers.CharField(
        source='get_business_type_display', read_only=True
    )
    members_count = serializers.SerializerMethodField()
    default_currency_info = serializers.SerializerMethodField()
    max_sale_discount_percent = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        fields = [
            'id', 'name', 'slug', 'business_type', 'business_type_display',
            'logo', 'email', 'phone', 'address', 'city', 'country',
            'tax_id', 'rccm', 'id_nat',
            'is_active', 'members_count', 'default_currency_info',
            'max_sale_discount_percent', 'created_at'
        ]
        read_only_fields = ['id', 'slug', 'created_at']

    def get_members_count(self, obj):
        return obj.memberships.filter(is_active=True).count()

    def get_default_currency_info(self, obj):
        return _get_default_currency_info(obj)

    @extend_schema_field(serializers.DecimalField(max_digits=5, decimal_places=2))
    def get_max_sale_discount_percent(self, obj):
        return _get_max_sale_discount_percent(obj)


class OrganizationDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'une organisation."""
    
    business_type_display = serializers.CharField(
        source='get_business_type_display', read_only=True
    )
    subscription_status = serializers.SerializerMethodField()
    default_currency_info = serializers.SerializerMethodField()
    max_sale_discount_percent = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        fields = [
            'id', 'name', 'slug', 'business_type', 'business_type_display',
            'logo', 'email', 'phone', 'address', 'city', 'country',
            'tax_id', 'rccm', 'id_nat',
            'currency', 'timezone', 'is_active',
            'settings', 'subscription_status', 'default_currency_info',
            'max_sale_discount_percent',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'slug', 'created_at', 'updated_at']

    def get_default_currency_info(self, obj):
        return _get_default_currency_info(obj)

    @extend_schema_field(serializers.DecimalField(max_digits=5, decimal_places=2))
    def get_max_sale_discount_percent(self, obj):
        return _get_max_sale_discount_percent(obj)

    def get_subscription_status(self, obj):
        subscription = obj.get_active_subscription()
        if subscription:
            return {
                'plan': subscription.plan.name,
                'status': subscription.status,
                'expires_at': subscription.current_period_end
            }
        return None


class OrganizationCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création d'organisation."""

    phone = serializers.CharField(
        max_length=20,
        required=True,
        allow_blank=False,
        trim_whitespace=True,
    )

    class Meta:
        model = Organization
        fields = [
            'id', 'name', 'business_type', 'logo',
            'email', 'phone', 'address', 'city', 'country',
            'tax_id', 'rccm', 'id_nat',
            'currency', 'timezone'
        ]
        read_only_fields = ['id']

    def validate_currency(self, value):
        """Même règle qu'à l'inscription : la table `Currency` fait autorité.

        ⚠ `POST /organizations/` est une SECONDE PORTE du même acte, et elle
        appelle le même service. C'est aussi la seule qui pouvait encore
        atteindre le repli de `OrganizationService.create_organization`, lequel
        FABRIQUAIT une devise au symbole et aux décimales faux pour un code
        inconnu. La laisser libre gardait vivante, sur la porte voisine, la
        classe de défaut que l'inscription vient de fermer.
        """
        return valider_code_devise(value)

    def validate_logo(self, value):
        """Même normalisation qu'à la modification : seconde porte du même champ.

        Sans elle, un logo posé à la création gardait son format et sa taille
        d'origine, et le nom NEUF qui sert de clé de cache aux deux clients
        n'était pas garanti (`apps/organizations/logo.py`).
        """
        return normaliser_logo(value)


class OrganizationUpdateSerializer(serializers.ModelSerializer):
    """Serializer pour la mise à jour d'organisation."""
    
    class Meta:
        model = Organization
        fields = [
            'name', 'business_type', 'logo',
            'email', 'phone', 'address', 'city', 'country',
            'tax_id', 'rccm', 'id_nat',
            'currency', 'timezone', 'settings'
        ]

    def validate_currency(self, value):
        """
        La devise principale se choisit à la création, et ne change plus.

        ┌──────────────────────────────────────────────────────────────────────┐
        │ UN `PATCH` LA CHANGEAIT, ET IL CASSAIT L'ÉTABLISSEMENT EN SILENCE.   │
        │                                                                      │
        │ Il écrivait `Organization.currency`, que lit                         │
        │ `CurrencyService.primary_code`, sans toucher la ligne                │
        │ `OrganizationCurrency` `is_primary`, que lisent                      │
        │ `get_primary_currency` et `get_display_info` : les ventes nouvelles  │
        │ prenaient le nouveau code au taux 1 pendant que l'affichage et les   │
        │ décimales restaient sur l'ancienne principale. Les deux clients      │
        │ promettaient déjà l'inverse (« ne pourra plus être modifiée après la │
        │ création »).                                                         │
        └──────────────────────────────────────────────────────────────────────┘

        ⚠ RENVOYER LA MÊME DEVISE N'EST PAS UN REFUS : un formulaire qui renvoie
          tout ce qu'il a lu ne doit pas échouer. Seul un CHANGEMENT est refusé,
          et nommé, plutôt qu'ignoré en silence - un champ en lecture seule
          rendrait 200, et le client croirait avoir changé de monnaie.
        """
        code = valider_code_devise(value)
        if self.instance is not None and code != self.instance.currency:
            raise serializers.ValidationError(PRINCIPALE_FIGEE)
        return code

    def validate_logo(self, value):
        """
        Le logo réécrit en PNG d'au plus 600 px, sous un nom neuf.

        Voir `apps/organizations/logo.py` : c'est ce qui permet aux deux clients
        d'imprimer sans jamais deviner un format, et de garder le logo en cache
        sous son nom.
        """
        return normaliser_logo(value)

    def update(self, instance, validated_data):
        """
        L'ancien fichier part au COMMIT, jamais avant.

        Supprimé avant, un échec de l'écriture laisserait la fiche pointer vers
        un fichier effacé : le logo disparaîtrait des tickets sans qu'aucune
        erreur ne le dise.
        """
        ancien = instance.logo.name if instance.logo else ''
        instance = super().update(instance, validated_data)
        nouveau = instance.logo.name if instance.logo else ''
        if 'logo' in validated_data and ancien and ancien != nouveau:
            # ⚠ `robust=True` : la fiche est DÉJÀ écrite quand le rappel part.
            # Sans lui, un stockage qui refuse la suppression (S3 indisponible)
            # ferait répondre 500 à un envoi réussi, et le marchand le referait.
            # Un fichier orphelin vaut mieux qu'une erreur qui ment.
            transaction.on_commit(lambda: default_storage.delete(ancien), robust=True)
        return instance


# =============================================================================
# MEMBERSHIP SERIALIZERS
# =============================================================================

class AssignedWarehouseMiniSerializer(serializers.Serializer):
    """Lecture seule pour les entrepôts assignés."""

    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True)
    code = serializers.CharField(read_only=True)


class OrganizationMembershipSerializer(serializers.ModelSerializer):
    """Serializer pour les membres d'organisation."""

    user_id = serializers.UUIDField(source='user.id', read_only=True)
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_name = serializers.CharField(source='user.full_name', read_only=True)
    user_first_name = serializers.CharField(source='user.first_name', read_only=True)
    user_last_name = serializers.CharField(source='user.last_name', read_only=True)
    user_phone = serializers.CharField(source='user.phone', read_only=True)
    user_avatar = serializers.ImageField(source='user.avatar', read_only=True)
    user_is_active = serializers.BooleanField(source='user.is_active', read_only=True)
    user_last_login = serializers.DateTimeField(source='user.last_login', read_only=True)
    role_display = serializers.CharField(source='get_role_display', read_only=True)
    invited_by_name = serializers.CharField(source='invited_by.full_name', read_only=True)
    warehouse_access = serializers.SerializerMethodField()
    assigned_warehouses = serializers.SerializerMethodField()
    role_permissions = serializers.SerializerMethodField()
    effective_permissions = serializers.SerializerMethodField()

    class Meta:
        model = OrganizationMembership
        fields = [
            'id', 'user', 'user_id', 'user_email', 'user_name',
            'user_first_name', 'user_last_name', 'user_phone',
            'user_avatar', 'user_is_active', 'user_last_login',
            'role', 'role_display', 'is_active',
            'invited_by', 'invited_by_name', 'joined_at',
            'warehouse_access', 'assigned_warehouses',
            'consult_all_warehouses',
            'extra_permissions', 'role_permissions', 'effective_permissions',
        ]
        # ⚠ `consult_all_warehouses` en LECTURE ici : il ne s'écrit que par
        #   `MembershipUpdateSerializer`, et par le seul propriétaire.
        read_only_fields = ['id', 'joined_at', 'consult_all_warehouses']

    def get_warehouse_access(self, obj):
        if obj.role == OrganizationMembership.Role.OWNER:
            return 'all'
        return 'restricted'

    def get_assigned_warehouses(self, obj):
        if obj.role == OrganizationMembership.Role.OWNER:
            return []
        qs = obj.assigned_warehouses.filter(is_deleted=False).order_by('name')
        return AssignedWarehouseMiniSerializer(qs, many=True).data


    def get_role_permissions(self, obj):
        from apps.core.services import PermissionService
        return PermissionService.get_role_permissions(obj.role)

    def get_effective_permissions(self, obj):
        from apps.core.services import PermissionService
        return PermissionService.get_effective_permissions(obj)


class MembershipCreateSerializer(serializers.Serializer):
    """Serializer pour ajouter un membre existant par email."""

    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=OrganizationMembership.Role.choices)
    warehouse_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        allow_empty=False,
    )

    def validate(self, attrs):
        org = self.context.get('organization')
        if not org:
            raise serializers.ValidationError('Organisation manquante.')
        from apps.organizations.membership_warehouse_validation import (
            validate_membership_warehouse_ids,
        )

        validate_membership_warehouse_ids(
            attrs['role'], attrs['warehouse_ids'], org,
            demandeur=self.context.get('demandeur'),
        )
        return attrs


class MemberCreateWithUserSerializer(serializers.Serializer):
    """
    Serializer pour créer un nouvel utilisateur et l'ajouter à l'organisation.
    Utilisé par l'admin et le gérant pour créer des comptes directement.
    """

    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    password = serializers.CharField(write_only=True, min_length=6)
    role = serializers.ChoiceField(choices=OrganizationMembership.Role.choices)
    warehouse_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        allow_empty=False,
    )

    def validate_email(self, value):
        from apps.users.models import User
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError('Un utilisateur avec cet email existe déjà.')
        return value

    def validate(self, attrs):
        org = self.context.get('organization')
        if not org:
            raise serializers.ValidationError('Organisation manquante.')
        from apps.organizations.membership_warehouse_validation import (
            validate_membership_warehouse_ids,
        )

        validate_membership_warehouse_ids(
            attrs['role'], attrs['warehouse_ids'], org,
            demandeur=self.context.get('demandeur'),
        )
        return attrs


class MembershipUpdateSerializer(serializers.Serializer):
    """Serializer pour modifier un membre."""

    role = serializers.ChoiceField(
        choices=OrganizationMembership.Role.choices, required=False
    )
    is_active = serializers.BooleanField(required=False)
    warehouse_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=True,
    )
    extra_permissions = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        allow_empty=True,
    )
    #: « Consulter tous les entrepôts » : écrite par le PROPRIÉTAIRE seul, ce
    #: que la vue contrôle (le serializer ne connaît pas le demandeur).
    consult_all_warehouses = serializers.BooleanField(required=False)

    def validate_extra_permissions(self, value):
        if value is None:
            return value
        from apps.core.services import PermissionService
        all_permissions = PermissionService.get_all_permissions()
        invalid = [p for p in value if p not in all_permissions]
        if invalid:
            raise serializers.ValidationError(
                f"Permissions invalides: {', '.join(invalid)}"
            )
        return value

    def validate(self, attrs):
        warehouse_ids = attrs.get('warehouse_ids')
        if warehouse_ids is None:
            return attrs
        org = self.context.get('organization')
        membership = self.context.get('membership')
        if not org or not membership:
            raise serializers.ValidationError('Contexte incomplet.')
        role = attrs.get('role', membership.role)
        from apps.organizations.membership_warehouse_validation import (
            validate_membership_warehouse_ids,
        )

        validate_membership_warehouse_ids(
            role, warehouse_ids, org,
            demandeur=self.context.get('demandeur'),
            actuels=list(
                membership.assigned_warehouses.filter(is_deleted=False)
                .values_list('id', flat=True)
            ),
        )
        return attrs


class MembershipPermissionsSerializer(serializers.Serializer):
    """Serializer pour gérer les permissions additionnelles d'un membre."""

    extra_permissions = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=True,
        allow_empty=True,
    )

    def validate_extra_permissions(self, value):
        from apps.core.services import PermissionService
        all_permissions = PermissionService.get_all_permissions()
        invalid = [p for p in value if p not in all_permissions]
        if invalid:
            raise serializers.ValidationError(
                f"Permissions invalides: {', '.join(invalid)}"
            )
        return value


# =============================================================================
# BRANCH SERIALIZERS
# =============================================================================

class BranchListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes de branches."""
    
    manager_name = serializers.CharField(source='manager.full_name', read_only=True)
    
    class Meta:
        model = Branch
        fields = [
            'id', 'name', 'code', 'city', 'phone',
            'is_main', 'is_active', 'manager', 'manager_name'
        ]
        read_only_fields = ['id']


class BranchDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'une branche."""
    
    manager_name = serializers.CharField(source='manager.full_name', read_only=True)
    warehouses_count = serializers.SerializerMethodField()
    registers_count = serializers.SerializerMethodField()
    
    class Meta:
        model = Branch
        fields = [
            'id', 'name', 'code', 'address', 'city', 'phone',
            'is_main', 'is_active', 'manager', 'manager_name',
            'warehouses_count', 'registers_count',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_warehouses_count(self, obj):
        return obj.warehouses.filter(is_deleted=False).count()

    def get_registers_count(self, obj):
        return obj.registers.filter(is_deleted=False).count()


class BranchCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création de branche."""
    
    class Meta:
        model = Branch
        fields = ['name', 'code', 'address', 'city', 'phone', 'is_main', 'is_active', 'manager']

    def validate_code(self, value):
        organization = self.context['request'].headers.get('X-Organization-ID')
        if Branch.objects.filter(
            organization_id=organization,
            code=value,
            is_deleted=False
        ).exists():
            raise serializers.ValidationError("Ce code existe déjà.")
        return value


# =============================================================================
# INVITATION SERIALIZERS
# =============================================================================

class OrganizationInvitationSerializer(serializers.ModelSerializer):
    """Serializer pour les invitations."""
    
    role_display = serializers.CharField(source='get_role_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    invited_by_name = serializers.CharField(source='invited_by.full_name', read_only=True)
    
    class Meta:
        model = OrganizationInvitation
        fields = [
            'id', 'email', 'role', 'role_display',
            'status', 'status_display',
            'invited_by', 'invited_by_name',
            'expires_at', 'created_at'
        ]
        read_only_fields = ['id', 'token', 'created_at']


class InvitationCreateSerializer(serializers.Serializer):
    """Serializer pour créer une invitation."""
    
    email = serializers.EmailField()
    role = serializers.ChoiceField(
        choices=OrganizationMembership.Role.choices,
        default=OrganizationMembership.Role.CASHIER
    )
