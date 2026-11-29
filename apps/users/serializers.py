"""
Serializers DRF pour l'app Users.
"""
from rest_framework import serializers
from django.contrib.auth.password_validation import validate_password
from apps.settings.currency_validation import valider_code_devise
from .inscription import DEVISE_REQUISE, numeros_de_l_inscription
from .models import User, UserActivity


# =============================================================================
# USER SERIALIZERS
# =============================================================================

class UserListSerializer(serializers.ModelSerializer):
    """Serializer léger pour les listes d'utilisateurs."""
    
    full_name = serializers.CharField(read_only=True)
    organizations_count = serializers.SerializerMethodField()
    
    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'phone', 'avatar', 'is_active', 'is_email_verified',
            'organizations_count', 'date_joined'
        ]
        read_only_fields = ['id', 'date_joined']

    def get_organizations_count(self, obj):
        return obj.memberships.filter(is_active=True).count()


class UserDetailSerializer(serializers.ModelSerializer):
    """Serializer complet pour le détail d'un utilisateur."""
    
    full_name = serializers.CharField(read_only=True)
    active_organization_name = serializers.CharField(
        source='active_organization.name', read_only=True
    )
    organizations = serializers.SerializerMethodField()
    
    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'phone', 'avatar', 'is_active', 'is_email_verified',
            'active_organization', 'active_organization_name',
            'organizations', 'preferences',
            'date_joined', 'last_login',
            # Lu par le terminal à la connexion (`/auth/login/`) : vrai, il conduit
            # à l'écran du changement avant tout enrôlement.
            'must_change_password',
        ]
        read_only_fields = ['id', 'email', 'date_joined', 'last_login', 'must_change_password']

    def get_organizations(self, obj):
        """
        Les organisations de l'utilisateur, avec son rôle.

        ⚠ Sous une prise en main, la SEULE organisation consultée : le marchand
        peut en tenir plusieurs, et le support n'a pris la main que sur une.
        """
        memberships = obj.memberships.filter(is_active=True).select_related('organization')
        org_prise = _organisation_de_la_prise_en_main(self.context.get('request'))
        if org_prise:
            memberships = memberships.filter(organization_id=org_prise)
        return [
            {
                'id': str(m.organization.id),
                'name': m.organization.name,
                'role': m.role,
                'role_display': m.get_role_display()
            }
            for m in memberships
        ]

    def to_representation(self, instance):
        donnees = super().to_representation(instance)
        org_prise = _organisation_de_la_prise_en_main(self.context.get('request'))
        if org_prise and donnees.get('active_organization') != str(org_prise):
            # L'organisation « active » du marchand peut être une autre : la
            # montrer révélerait un établissement que la prise en main ne couvre pas.
            visible = next(iter(donnees.get('organizations') or []), None)
            donnees['active_organization'] = visible['id'] if visible else None
            donnees['active_organization_name'] = visible['name'] if visible else None
        return donnees


def _organisation_de_la_prise_en_main(request):
    """L'organisation d'un jeton de prise en main, ou `None` hors prise en main."""
    jeton = getattr(request, 'auth', None)
    if jeton is None or not hasattr(jeton, 'get') or not jeton.get('imp'):
        return None
    from apps.platform_admin.impersonation import CLAIM_ORG

    return jeton.get(CLAIM_ORG)


class UserCreateSerializer(serializers.ModelSerializer):
    """Serializer pour la création d'utilisateur (inscription)."""
    
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)
    
    class Meta:
        model = User
        fields = [
            'email', 'password', 'password_confirm',
            'first_name', 'last_name', 'phone'
        ]

    def validate(self, data):
        if data['password'] != data['password_confirm']:
            raise serializers.ValidationError({
                'password_confirm': 'Les mots de passe ne correspondent pas.'
            })
        return data

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        password = validated_data.pop('password')
        
        user = User.objects.create(**validated_data)
        user.set_password(password)
        user.save()
        
        return user


class RegisterWithOrganizationSerializer(serializers.Serializer):
    """
    Serializer pour l'inscription complète avec création de boutique.
    Crée User + Organization + Subscription en une seule étape.

    ┌──────────────────────────────────────────────────────────────────────┐
    │ UN SEUL TÉLÉPHONE, CELUI DU PROPRIÉTAIRE, ET IL EST OBLIGATOIRE.     │
    │                                                                      │
    │ Le formulaire en demandait deux (le vendeur, facultatif, et la       │
    │ boutique) pour le même commerçant. Il n'en reste qu'un, saisi avec   │
    │ les informations du propriétaire (`phone`) : il est rangé sur son    │
    │ compte ET devient le téléphone de départ de la boutique (tickets,    │
    │ relances), que le propriétaire change ensuite dans ses paramètres.   │
    │                                                                      │
    │ ⚠ `organization_phone` reste ACCEPTÉ : un terminal antérieur l'envoie │
    │ (obligatoire chez lui) avec un `phone` souvent vide. L'un remplace   │
    │ l'autre quand il manque ; s'ils diffèrent, chacun garde le sien.     │
    │                                                                      │
    │ ⚠ AUCUNE DEVISE PAR DÉFAUT. Elle ne se change plus après la création │
    │ : le marchand la choisit lui-même, et le serveur ne la devine pas.   │
    └──────────────────────────────────────────────────────────────────────┘
    """
    
    # Informations utilisateur
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    #: Le seul numéro : obligatoire, contrôlé dans `validate` (voir l'encadré).
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    
    # Informations boutique
    organization_name = serializers.CharField(max_length=255)
    #: L'ancien nom du même numéro, encore envoyé par les terminaux antérieurs.
    organization_phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    business_type = serializers.ChoiceField(
        choices=[
            ('boutique', 'Boutique'),
            ('supermarket', 'Supermarché'),
            ('pharmacy', 'Pharmacie'),
            ('depot', 'Dépôt'),
            ('restaurant', 'Restaurant'),
            ('other', 'Autre'),
        ],
        default='boutique'
    )
    currency = serializers.CharField(max_length=3, error_messages=DEVISE_REQUISE)
    country = serializers.CharField(max_length=100, default='RDC')

    def validate_currency(self, value):
        """Toute devise active de la plateforme, pas seulement CDF et USD.

        ⚠ Ce champ portait un `ChoiceField(choices=[CDF, USD])` pendant que le
        sélecteur des deux clients en offrait vingt et une : un marchand de Douala
        qui choisissait le franc CFA lisait « « XAF » n'est pas un choix valide »
        et ne pouvait pas s'inscrire. La liste vit désormais dans la table
        `Currency`, seule autorité du serveur en la matière.
        """
        return valider_code_devise(value)

    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError('Un compte avec cet email existe déjà.')
        return value

    def validate(self, data):
        if data['password'] != data['password_confirm']:
            raise serializers.ValidationError({
                'password_confirm': 'Les mots de passe ne correspondent pas.'
            })
        return {**data, **numeros_de_l_inscription(data.get('phone', ''), data.get('organization_phone', ''))}

    #: Transmis au point d'accroche ``etablissement_cree`` : d'où vient la création.
    SOURCE = 'registration'

    def create(self, validated_data):
        from .inscription import champs_hors_formulaire, creer_compte_et_etablissement

        password = validated_data.pop('password')
        validated_data.pop('password_confirm')

        etablissement = {
            'name': validated_data.pop('organization_name'),
            'business_type': validated_data.pop('business_type'),
            'phone': validated_data.pop('organization_phone'),
            'currency': validated_data.pop('currency'),
            'country': validated_data.pop('country'),
        }

        # ⚠ Compte ET établissement dans la même transaction : voir
        # `apps/users/inscription.py`. Les champs que ce formulaire ne déclare
        # pas partent au point d'accroche, sans que ce module en connaisse le sens.
        return creer_compte_et_etablissement(
            compte=validated_data,
            mot_de_passe=password,
            etablissement=etablissement,
            extension=champs_hors_formulaire(self.initial_data, self.fields),
            source=self.SOURCE,
        )


class UserUpdateSerializer(serializers.ModelSerializer):
    """Serializer pour la mise à jour du profil utilisateur."""
    
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'phone', 'avatar', 'preferences']


class ChangePasswordSerializer(serializers.Serializer):
    """Serializer pour le changement de mot de passe."""
    
    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, validators=[validate_password])
    new_password_confirm = serializers.CharField(write_only=True)

    def validate_current_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError('Mot de passe actuel incorrect.')
        return value

    def validate(self, data):
        if data['new_password'] != data['new_password_confirm']:
            raise serializers.ValidationError({
                'new_password_confirm': 'Les mots de passe ne correspondent pas.'
            })
        # ⚠ Après une réinitialisation, l'« actuel » est le mot de passe dicté au
        # téléphone : le garder reviendrait à garder un mot de passe que
        # quelqu'un d'autre connaît.
        if data['new_password'] == data['current_password']:
            raise serializers.ValidationError({
                'new_password': "Choisissez un mot de passe différent de l'actuel."
            })
        return data


class ResetPasswordRequestSerializer(serializers.Serializer):
    """Serializer pour la demande de réinitialisation de mot de passe."""
    
    email = serializers.EmailField()


class ResetPasswordConfirmSerializer(serializers.Serializer):
    """Serializer pour la confirmation de réinitialisation."""
    
    uid = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField(write_only=True, validators=[validate_password])
    new_password_confirm = serializers.CharField(write_only=True)

    def validate(self, data):
        if data['new_password'] != data['new_password_confirm']:
            raise serializers.ValidationError({
                'new_password_confirm': 'Les mots de passe ne correspondent pas.'
            })
        return data


# =============================================================================
# USER ACTIVITY SERIALIZERS
# =============================================================================

class UserActivitySerializer(serializers.ModelSerializer):
    """Serializer pour les activités utilisateur."""
    
    user_email = serializers.CharField(source='user.email', read_only=True)
    action_display = serializers.CharField(source='get_action_display', read_only=True)
    
    class Meta:
        model = UserActivity
        fields = [
            'id', 'user', 'user_email', 'organization',
            'action', 'action_display',
            'resource_type', 'resource_id',
            'details', 'ip_address', 'user_agent',
            'created_at'
        ]
        read_only_fields = ['id', 'created_at']


# =============================================================================
# AUTH SERIALIZERS
# =============================================================================

class LoginSerializer(serializers.Serializer):
    """Serializer pour la connexion."""
    
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class TokenResponseSerializer(serializers.Serializer):
    """Serializer pour la réponse de token."""
    
    access = serializers.CharField()
    refresh = serializers.CharField()
    user = UserDetailSerializer()


def profil_des_modules(user, request, deja) -> dict:
    """Ce que les modules branchés ajoutent au profil rendu par la connexion.

    Les DEUX portes l'appellent (le back-office par `/auth/token/`, le terminal
    par `/auth/login/`) : un module qui aiguille un compte vers son espace doit
    être entendu des deux, sans quoi le terminal ouvrirait une session que le
    web aurait conduite ailleurs. Rien n'est ajouté à `/users/me/`, dont les
    budgets de requêtes sont tenus.
    """
    from apps.core.extensions import contributions, profil_de_connexion

    return contributions(
        profil_de_connexion, sender=User, deja=set(deja), user=user, request=request,
    )


class CustomTokenObtainPairSerializer(serializers.Serializer):
    """
    Custom JWT serializer that includes user info in the token response.
    Returns: access, refresh, user { id, email, first_name, last_name, is_staff }
    """
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        from apps.platform_admin.services import est_admin_plateforme

        from .connexion import authentifier, exiger_un_etablissement_ouvert
        from .jetons import JetonDeSession

        user = authentifier(self.context.get('request'), attrs['email'], attrs['password'])

        if not user:
            raise serializers.ValidationError('Email ou mot de passe incorrect.')

        if not user.is_active:
            raise serializers.ValidationError('Ce compte est désactivé.')
        exiger_un_etablissement_ouvert(user)

        refresh = JetonDeSession.for_user(user)

        profil = {
            'id': str(user.id),
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
            # Le back-office le range dans sa session et y conduit d'office.
            'must_change_password': user.must_change_password,
            # ⚠ « peut entrer dans l'administration », pas le booléen brut :
            # `is_staff` se pose aussi depuis l'admin Django sans rôle, et le
            # back-office routerait ce compte vers des écrans qui lui sont
            # tous refusés. Le rôle lui-même se lit sur `/platform-admin/me/`.
            'is_staff': est_admin_plateforme(user),
        }
        profil.update(profil_des_modules(user, self.context.get('request'), profil))

        return {
            'access': str(refresh.access_token),
            'refresh': str(refresh),
            'user': profil,
        }
