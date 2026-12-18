"""
Core services for tenant management and permissions.
"""
from django.db import transaction
from rest_framework.serializers import ValidationError
from guardian.shortcuts import assign_perm, remove_perm, get_perms
from apps.organizations.models import Organization, OrganizationMembership, Branch


class OrganizationService:
    """Service for organization management."""
    
    @staticmethod
    @transaction.atomic
    def create_organization(
        user, name, business_type, *, extension=None, source='creation', **kwargs,
    ):
        """
        Create a new organization with the user as owner.
        Also creates default branch, warehouse, register, payment methods,
        cashbook categories, currency, and trial subscription - l'utilisateur
        peut immédiatement encaisser sans étape de configuration manuelle.

        ``extension`` et ``source`` ne vont PAS sur l'établissement : ils sont
        transmis au point d'accroche ``etablissement_cree``
        (``apps.core.extensions``). ``extension`` porte les champs que le
        formulaire d'inscription ne déclare pas (un code de parrainage, par
        exemple) ; ce service n'en connaît pas le sens.
        """
        from django.utils.text import slugify
        from apps.inventory.models import Warehouse
        from apps.sales.models import PaymentMethod, Register
        from apps.cashbook.models import IncomeCategory, ExpenseCategory
        from apps.subscriptions.services import SubscriptionService
        from apps.settings.models import Currency, OrganizationCurrency

        slug = slugify(name)
        base_slug = slug
        counter = 1
        while Organization.objects.filter(slug=slug).exists():
            slug = f"{base_slug}-{counter}"
            counter += 1

        organization = Organization.objects.create(
            name=name,
            slug=slug,
            business_type=business_type,
            **kwargs
        )

        OrganizationMembership.objects.create(
            user=user,
            organization=organization,
            role=OrganizationMembership.Role.OWNER,
            is_active=True
        )

        user.active_organization = organization
        user.save(update_fields=['active_organization'])

        # Créer la subscription trial via le service centralisé
        SubscriptionService.create_trial(organization)

        branch = Branch.objects.create(
            organization=organization,
            name='Principal',
            code='MAIN',
            is_main=True,
            is_active=True
        )

        warehouse = Warehouse.objects.create(
            organization=organization,
            name='Entrepôt Principal',
            code='WH-MAIN',
            branch=branch,
            is_default=True,
            is_active=True
        )

        # Caisse par défaut : sans ce Register, un POS débutant ne peut pas
        # ouvrir de session ni encaisser (Sale.is_pos exige register/session).
        Register.objects.create(
            organization=organization,
            branch=branch,
            warehouse=warehouse,
            name='Caisse Principale',
            code='REG-MAIN',
            is_active=True,
        )

        default_methods = [
            ('Espèces', 'CASH', PaymentMethod.MethodType.CASH, True),
            ('Mobile Money', 'MOMO', PaymentMethod.MethodType.MOBILE_MONEY, False),
        ]
        for pm_name, code, method_type, is_default in default_methods:
            PaymentMethod.objects.create(
                organization=organization,
                name=pm_name,
                code=code,
                method_type=method_type,
                is_default=is_default,
                is_active=True
            )

        # Catégories d'entrées et de dépenses pour le livre de caisse - sans
        # ces lignes, le user doit aller dans Paramètres > Cashbook avant de
        # pouvoir enregistrer une dépense.
        default_income = [
            ('Vente comptant', 'SALE_CASH'),
            ('Recouvrement crédit', 'CREDIT_COLLECT'),
            ('Apport en capital', 'CAPITAL'),
            ('Autres revenus', 'OTHER_INCOME'),
        ]
        for inc_name, inc_code in default_income:
            IncomeCategory.objects.create(
                organization=organization,
                name=inc_name,
                code=inc_code,
                is_active=True,
            )

        default_expense = [
            ('Loyer', 'RENT'),
            ('Salaires', 'SALARY'),
            ('Transport', 'TRANSPORT'),
            ('Fournitures', 'SUPPLIES'),
            ('Électricité & Eau', 'UTILITIES'),
            ('Autres dépenses', 'OTHER_EXPENSE'),
        ]
        for exp_name, exp_code in default_expense:
            ExpenseCategory.objects.create(
                organization=organization,
                name=exp_name,
                code=exp_code,
                is_active=True,
            )
        # Les trois catégories qui ne sont PAS des charges : sans elles, le
        # marchand range son achat de marchandises ou son retrait dans « Autres
        # dépenses », qui est une charge, et le bénéfice net les retire.
        from apps.cashbook import natures
        for exp_name, exp_code, nature in natures.CATEGORIES_PAR_DEFAUT:
            ExpenseCategory.objects.create(
                organization=organization,
                name=exp_name,
                code=exp_code,
                nature=nature,
                is_active=True,
            )
        
        # Créer la devise principale de l'organisation
        #
        # ⚠ ON REFUSE, ON NE FABRIQUE PLUS.
        #
        # Ce bloc insérait une `Currency` pour tout code inconnu, avec
        # `symbol=code` et `decimal_places=2`. Après quoi TOUT l'établissement
        # était faux à vie - tickets, exports, POS, clôture Z : un XAF ainsi
        # fabriqué imprimait « 12 500,00 FCFA » sur une monnaie qui n'a pas de
        # décimale, et aucune synchronisation ne l'aurait corrigé. Une devise que
        # la plateforme ignore n'est pas à une organisation de l'inventer.
        #
        # Les trois appelants sont sûrs : les deux serializers d'organisation et
        # celui de l'inscription valident désormais le code contre cette même
        # table (`apps.settings.currency_validation`), et `seed_boutique_test`
        # passe « CDF ».
        #
        # ⚠ `is_active=True` est dans le filtre, et il y manquait : sans lui, une
        # devise retirée du catalogue restait acceptable ici alors que les
        # serializers la refusent, et les deux portes ne disaient pas la même
        # chose du même code.
        currency_code = organization.currency or 'CDF'
        currency_obj = Currency.objects.filter(
            code=currency_code, is_active=True
        ).first()
        if not currency_obj:
            raise ValidationError({
                'currency': f"La devise '{currency_code}' n'est pas prise en charge."
            })

        OrganizationCurrency.objects.create(
            organization=organization,
            currency=currency_obj,
            is_primary=True,
            is_active=True
        )
        
        PermissionService.assign_owner_permissions(user, organization)

        # ⚠ EN DERNIER, ET DANS LA TRANSACTION : un récepteur qui refuse (un code
        # de parrainage inconnu) annule tout, compte compris quand l'appelant
        # l'a créé dans la même transaction ; un récepteur défaillant, lui, ne
        # fait rien échouer (`diffuser_protege`).
        from apps.core.extensions import diffuser_protege, etablissement_cree

        diffuser_protege(
            etablissement_cree,
            sender=Organization,
            organization=organization,
            user=user,
            extension=dict(extension or {}),
            source=source,
        )

        return organization

    @staticmethod
    def sync_membership_assigned_warehouses(membership, warehouse_ids, organization=None):
        """Assigne les entrepôtes M2M selon le rôle (owner → aucune ligne)."""
        from apps.organizations.membership_warehouse_validation import (
            validate_membership_warehouse_ids,
        )

        org = organization or membership.organization
        validated = validate_membership_warehouse_ids(
            membership.role, warehouse_ids, org,
            # ⚠ Les affectations en place restent permises, même sur un entrepôt
            #   désactivé : seul un AJOUT de celui-ci est refusé.
            actuels=list(
                membership.assigned_warehouses.filter(is_deleted=False)
                .values_list('id', flat=True)
            ),
        )
        if membership.role == OrganizationMembership.Role.OWNER:
            membership.assigned_warehouses.clear()
        else:
            membership.assigned_warehouses.set(validated)

    @staticmethod
    def add_member(
        organization,
        user,
        role,
        invited_by=None,
        warehouse_ids=None,
    ):
        """Add a user to an organization with a specific role."""
        membership, created = OrganizationMembership.objects.get_or_create(
            user=user,
            organization=organization,
            defaults={
                'role': role,
                'invited_by': invited_by,
                'is_active': True
            }
        )
        
        if not created:
            membership.role = role
            membership.is_active = True
            membership.save()
        
        PermissionService.assign_role_permissions(user, organization, role)

        if role == OrganizationMembership.Role.OWNER:
            membership.assigned_warehouses.clear()
        elif warehouse_ids is not None:
            OrganizationService.sync_membership_assigned_warehouses(
                membership, warehouse_ids, organization
            )
        
        return membership

    @staticmethod
    def remove_member(organization, user):
        """Remove a user from an organization."""
        membership = OrganizationMembership.objects.filter(
            user=user,
            organization=organization
        ).first()
        
        if membership:
            membership.is_active = False
            membership.save()
            
            PermissionService.remove_all_permissions(user, organization)
            
            if user.active_organization == organization:
                other_membership = user.memberships.filter(
                    is_active=True
                ).exclude(organization=organization).first()
                
                user.active_organization = other_membership.organization if other_membership else None
                user.save(update_fields=['active_organization'])


#: Permissions que seul le PROPRIÉTAIRE porte, par son rôle, et qui ne
#: s'accordent jamais par `extra_permissions`. Créer ou supprimer un entrepôt
#: décide du périmètre de TOUS les membres : un gérant qui se l'accorderait, ou
#: l'accorderait à un caissier, ouvrirait ce que la règle d'isolation ferme.
PERMISSIONS_RESERVEES_PROPRIETAIRE = frozenset({
    'warehouses.create',
    'warehouses.delete',
})


def refuser_permissions_hors_portee(demandeur, cible, demandees):
    """
    Lève `ValidationError` si `demandeur` accorde à `cible` ce qu'il n'a pas.

    ┌──────────────────────────────────────────────────────────────────────┐
    │ ON N'ACCORDE QUE CE QU'ON POSSÈDE.                                   │
    │                                                                      │
    │ Un gérant pouvait cocher, sur un caissier, n'importe quelle          │
    │ permission du catalogue - créer ou supprimer un entrepôt comprise.   │
    │ Deux règles, et elles ne portent que sur les AJOUTS : retirer reste  │
    │ libre, et une permission que la cible tenait déjà (accordée par le   │
    │ propriétaire) n'empêche pas le gérant d'enregistrer le reste.        │
    └──────────────────────────────────────────────────────────────────────┘
    """
    from rest_framework.exceptions import ValidationError

    ajouts = set(demandees or []) - set(cible.extra_permissions or [])
    reservees = sorted(ajouts & PERMISSIONS_RESERVEES_PROPRIETAIRE)
    if reservees:
        raise ValidationError({'extra_permissions': (
            "Réservées au propriétaire, elles ne s'accordent pas : "
            + ', '.join(reservees) + '.'
        )})
    if demandeur.role == demandeur.Role.OWNER:
        return
    possedees = set(PermissionService.get_effective_permissions(demandeur))
    hors_portee = sorted(ajouts - possedees)
    if hors_portee:
        raise ValidationError({'extra_permissions': (
            "Vous ne pouvez accorder que des permissions que vous avez vous-même : "
            + ', '.join(hors_portee) + '.'
        )})


class PermissionService:
    """
    Service de gestion des permissions basé sur les rôles.
    
    Chaque permission est une chaîne au format 'module.action', ex: 'products.view'.
    Les permissions sont déterminées par le rôle du membre dans l'organisation.
    Pas besoin de django-guardian pour ce système - le rôle suffit.
    """
    
    # =========================================================================
    # PERMISSIONS GRANULAIRES PAR RÔLE
    # =========================================================================
    
    ROLE_PERMISSIONS = {
        # ADMIN (owner) : toutes les permissions
        OrganizationMembership.Role.OWNER: [
            # Organisation & paramètres
            'organization.view', 'organization.edit', 'organization.settings',
            # Utilisateurs
            'users.view', 'users.create', 'users.edit', 'users.deactivate',
            # Abonnement
            'subscription.view', 'subscription.manage',
            # Produits
            'products.view', 'products.create', 'products.edit', 'products.delete',
            # L'assortiment de chaque entrepôt : quels articles y sont disponibles.
            # Le gérant ne le gère que dans SES entrepôts (`assortiment.exiger_gestion`).
            'products.manage_availability',
            'categories.view', 'categories.create', 'categories.edit', 'categories.delete',
            # Stock
            'stock.view', 'stock.adjust',
            'warehouses.view', 'warehouses.create', 'warehouses.edit', 'warehouses.delete',
            'stock_movements.view', 'stock_movements.create',
            'stock_transfers.view', 'stock_transfers.create', 'stock_transfers.ship',
            'stock_transfers.receive', 'stock_transfers.cancel',
            'stock_adjustments.view', 'stock_adjustments.create', 'stock_adjustments.approve',
            # Inventaire
            'inventory.view', 'inventory.create', 'inventory.start',
            'inventory.count', 'inventory.submit', 'inventory.validate', 'inventory.cancel',
            'inventory.print',
            # Ventes
            'sales.view', 'sales.create', 'sales.manage_registers',
            'sales.cancel', 'sales.discount',
            'sales.view_all',
            'payment_methods.view', 'payment_methods.manage',
            'sale_returns.view', 'sale_returns.create', 'sale_returns.approve',
            # Achats / Fournisseurs
            'purchases.view', 'purchases.create', 'purchases.edit', 'purchases.receive',
            # Réquisitions (T12) : demander, et DÉCIDER.
            'requisitions.view', 'requisitions.create', 'requisitions.approve',
            'suppliers.view', 'suppliers.create', 'suppliers.edit', 'suppliers.delete',
            # Clients
            'customers.view', 'customers.create', 'customers.edit', 'customers.delete',
            # Rapports
            'reports.view', 'reports.export', 'reports.create', 'reports.delete',
            # Livre de caisse
            'cashbook.view', 'cashbook.view_reports',
            'cashbook.create_movement', 'cashbook.cancel_movement', 'cashbook.delete_movement',
            'cashbook.count',
            'cashbook.create_expense', 'cashbook.approve_expense', 'cashbook.delete_expense',
            'cashbook.pay_expense',
            'cashbook.manage_categories',
            # Dashboard
            'dashboard.view',
            # Paramètres
            'settings.view', 'settings.manage',
        ],
        
        # GÉRANT (manager) : gestion complète sauf abonnement et paramètres critiques
        OrganizationMembership.Role.MANAGER: [
            # Organisation
            'organization.view',
            # Utilisateurs (peut créer magasiniers et caissiers uniquement)
            'users.view', 'users.create', 'users.edit', 'users.deactivate',
            # Produits
            'products.view', 'products.create', 'products.edit', 'products.delete',
            # L'assortiment de chaque entrepôt : quels articles y sont disponibles.
            # Le gérant ne le gère que dans SES entrepôts (`assortiment.exiger_gestion`).
            'products.manage_availability',
            'categories.view', 'categories.create', 'categories.edit', 'categories.delete',
            # Stock
            'stock.view', 'stock.adjust',
            # ⚠ Ni `.create` ni `.delete` : créer ou supprimer un entrepôt
            # décide du périmètre de tous les membres, c'est au propriétaire.
            'warehouses.view', 'warehouses.edit',
            'stock_movements.view', 'stock_movements.create',
            'stock_transfers.view', 'stock_transfers.create', 'stock_transfers.ship',
            'stock_transfers.receive', 'stock_transfers.cancel',
            'stock_adjustments.view', 'stock_adjustments.create', 'stock_adjustments.approve',
            # Inventaire
            'inventory.view', 'inventory.create', 'inventory.start',
            'inventory.count', 'inventory.submit', 'inventory.validate', 'inventory.cancel',
            'inventory.print',
            # Ventes
            'sales.view', 'sales.create', 'sales.manage_registers',
            'sales.cancel', 'sales.discount',
            'sales.view_all',
            'payment_methods.view',
            'sale_returns.view', 'sale_returns.create', 'sale_returns.approve',
            # Achats / Fournisseurs
            'purchases.view', 'purchases.create', 'purchases.edit', 'purchases.receive',
            # Réquisitions (T12) : demander, et DÉCIDER.
            'requisitions.view', 'requisitions.create', 'requisitions.approve',
            'suppliers.view', 'suppliers.create', 'suppliers.edit', 'suppliers.delete',
            # Clients
            'customers.view', 'customers.create', 'customers.edit', 'customers.delete',
            # Rapports
            'reports.view', 'reports.export', 'reports.create', 'reports.delete',
            # Livre de caisse
            'cashbook.view', 'cashbook.view_reports',
            'cashbook.create_movement', 'cashbook.cancel_movement', 'cashbook.count',
            'cashbook.create_expense', 'cashbook.approve_expense',
            'cashbook.pay_expense',
            'cashbook.manage_categories',
            # Dashboard
            'dashboard.view',
            # Paramètres (lecture seule)
            'settings.view',
        ],
        
        # MAGASINIER (stock_keeper) : stock, inventaire, réceptions, fournisseurs
        OrganizationMembership.Role.STOCK_KEEPER: [
            # Organisation
            'organization.view',
            # Produits (lecture + modification stock)
            'products.view', 'products.edit',
            'categories.view',
            # Stock (gestion complète)
            'stock.view', 'stock.adjust',
            'warehouses.view',
            'stock_movements.view', 'stock_movements.create',
            'stock_transfers.view', 'stock_transfers.create', 'stock_transfers.ship',
            'stock_transfers.receive', 'stock_transfers.cancel',
            'stock_adjustments.view', 'stock_adjustments.create',
            # Inventaire (peut compter et soumettre, pas valider)
            'inventory.view', 'inventory.create', 'inventory.start',
            'inventory.count', 'inventory.submit',
            'inventory.print',
            # Achats / Fournisseurs (réceptions)
            'purchases.view', 'purchases.receive',
            # ⚠ Le magasinier DEMANDE mais ne DÉCIDE pas : c'est lui qui voit
            # le rayon vide, et c'est le gérant qui engage l'argent.
            'requisitions.view', 'requisitions.create',
            'suppliers.view', 'suppliers.create', 'suppliers.edit',
            # Clients (lecture seule)
            'customers.view',
            # Livre de caisse (lecture seule)
            'cashbook.view',
            # ⚠ « Voir le travail de ses collègues, dans ses entrepôts » : le
            # magasinier lit d'office ce que son équipe a fait dans SON dépôt,
            # comme le gérant. Le code garde son nom historique (`sales.`),
            # mais il porte aussi les dépenses, la caisse, les retours et les
            # devis - voir `apps.core.warehouse_scope`.
            'sales.view_all',
            # Dashboard
            'dashboard.view',
        ],
        
        # CAISSIER (cashier) : ventes, livre de caisse, clients basique, dashboard
        # Note: lecture seule sur les produits (products.view) - indispensable au POS
        # pour lister/scanner les articles à vendre. Pas d'accès au stock (stock.view),
        # ni à la création/édition de produits, par défaut. Ces permissions
        # additionnelles peuvent être accordées individuellement via extra_permissions.
        OrganizationMembership.Role.CASHIER: [
            # Organisation
            'organization.view',
            # Ventes (créer, voir les siennes)
            'sales.view', 'sales.create',
            'payment_methods.view',
            # Produits (lecture seule) - nécessaire pour le POS
            'products.view',
            # Clients (créer + voir)
            'customers.view', 'customers.create',
            # Livre de caisse : créer des entrées/sorties + dépenses, et
            # consulter SON rapport de caisse (auto-restreint à ses opérations
            # via la visibilité par rôle). Pas d'annulation/suppression.
            # Le caissier soumet sa dépense puis la PAIE une fois approuvée :
            # les billets sortent de son tiroir, et figurent dans son Z.
            'cashbook.view', 'cashbook.create_expense', 'cashbook.pay_expense',
            'cashbook.create_movement', 'cashbook.view_reports', 'cashbook.count',
            # Dashboard
            'dashboard.view',
        ],
    }

    ALL_PERMISSIONS = None

    @classmethod
    def get_role_permissions(cls, role):
        """Retourne la liste des permissions pour un rôle donné."""
        return cls.ROLE_PERMISSIONS.get(role, [])

    @classmethod
    def get_all_permissions(cls):
        """Retourne la liste de toutes les permissions disponibles dans le système."""
        if cls.ALL_PERMISSIONS is None:
            from apps.core.permissions_catalog import PERMISSION_CATALOG

            cls.ALL_PERMISSIONS = sorted(PERMISSION_CATALOG)
        return cls.ALL_PERMISSIONS

    @classmethod
    def get_effective_permissions(cls, membership):
        """
        Retourne les permissions effectives d'un membership.
        Permissions effectives = permissions du rôle + extra_permissions.
        """
        if not membership:
            return []
        role_perms = set(cls.get_role_permissions(membership.role))
        extra_perms = set(membership.extra_permissions or [])
        # ⚠ UNE PERMISSION RÉSERVÉE ACCORDÉE AVANT LA RÈGLE N'OUVRE RIEN.
        # `refuser_permissions_hors_portee` empêche désormais de l'accorder,
        # mais un gérant qui l'avait reçue par `extra_permissions` la garderait
        # en base, et créerait encore des entrepôts. On la lit ici, au seul
        # point où tout contrôle de droit passe.
        if membership.role != OrganizationMembership.Role.OWNER:
            extra_perms -= PERMISSIONS_RESERVEES_PROPRIETAIRE
        return sorted(role_perms | extra_perms)

    @classmethod
    def has_permission(cls, user, organization, permission):
        """
        Vérifie si un utilisateur a une permission spécifique dans une organisation.
        Basé sur le rôle du membre + ses permissions additionnelles.
        """
        membership = OrganizationMembership.objects.filter(
            user=user,
            organization=organization,
            is_active=True
        ).first()
        if not membership:
            return False
        effective_perms = cls.get_effective_permissions(membership)
        return permission in effective_perms

    @classmethod
    def has_any_permission(cls, user, organization, permissions):
        """Vérifie si l'utilisateur a au moins une des permissions listées."""
        membership = OrganizationMembership.objects.filter(
            user=user,
            organization=organization,
            is_active=True
        ).first()
        if not membership:
            return False
        effective_perms = cls.get_effective_permissions(membership)
        return any(p in effective_perms for p in permissions)

    @classmethod
    def get_user_permissions(cls, user, organization):
        """Retourne toutes les permissions effectives d'un utilisateur dans une organisation."""
        membership = OrganizationMembership.objects.filter(
            user=user,
            organization=organization,
            is_active=True
        ).first()
        if not membership:
            return []
        return cls.get_effective_permissions(membership)

    @classmethod
    def get_user_role(cls, user, organization):
        """Retourne le rôle d'un utilisateur dans une organisation."""
        membership = OrganizationMembership.objects.filter(
            user=user,
            organization=organization,
            is_active=True
        ).first()
        return membership.role if membership else None

    @classmethod
    def assign_owner_permissions(cls, user, organization):
        """Assign owner guardian permissions (backward compat)."""
        # Guardian permissions are no longer the primary system,
        # but we keep this for backward compatibility
        try:
            for perm in ['view_organization', 'change_organization', 'delete_organization']:
                assign_perm(perm, user, organization)
        except Exception:
            pass

    @classmethod
    def assign_role_permissions(cls, user, organization, role):
        """Assign guardian permissions for backward compat."""
        try:
            assign_perm('view_organization', user, organization)
            if role in ['owner', 'manager']:
                assign_perm('change_organization', user, organization)
        except Exception:
            pass

    @classmethod
    def remove_all_permissions(cls, user, organization):
        """Remove guardian permissions for backward compat."""
        try:
            for perm in ['view_organization', 'change_organization', 'delete_organization']:
                remove_perm(perm, user, organization)
        except Exception:
            pass
