"""
Catalogue canonique des permissions de l'administration PLATEFORME.

⚠ CE N'EST PAS `apps/core/permissions_catalog.py`, et les deux ne se mêlent
jamais. Celui-là décrit ce qu'un membre peut faire DANS une organisation ; celui-ci
ce qu'un administrateur de l'éditeur peut faire SUR toutes. Un même mot y désigne
deux choses différentes : `users.view` du marchand lit son équipe, celui de la
plateforme lit tous les comptes. C'est pourquoi le back-office les interroge par
deux fonctions distinctes (`hasPermission` / `hasPlatformPermission`), et
`pnpm check:permissions` les vérifie chacun contre SON catalogue.

Toute nouvelle permission de la plateforme s'ajoute ici, puis à
`PlatformPermissionService.ROLE_PERMISSIONS` : une permission que personne ne
porte ferme une action pour tout le monde, sans rien signaler.
"""

PLATFORM_PERMISSION_CATALOG = frozenset(
    {
        # Organisations
        "organizations.view",
        "organizations.edit",
        "organizations.toggle_active",
        "organizations.activate_subscription",
        # Comptes
        "users.view",
        "users.create",
        "users.edit",
        "users.toggle_active",
        # Poser un mot de passe temporaire, à changer à la prochaine connexion
        "users.reset_password",
        # Administrateurs de la plateforme
        "platform_admins.view",
        "platform_admins.manage",
        # Tarifs
        "plans.view",
        "plans.create",
        "plans.edit",
        "plans.toggle_active",
        # Abonnements
        "subscriptions.view",
        "subscriptions.create",
        "subscriptions.extend",
        "subscriptions.cancel",
        # Porte de mise à jour du terminal
        "app_release.view",
        "app_release.edit",
        # Modération et suivi
        "audit_log.view",
        "incidents.view",
        "incidents.reconcile_payments",
        "metrics.view",
        # Prise en main d'un compte, pour le support
        "impersonation.start",
        # Notes du support sur un établissement (jamais visibles du marchand)
        "support_notes.view",
        "support_notes.create",
        # Exporter une liste ou le journal : les fichiers portent les données de
        # TOUS les marchands, d'où un droit à part, réservé au super-administrateur
        "exports.run",
        # Arrêter celle d'un autre : réservé au super-administrateur
        "impersonation.end",
        # Parrainage (module `apps.partners`, qui garde ses propres vues) :
        # consulter, gérer les partenaires et agents, enregistrer un versement.
        "partners.view",
        "partners.manage",
        "partner_payouts.create",
        # Le matériel vendu par le réseau : le catalogue, ses prix et le stock
        # confié ; puis l'encaissement et l'annulation d'une vente. Réservés au
        # super-administrateur, qui peut les accorder à un compte du support.
        "equipment.manage",
        "equipment_sales.record",
    }
)
