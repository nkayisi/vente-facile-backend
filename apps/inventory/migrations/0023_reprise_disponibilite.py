"""
La reprise de l'assortiment : où chaque article existant devient disponible.

┌──────────────────────────────────────────────────────────────────────────────┐
│ REPRISE STRICTE, DÉCIDÉE AVEC L'UTILISATEUR.                                │
│                                                                              │
│ Un article devient disponible là où il a DÉJÀ une ligne de stock, même à    │
│ zéro : c'est là qu'il a été reçu, vendu ou compté. Un article sans aucune   │
│ ligne (un service, un article créé mais jamais approvisionné) n'est         │
│ disponible NULLE PART : le propriétaire le retrouve sous le filtre           │
│ « Disponibles nulle part » et l'affecte.                                    │
│                                                                              │
│ S'y ajoutent les paires qu'une opération EN COURS suppose déjà : la source  │
│ et la destination d'un transfert en route, l'entrepôt d'une commande        │
│ d'achat ouverte, celui d'un ajustement en attente. Sans elles, leur         │
│ réception ou leur approbation serait refusée le jour J, sur une marchandise │
│ que personne n'a décidé de retirer.                                          │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ `created_at` ET `updated_at` SONT POSÉS À LA MAIN : `bulk_create` ne passe pas
  par `save()`, et la table descend au tirage par `(updated_at, id)`.

⚠ REJOUABLE : `ignore_conflicts=True` sur la contrainte d'unicité de la paire,
  et un événement `reprise` n'est écrit que pour une paire créée ICI.
"""
import uuid

from django.db import migrations
from django.utils import timezone

LOT = 2000


def _paires_du_stock(apps):
    Stock = apps.get_model('inventory', 'Stock')
    for org, product, warehouse in (
        Stock.objects.filter(warehouse__is_deleted=False, product__is_deleted=False)
        .order_by()
        .values_list('organization_id', 'product_id', 'warehouse_id')
        .distinct()
        .iterator(chunk_size=LOT)
    ):
        yield org, product, warehouse


def _paires_en_cours(apps):
    StockTransferItem = apps.get_model('inventory', 'StockTransferItem')
    StockAdjustmentItem = apps.get_model('inventory', 'StockAdjustmentItem')
    PurchaseOrderItem = apps.get_model('purchases', 'PurchaseOrderItem')

    transferts = (
        StockTransferItem.objects.filter(transfer__is_deleted=False, product__is_deleted=False)
        .exclude(transfer__status__in=['completed', 'cancelled'])
        .values_list('organization_id', 'product_id',
                     'transfer__source_warehouse_id', 'transfer__destination_warehouse_id')
    )
    for org, product, source, destination in transferts.iterator(chunk_size=LOT):
        yield org, product, source
        yield org, product, destination

    commandes = (
        PurchaseOrderItem.objects.filter(
            purchase_order__is_deleted=False, product__is_deleted=False,
            purchase_order__warehouse__isnull=False,
        )
        .exclude(purchase_order__status__in=['received', 'cancelled'])
        .values_list('organization_id', 'product_id', 'purchase_order__warehouse_id')
    )
    yield from commandes.iterator(chunk_size=LOT)

    ajustements = (
        StockAdjustmentItem.objects.filter(adjustment__is_deleted=False, product__is_deleted=False)
        .filter(adjustment__status__in=['draft', 'pending'])
        .values_list('organization_id', 'product_id', 'adjustment__warehouse_id')
    )
    yield from ajustements.iterator(chunk_size=LOT)


def reprendre(apps, schema_editor):
    Warehouse = apps.get_model('inventory', 'Warehouse')
    ProductAvailability = apps.get_model('inventory', 'ProductAvailability')
    ProductAvailabilityEvent = apps.get_model('inventory', 'ProductAvailabilityEvent')

    vivants = set(Warehouse.objects.filter(is_deleted=False).values_list('id', flat=True))
    deja = set(ProductAvailability.objects.values_list('product_id', 'warehouse_id'))
    maintenant = timezone.now()

    vues = set()
    lignes, evenements = [], []

    def vider():
        ProductAvailability.objects.bulk_create(lignes, ignore_conflicts=True)
        ProductAvailabilityEvent.objects.bulk_create(evenements)
        lignes.clear()
        evenements.clear()

    def retenir(org, product, warehouse):
        if not (org and product and warehouse) or warehouse not in vivants:
            return
        cle = (product, warehouse)
        if cle in vues or cle in deja:
            return
        vues.add(cle)
        lignes.append(ProductAvailability(
            id=uuid.uuid4(), organization_id=org, product_id=product, warehouse_id=warehouse,
            since=maintenant, created_at=maintenant, updated_at=maintenant,
            is_deleted=False,
        ))
        evenements.append(ProductAvailabilityEvent(
            id=uuid.uuid4(), organization_id=org, product_id=product, warehouse_id=warehouse,
            action='ajout', origine='reprise', created_at=maintenant, updated_at=maintenant,
        ))
        if len(lignes) >= LOT:
            vider()

    for paire in _paires_du_stock(apps):
        retenir(*paire)
    for paire in _paires_en_cours(apps):
        retenir(*paire)
    vider()


def defaire(apps, schema_editor):
    apps.get_model('inventory', 'ProductAvailabilityEvent').objects.all().delete()
    apps.get_model('inventory', 'ProductAvailability').objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0022_disponibilite_des_articles'),
        ('purchases', '0008_requisitions'),
    ]

    operations = [
        migrations.RunPython(reprendre, defaire),
    ]
