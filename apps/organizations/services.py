"""
Ce qui garantit qu'un membre borné a toujours au moins un entrepôt.

┌──────────────────────────────────────────────────────────────────────────────┐
│ ON FERME LE CAS, ON NE LE RATTRAPE PLUS À LA MAIN.                          │
│                                                                              │
│ Un rôle borné sans affectation ne voit RIEN : c'est désormais la réponse des │
│ trois surfaces, tirage compris. C'est la bonne réponse - un périmètre par    │
│ défaut doit se fermer, pas s'ouvrir - mais elle laisse un membre mal         │
│ configuré devant un écran vide.                                              │
│                                                                              │
│ `assign_default_warehouse` existait pour cela et n'avait AUCUN appelant :    │
│ un membre créé demain retombait dans le trou. Le corps vit ici, la commande  │
│ et le signal l'appellent tous deux.                                          │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from decimal import Decimal

from django.db import transaction

from apps.inventory.models import Warehouse


def entrepot_principal(organization):
    """
    L'entrepôt à donner par défaut : ``is_default``, sinon le premier actif.

    Rend ``None`` quand l'organisation n'a aucun entrepôt ACTIF - une jeune
    organisation, ou une configuration à reprendre. On ne fabrique rien.

    ⚠ JAMAIS UN ENTREPÔT DÉSACTIVÉ : le donner à un membre nouveau le ferait
    naître dans un entrepôt où il ne peut rien faire, et il lirait « votre
    entrepôt est désactivé » au premier écran.
    """
    qs = Warehouse.objects.filter(
        organization=organization, is_deleted=False, is_active=True,
    )
    return (
        qs.filter(is_default=True).order_by('name').first()
        or qs.order_by('name').first()
    )


def assurer_entrepot_du_membre(membership) -> bool:
    """
    Donne l'entrepôt principal à un membre borné qui n'en a aucun.

    Rend ``True`` si une affectation a été posée. Idempotente : un second appel
    ne trouve plus de membre sans entrepôt.

    ⚠ LE PROPRIÉTAIRE EST ÉPARGNÉ, et ce n'est pas un détail : son accès vient
    de son RÔLE, `entrepots_lisibles` rendant `None` pour lui. Lui poser
    une affectation le ferait passer de « tous les dépôts » à « celui-là », et
    on rétrécirait son périmètre en croyant l'élargir.

    ⚠ ON NE COMPTE QUE LES ENTREPÔTS VIVANTS. Un membre dont le seul dépôt est
    supprimé a bien une affectation, et aucun accès : c'est le cas que
    `entrepots_affectes` écarte par son `is_deleted=False`, et il doit
    être rattrapé ici comme une absence.
    """
    from apps.organizations.models import OrganizationMembership

    if membership.role == OrganizationMembership.Role.OWNER:
        return False
    if membership.assigned_warehouses.filter(is_deleted=False).exists():
        return False

    principal = entrepot_principal(membership.organization)
    if principal is None:
        return False

    membership.assigned_warehouses.add(principal)
    # Le périmètre du membre vient de changer : son jeton de périmètre bascule,
    # et son terminal retirera les tables concernées à la prochaine
    # synchronisation. Sans ce mécanisme, les lignes du dépôt nouvellement
    # accessible seraient derrière son curseur, donc perdues pour toujours.
    return True


# ==============================================================================
# REMISE À ZÉRO D'UN ESSAI
# ==============================================================================

#: Ce qu'une remise à zéro EFFACE, dans l'ordre des dépendances.
#:
#: ┌────────────────────────────────────────────────────────────────────────────┐
#: │ UNE LISTE EXPLICITE, JAMAIS UNE CASCADE.                                  │
#: │                                                                            │
#: │ S'en remettre aux `on_delete` demanderait de les avoir tous relus, et une  │
#: │ seule relation en `PROTECT` ferait échouer l'opération à mi-chemin - sur   │
#: │ un geste destructeur, à l'intérieur d'une transaction qu'on vient          │
#: │ d'ouvrir. Une liste se relit, se teste, et son ordre est une preuve.       │
#: │                                                                            │
#: │ L'ordre va de l'ENFANT vers le PARENT : supprimer une vente avant ses     │
#: │ lignes marcherait par cascade, mais l'écrire ainsi rend l'intention        │
#: │ illisible et masquerait une relation `PROTECT` ajoutée plus tard.          │
#: └────────────────────────────────────────────────────────────────────────────┘
EFFACES_PAR_LA_REMISE_A_ZERO = [
    # --- La trace de synchronisation, en premier : elle référence tout le reste.
    ('sync', 'SyncOperation'),
    ('users', 'UserActivity'),
    ('notifications', 'Notification'),
    ('notifications', 'Alert'),
    ('notifications', 'EmailLog'),

    # --- Les ventes et leur suite.
    ('sales', 'SaleReturnItem'),
    ('sales', 'SaleReturn'),
    ('sales', 'Payment'),
    ('sales', 'SaleItem'),
    # Enfant de `Sale`, comme les lignes : effacé AVANT son parent.
    ('sales', 'SaleCurrencyTotal'),
    ('sales', 'Sale'),
    ('sales', 'QuotationItem'),
    ('sales', 'Quotation'),
    ('sales', 'RegisterSessionCurrencyBalance'),
    ('sales', 'RegisterSession'),

    # --- Les achats. La RÉQUISITION en premier : elle ne référence aucune
    # commande - c'est tout ce qui la distingue d'un bon d'achat - mais elle
    # est bien une donnée d'exploitation de l'essai, et la garder laisserait
    # au marchand une liste de courses qui ne correspond plus à son stock.
    ('purchases', 'RequisitionItem'),
    ('purchases', 'Requisition'),
    ('purchases', 'SupplierPaymentAllocation'),
    ('purchases', 'SupplierPayment'),
    ('purchases', 'PurchaseReturnItem'),
    ('purchases', 'PurchaseReturn'),
    ('purchases', 'GoodsReceiptItem'),
    ('purchases', 'GoodsReceipt'),
    ('purchases', 'PurchaseOrderItem'),
    ('purchases', 'PurchaseOrder'),

    # --- Le stock : les MOUVEMENTS et les comptages, puis les soldes.
    ('inventory', 'InventoryCount'),
    ('inventory', 'InventorySession'),
    ('inventory', 'StockAdjustmentItem'),
    ('inventory', 'StockAdjustment'),
    ('inventory', 'StockTransferItem'),
    ('inventory', 'StockTransfer'),
    # Le registre des lots AVANT les mouvements et les lots, qu'il référence
    # (le lot en `PROTECT`). Il se référence aussi lui-même (une
    # contrepassation désigne la sortie qu'elle rend) : voir `_effacer`.
    ('inventory', 'StockBatchEntry'),
    ('inventory', 'StockMovement'),
    ('inventory', 'StockBatch'),
    ('inventory', 'Stock'),

    # --- La caisse. Les comptages sont des pièces de l'essai, pas des traces
    # de l'éditeur : ils partent avec les mouvements qu'ils mettaient en
    # balance. Enfant d'abord, comme partout dans cette liste.
    ('cashbook', 'CashCountCurrency'),
    ('cashbook', 'CashCount'),
    ('cashbook', 'CashMovement'),
    ('cashbook', 'Expense'),

    # --- La dette et la fidélité des clients. Les CLIENTS restent.
    ('contacts', 'CustomerTransaction'),
    ('contacts', 'CustomerBalance'),

    # --- La dette des fournisseurs. Les FOURNISSEURS restent, comme les
    # clients : un marchand qui remet son essai à zéro ne resaisit pas son
    # carnet d'adresses. Le grand livre AVANT les soldes, il les référence.
    ('contacts', 'SupplierTransaction'),
    ('contacts', 'SupplierBalance'),
    ('settings', 'LoyaltyTransaction'),
    ('settings', 'CustomerLoyalty'),

    # --- Les compteurs de documents : sans eux, la numérotation reprendrait où
    # l'essai l'avait laissée, sur un établissement qui n'a plus aucune pièce.
    ('core', 'DocumentSequence'),
]

#: Ce qu'elle GARDE, et c'est la moitié du contrat.
#:
#: Articles, catégories, marques, unités, tarifs, entrepôts, caisses, moyens de
#: paiement, devises, programme de fidélité, réglages, membres, clients et
#: fournisseurs. Un marchand qui remet son essai à zéro veut refaire ses ventes,
#: pas resaisir son catalogue.
GARDES_PAR_LA_REMISE_A_ZERO = [
    'products.Product', 'products.Category', 'products.Brand', 'products.Unit',
    'products.PriceList', 'products.ProductPrice', 'products.ProductVariant',
    'inventory.Warehouse', 'inventory.StockLocation',
    # L'assortiment fait partie du catalogue : quels articles chaque entrepôt
    # vend. Le remettre à zéro obligerait à tout réaffecter. Son journal suit.
    'inventory.ProductAvailability', 'inventory.ProductAvailabilityEvent',
    'sales.Register', 'sales.PaymentMethod',
    'contacts.Customer', 'contacts.Supplier', 'contacts.SupplierProduct',
    'cashbook.IncomeCategory', 'cashbook.ExpenseCategory',
    'settings.LoyaltyProgram',
    'settings.OrganizationCurrency', 'settings.OrganizationSettings',
    'organizations.Branch', 'organizations.OrganizationMembership',
]


def _effacer(qs) -> None:
    """
    Efface un ensemble de lignes, y compris quand elles se référencent en
    `PROTECT`.

    ⚠ `PROTECT` bloque la suppression d'une ligne encore désignée, MÊME par une
    ligne effacée dans la même opération (c'est `RESTRICT` qui le permet).
    Une écriture du registre des lots désignée par sa contrepassation
    (`reversals`) se refuserait donc. On efface par FEUILLES : d'abord ce que
    rien ne désigne, puis ce qui l'était, jusqu'à vider l'ensemble.
    """
    if not any(
        f.name == 'reversals' for f in qs.model._meta.get_fields() if f.auto_created
    ):
        qs.delete()
        return
    while qs.exists():
        avant = qs.count()
        qs.filter(reversals__isnull=True).delete()
        if qs.count() == avant:
            # Un cycle de références : impossible en écriture normale, et
            # mieux vaut le refus de la base qu'une boucle sans fin.
            qs.delete()


class RemiseAZeroRefusee(Exception):
    """Refus DÉTERMINISTE : l'établissement n'est pas un essai, ou pas confirmé."""


@transaction.atomic
def reset_trial_data(organization, *, confirmation: str, dry_run: bool = False) -> dict:
    """
    Efface les OPÉRATIONS d'un établissement d'essai, et garde sa configuration.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ T8 DU RETOUR DE TEST, DEMANDÉ DEUX FOIS.                                │
    │                                                                          │
    │ « Supprimer les ventes et les opérations effectuées » après un essai.    │
    │ L'annulation comptable d'une vente existe et contrepasse ; ce qui        │
    │ n'existait nulle part, c'est la remise à zéro.                           │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ TROIS VERROUS, ET IL EN FAUT TROIS.

    1. L'abonnement doit être en statut `trial`. Un établissement en production
       porte des pièces comptables et le papier déjà remis à ses clients : rien
       ne doit pouvoir les effacer, pas même son propriétaire.
    2. La `confirmation` doit être le NOM de l'établissement, saisi. Un bouton
       derrière un simple « êtes-vous sûr » se presse par réflexe.
    3. L'appelant vérifie le rôle (`IsTenantOwner`) : ce n'est pas un geste de
       comptoir.

    ⚠ ON N'OFFRE PAS LA SUPPRESSION D'UNE VENTE RÉGLÉE, et c'est pourquoi cette
    opération est globale : effacer une pièce isolée trouerait la série de
    numéros et contredirait le papier déjà remis au client. Ici il ne reste
    AUCUNE pièce, et les compteurs repartent de zéro avec elles.

    `dry_run` rend les mêmes comptes sans rien écrire : c'est ce que l'écran
    montre avant de demander la confirmation.
    """
    from django.apps import apps

    attendu = (organization.name or '').strip()
    if (confirmation or '').strip() != attendu:
        raise RemiseAZeroRefusee(
            f"Saisissez le nom de l'établissement pour confirmer : « {attendu} »."
        )

    abonnement = (
        organization.subscriptions.order_by('-created_at').first()
        if hasattr(organization, 'subscriptions') else None
    )
    if abonnement is None or not abonnement.is_trial:
        raise RemiseAZeroRefusee(
            "La remise à zéro est réservée aux établissements en période d'essai. "
            "Une vente réglée ne s'efface pas : elle s'annule, et la contrepassation "
            "laisse sa trace."
        )

    comptes = {}
    for app_label, nom in EFFACES_PAR_LA_REMISE_A_ZERO:
        modele = apps.get_model(app_label, nom)
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ `with_deleted()`, ET SURTOUT PAS `all_objects`.                  │
        # │                                                                  │
        # │ MESURÉ : `all_objects` n'existe NULLE PART dans ce dépôt - le    │
        # │ balayage ne trouvait que la ligne qui le cherchait. `getattr`     │
        # │ rendait donc toujours `None`, on retombait sur `objects`, et      │
        # │ `TenantSoftDeleteManager` filtre `is_deleted=False`.              │
        # │                                                                  │
        # │ Conséquence sur les sept modèles à suppression douce (`Sale`,     │
        # │ `SaleReturn`, `Quotation`, `Requisition`, `StockTransfer`,        │
        # │ `StockAdjustment`, `InventorySession`) : une vente annulée        │
        # │                                                                   │
        # │ ⚠ `Requisition` N'EN ÉTAIT PAS, ET C'ÉTAIT UN AUTRE DÉFAUT.      │
        # │   Son manager était le `models.Manager` automatique, qui ne filtre │
        # │   rien : elle tombait sur `base.all()` et voyait tout. La phrase   │
        # │   ci-dessus ne vaut donc que depuis que le manager lui a été posé  │
        # │   (session du 2026-10-12) - avant, elle était fausse pour elle, et │
        # │   juste pour les six autres.                                       │
        # │ SURVIVAIT pendant que ses `SaleItem` et ses `Payment` - de        │
        # │ simples `TenantModel` - étaient effacés. Il restait une vente     │
        # │ SANS LIGNES, sous un `DocumentSequence` remis à zéro, et les      │
        # │ comptes rendus au marchand sous-estimaient ce qui reste.          │
        # │                                                                  │
        # │ L'échappatoire réelle est `with_deleted()`, portée par            │
        # │ `SoftDeleteManager` et `TenantSoftDeleteManager`.                 │
        # └──────────────────────────────────────────────────────────────────┘
        base = modele.objects
        complet = (
            base.with_deleted() if hasattr(base, 'with_deleted') else base.all()
        )
        qs = complet.filter(organization=organization)
        n = qs.count()
        if n:
            comptes[f'{app_label}.{nom}'] = n
            if not dry_run:
                _effacer(qs)

    if not dry_run:
        # ┌──────────────────────────────────────────────────────────────────┐
        # │ LE SCALAIRE DE SOLDE SE REMET À ZÉRO AVEC SON GRAND LIVRE.      │
        # │                                                                  │
        # │ `CustomerBalance` et `SupplierBalance` sont effacés ci-dessus,   │
        # │ mais `current_balance` vit sur le CONTACT, que la remise à zéro  │
        # │ garde délibérément. Sans cette ligne, la fiche d'un fournisseur  │
        # │ continuait d'annoncer une dette que plus aucune écriture         │
        # │ n'explique, et son grand livre s'ouvrait vide : le pire des deux │
        # │ états, puisque le chiffre a l'air juste.                          │
        # │                                                                  │
        # │ ⚠ `bulk_update_rows` et surtout pas `update()` nu : ces deux     │
        # │ modèles descendent au tirage, et une écriture en masse qui ne    │
        # │ touche pas `updated_at` est invisible aux terminaux, pour        │
        # │ toujours. Le garde-fou AST du dépôt le refuse d'ailleurs.        │
        # └──────────────────────────────────────────────────────────────────┘
        from apps.core.bulk import bulk_update_rows
        from apps.contacts.models import Customer, Supplier

        for modele in (Customer, Supplier):
            bulk_update_rows(
                modele.objects.with_deleted().filter(
                    organization=organization,
                ).exclude(current_balance=Decimal('0.00')),
                current_balance=Decimal('0.00'),
            )

    if dry_run:
        # ⚠ On annule ce que la transaction aurait pu écrire : `count()` n'écrit
        # rien, mais un `dry_run` qui laisserait la transaction ouverte sur un
        # chemin futur serait un piège.
        transaction.set_rollback(True)

    return comptes
