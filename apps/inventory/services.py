"""
Services pour la gestion des stocks et des lots (FIFO).
"""
from decimal import Decimal
from typing import List, Tuple, Optional
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import InventoryCount, Stock, StockBatch, StockMovement
from apps.core.clock import maintenant


# Les lots ne s'écrivent plus ici : voir `apps.inventory.lots`, seul écrivain
# de `StockBatch.quantity`, et son registre (`StockBatchEntry`). L'ancien
# `FIFOService` ignorait le reste qu'il ne pouvait pas prendre, sautait les lots
# périmés en laissant la vente passer, et écrasait la date d'un lot réemployé.


# ---------------------------------------------------------------------------
# Transitions d'un TRANSFERT de stock.
#
# Elles vivent ICI et non dans la vue parce que DEUX surfaces les déclenchent :
# le back-office par `StockTransferViewSet`, et le terminal mobile par le
# journal d'opérations. Tant que le corps était écrit dans la vue, le
# gestionnaire de synchronisation devait le réécrire - et c'est exactement
# ainsi que la dette client avait déjà divergé (lot 6).
#
# Chacune refuse une transition impossible en levant `TransitionRefusee`. Le
# refus est DÉTERMINISTE : côté journal, il vaut verdict `rejected`, jamais
# `retry`. Réessayer un transfert déjà expédié le réexpédierait.
# ---------------------------------------------------------------------------


class TransitionRefusee(Exception):
    """Refus métier déterministe : à ne JAMAIS réessayer."""


def approve_transfer(transfer, user):
    """Approuve un transfert en attente."""
    
    if transfer.status != 'draft':
        raise TransitionRefusee("Seuls les transferts en brouillon peuvent être approuvés")
    
    transfer.status = 'pending'
    transfer.approved_by = user
    transfer.save()

    # La décision est prise : celui qui a demandé doit l'apprendre, sinon il
    # rouvre son écran toutes les heures pour savoir où il en est.
    from apps.notifications.services import decision_prise

    decision_prise(
        transfer.organization,
        quoi='Le transfert', reference=transfer.reference,
        decidee_par=user, pour=transfer.requested_by, approuvee=True,
        entrepot=transfer.source_warehouse_id,
        action_url='/dashboard/stock/transfers',
    )

    return {'status': 'approved'}


def ship_transfer(transfer, user):
    """Expédie un transfert : le stock quitte l'entrepôt source."""
    
    if transfer.status not in ['draft', 'pending']:
        raise TransitionRefusee("Ce transfert ne peut pas être expédié")
    
    from .packaging import PackagingService
    from .verrous import exiger_hors_inventaire

    with transaction.atomic():
        # Le rayon source ne se vide pas sous un comptage.
        exiger_hors_inventaire(
            transfer.organization, transfer.source_warehouse_id,
            transfer.items.values_list('product_id', flat=True),
        )
        # Déduire le stock de l'entrepôt source
        from apps.inventory.assortiment import exiger_disponible_ici

        for item in transfer.items.select_related('product').all():
            # Verrou de disponibilité AVANT la ligne de stock (ordre des verrous).
            exiger_disponible_ici(item.product_id, transfer.source_warehouse_id)
            product_cost = item.product.cost_price if item.product.cost_price else Decimal('0.00')
            stock, created = Stock.objects.select_for_update().get_or_create(
                organization=transfer.organization,
                product=item.product,
                variant=item.variant,
                warehouse=transfer.source_warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': product_cost}
            )

            if not created and stock.avg_cost == 0 and product_cost > 0:
                stock.avg_cost = product_cost

            quantity_before = stock.quantity

            # Conditionnement : on ne charge pas un contenant scellé qui
            # n'existe pas, et servir la part au détail peut exiger d'en
            # ouvrir un. Le stock est déjà verrouillé, contrat exigé par
            # `ensure_loose_available`.
            loose_shipped = PackagingService.loose_share(
                item.product, item.quantity_requested, item.loose_quantity
            )
            PackagingService.exiger_disponible(
                stock, item.product, item.quantity_requested, 'transférer',
            )
            PackagingService.assert_sealed_available(
                stock, item.product, item.package_quantity,
                action_label='transférer',
            )
            if loose_shipped > 0:
                PackagingService.ensure_loose_available(
                    stock, item.product, loose_shipped,
                    user=user,
                    reference_type='stock_transfer',
                    reference_id=transfer.id,
                )

            # Les lots suivent la marchandise : pris AVANT `stock.save()` (la
            # part non couverte se lit sur le stock d'avant), et retrouvés par
            # la ligne du transfert à la réception ou à l'annulation.
            from . import lots

            prises = lots.sortir(
                organization=transfer.organization, product=item.product,
                variant=item.variant, warehouse=transfer.source_warehouse,
                quantite=item.quantity_requested, ordre=lots.VENTE, user=user,
                line_id=item.id, notes=f"Transfert {transfer.reference}",
            )

            PackagingService.apply_base_delta(
                stock, item.product,
                -item.quantity_requested,
                loose_hint=loose_shipped,
            )
            PackagingService.touch(stock)
            stock.save()

            # Créer le mouvement sortant
            mouvement = StockMovement.objects.create(
                organization=transfer.organization,
                product=item.product,
                variant=item.variant,
                warehouse=transfer.source_warehouse,
                movement_type='transfer_out',
                quantity=-item.quantity_requested,
                unit_cost=stock.avg_cost,
                quantity_before=quantity_before,
                quantity_after=stock.quantity,
                input_package_quantity=item.package_quantity,
                input_loose_quantity=item.loose_quantity,
                packaging_factor=item.packaging_factor,
                reference_type='stock_transfer',
                reference_id=transfer.id,
                notes=f"Transfert {transfer.reference}",
                created_by=user,
                batch=lots.lot_principal(prises),
            )
            lots.rattacher(prises, mouvement)

            item.quantity_shipped = item.quantity_requested
            item.save()
        
        transfer.status = 'in_transit'
        transfer.shipped_at = maintenant()
        transfer.save()
    
    return {'status': 'shipped'}


def receive_transfer(transfer, user, received_items=None):
    """Réceptionne un transfert : le stock entre à destination.

    ``received_items`` porte ce que le magasinier a réellement compté, en
    contenants (« 3 cartons + 2 bouteilles ») ou en total. Absent, on retient
    ce qui a été expédié."""
    
    if transfer.status != 'in_transit':
        raise TransitionRefusee("Seuls les transferts en transit peuvent être reçus")
    
    received_items = received_items or []

    from .packaging import PackagingService
    from .verrous import exiger_hors_inventaire

    with transaction.atomic():
        # Le rayon de destination ne se remplit pas sous un comptage.
        exiger_hors_inventaire(
            transfer.organization, transfer.destination_warehouse_id,
            transfer.items.values_list('product_id', flat=True),
        )
        for item in transfer.items.select_related('product').all():
            # Chercher la quantité reçue dans les données. Elle peut arriver
            # en contenants (« 3 cartons + 2 bouteilles ») : c'est la forme
            # sous laquelle le magasinier compte ce qu'il décharge.
            received_qty = None
            received_loose = None
            for ri in received_items:
                if str(ri.get('id')) != str(item.id):
                    continue
                packages = ri.get('package_quantity')
                loose = ri.get('loose_quantity')
                if packages is not None or loose is not None:
                    received_loose = Decimal(str(loose or 0))
                    received_qty = PackagingService.to_base(
                        item.product, Decimal(str(packages or 0)), received_loose
                    )
                elif ri.get('quantity_received') is not None:
                    received_qty = Decimal(str(ri.get('quantity_received')))
                break

            if received_qty is None:
                received_qty = item.quantity_shipped

            # ┌──────────────────────────────────────────────────────────────┐
            # │ ON NE RÉCEPTIONNE PAS PLUS QUE CE QUI A ÉTÉ EXPÉDIÉ.         │
            # │                                                              │
            # │ La source n'a été débitée que de `quantity_shipped`. Créditer│
            # │ davantage à destination fabrique du stock que personne n'a   │
            # │ chargé, sous un mouvement qui a l'air parfaitement régulier :│
            # │ une faute de frappe suffit, et l'écart ne se voit qu'à       │
            # │ l'inventaire suivant, où il passe pour un surplus inexpliqué.│
            # │                                                              │
            # │ Le refus est DÉTERMINISTE : réessayer donnerait le même      │
            # │ résultat, donc `TransitionRefusee`, que le journal traduit en │
            # │ verdict `rejected` et non en `retry`.                        │
            # └──────────────────────────────────────────────────────────────┘
            nom = item.product.name if item.product_id else str(item.id)
            if received_qty < 0:
                raise TransitionRefusee(
                    f"{nom} : une quantité reçue ne peut pas être négative."
                )
            if received_qty > item.quantity_shipped:
                raise TransitionRefusee(
                    f"{nom} : {received_qty:f} reçus alors que "
                    f"{item.quantity_shipped:f} ont été expédiés. "
                    "On ne réceptionne pas plus que ce qui a été chargé."
                )

            item.quantity_received = received_qty
            item.save()

            # Une réception partielle ne conserve pas forcément le partage
            # d'origine : `loose_share` replafonne la part scellée sur ce qui
            # arrive vraiment.
            loose_received = PackagingService.loose_share(
                item.product,
                received_qty,
                received_loose if received_loose is not None else item.loose_quantity,
            )
            # ┌──────────────────────────────────────────────────────────────┐
            # │ LE PARTAGE SE RECONSTITUE, IL NE SE DIVISE PAS.              │
            # │                                                              │
            # │ `input_package_quantity` valait                              │
            # │ `(received_qty - loose_received) / item.packaging_factor`.   │
            # │ Or `loose_share` découpe au facteur du PRODUIT et la division│
            # │ employait celui FIGÉ sur la ligne : tant que les deux        │
            # │ coïncident le quotient tombe juste, et personne ne le        │
            # │ remarque. Qu'un marchand change son conditionnement pendant  │
            # │ que la marchandise est en route, et « 1,667 PAQUET »         │
            # │ s'enregistrait - définitivement, dans une colonne que le     │
            # │ journal des mouvements et son export reliront toujours.      │
            # │                                                              │
            # │ `split` rend un nombre ENTIER de scellés et reverse le       │
            # │ reliquat au vrac ; les deux compteurs sont pris du même      │
            # │ découpage, donc `paquets × facteur + vrac == quantité` reste │
            # │ vrai quoi qu'il arrive au catalogue entre-temps.             │
            # └──────────────────────────────────────────────────────────────┘
            paquets_recus, vrac_recu = PackagingService.split(
                received_qty, loose_received, item.packaging_factor
            )

            # Récupérer le coût moyen de la source
            product_cost = item.product.cost_price if item.product.cost_price else Decimal('0.00')
            source_stock = Stock.objects.filter(
                organization=transfer.organization,
                product=item.product,
                variant=item.variant,
                warehouse=transfer.source_warehouse
            ).first()
            source_avg_cost = source_stock.avg_cost if source_stock and source_stock.avg_cost > 0 else product_cost
            
            # Ajouter au stock destination avec verrouillage. L'assortiment est
            # vérifié à la création du transfert, et un retrait est bloqué tant
            # qu'il est en route : ce contrôle prend surtout le verrou, AVANT la
            # ligne de stock. La réception ne rend rien disponible d'office.
            from apps.inventory.assortiment import exiger_disponible_ici

            exiger_disponible_ici(item.product_id, transfer.destination_warehouse_id, verbe='le recevoir')
            stock, created = Stock.objects.select_for_update().get_or_create(
                organization=transfer.organization,
                product=item.product,
                variant=item.variant,
                warehouse=transfer.destination_warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': source_avg_cost}
            )
            
            if not created and stock.avg_cost == 0 and source_avg_cost > 0:
                stock.avg_cost = source_avg_cost
            
            quantity_before = stock.quantity
            
            # Mettre à jour le coût moyen pondéré
            if received_qty > 0 and source_avg_cost > 0:
                if stock.quantity > 0:
                    total_existing = stock.quantity * stock.avg_cost
                    total_incoming = received_qty * source_avg_cost
                    stock.avg_cost = (
                        (total_existing + total_incoming) /
                        (stock.quantity + received_qty)
                    ).quantize(Decimal('0.01'))
                else:
                    stock.avg_cost = source_avg_cost
            
            PackagingService.apply_base_delta(
                stock, item.product,
                received_qty,
                loose_hint=loose_received,
            )
            PackagingService.touch(stock)
            stock.save()

            # Les lots arrivent avec la marchandise : même numéro, même date,
            # même coût. Ce qui n'est pas reçu, ou n'avait pas de lot à la
            # source, arrive sans date.
            from . import lots

            prises_recues = lots.crediter_transfert(
                organization=transfer.organization, line_id=item.id,
                recu=received_qty, product=item.product, variant=item.variant,
                destination=transfer.destination_warehouse, user=user,
                notes=f"Transfert {transfer.reference}",
            )

            # Créer le mouvement entrant
            mouvement_recu = StockMovement.objects.create(
                organization=transfer.organization,
                product=item.product,
                variant=item.variant,
                warehouse=transfer.destination_warehouse,
                batch=lots.lot_principal(prises_recues),
                movement_type='transfer_in',
                quantity=received_qty,
                unit_cost=source_avg_cost,
                quantity_before=quantity_before,
                quantity_after=stock.quantity,
                input_package_quantity=(
                    Decimal(paquets_recus) if item.packaging_factor
                    else Decimal('0.000')
                ),
                input_loose_quantity=(
                    vrac_recu if item.packaging_factor else Decimal('0.000')
                ),
                packaging_factor=item.packaging_factor,
                reference_type='stock_transfer',
                reference_id=transfer.id,
                notes=f"Transfert {transfer.reference}",
                created_by=user
            )
            lots.rattacher(prises_recues, mouvement_recu)
        
        transfer.status = 'completed'
        transfer.received_at = maintenant()
        transfer.save()
    
    return {'status': 'received'}


def cancel_transfer(transfer, user):
    """Annule un transfert, et REMET le stock s'il était déjà expédié."""
    
    if transfer.status == 'completed':
        raise TransitionRefusee("Un transfert terminé ne peut pas être annulé")
    
    from .packaging import PackagingService

    from .verrous import exiger_hors_inventaire

    with transaction.atomic():
        # Si déjà expédié, remettre le stock
        if transfer.status == 'in_transit':
            # Remettre en rayon est un mouvement comme un autre : pas sous un
            # comptage. Un transfert en brouillon, lui, s'annule toujours.
            exiger_hors_inventaire(
                transfer.organization, transfer.source_warehouse_id,
                transfer.items.values_list('product_id', flat=True),
            )
            from apps.inventory.assortiment import retablir_si_retire
            from apps.inventory.models import ProductAvailabilityEvent

            for item in transfer.items.select_related('product').all():
                # Remise CORRECTIVE : la marchandise revient à la source.
                retablir_si_retire(
                    transfer.organization_id, item.product_id, transfer.source_warehouse_id,
                    user=user, reference=transfer.reference or '',
                    origine=ProductAvailabilityEvent.Origine.CORRECTION_ANNULATION_TRANSFERT,
                )
                product_cost = item.product.cost_price if item.product.cost_price else Decimal('0.00')
                stock, created = Stock.objects.select_for_update().get_or_create(
                    organization=transfer.organization,
                    product=item.product,
                    variant=item.variant,
                    warehouse=transfer.source_warehouse,
                    defaults={'quantity': Decimal('0.000'), 'avg_cost': product_cost}
                )
                
                if not created and stock.avg_cost == 0 and product_cost > 0:
                    stock.avg_cost = product_cost
                
                quantity_before = stock.quantity
                quantity_to_restore = item.quantity_shipped or Decimal('0.000')

                # Annuler une expédition, c'est décharger le camion : les
                # contenants qui n'ont jamais été ouverts reviennent scellés.
                # Le partage restitué est donc l'exact symétrique de celui
                # retiré à l'expédition.
                loose_to_restore = PackagingService.loose_share(
                    item.product, quantity_to_restore, item.loose_quantity
                )
                PackagingService.apply_base_delta(
                    stock, item.product,
                    quantity_to_restore,
                    loose_hint=loose_to_restore,
                )
                PackagingService.touch(stock)
                stock.save()

                # Créer le mouvement de retour
                # Les lots source retrouvent exactement ce que l'expédition
                # leur avait pris.
                from . import lots

                prises_rendues = lots.rendre(
                    line_id=item.id, user=user,
                    notes=f"Annulation transfert {transfer.reference}",
                )

                if quantity_to_restore > 0:
                    mouvement_rendu = StockMovement.objects.create(
                        organization=transfer.organization,
                        product=item.product,
                        variant=item.variant,
                        warehouse=transfer.source_warehouse,
                        batch=lots.lot_principal(prises_rendues),
                        movement_type='transfer_in',
                        quantity=quantity_to_restore,
                        quantity_before=quantity_before,
                        quantity_after=stock.quantity,
                        input_package_quantity=item.package_quantity,
                        input_loose_quantity=item.loose_quantity,
                        packaging_factor=item.packaging_factor,
                        reference_type='stock_transfer_cancel',
                        reference_id=transfer.id,
                        notes=f"Annulation transfert {transfer.reference}",
                        created_by=user
                    )
                    lots.rattacher(prises_rendues, mouvement_rendu)
        
        transfer.status = 'cancelled'
        transfer.save()
    
    return {'status': 'cancelled'}


# ---------------------------------------------------------------------------
# Transitions d'un AJUSTEMENT de stock. Même partage que les transferts.
# ---------------------------------------------------------------------------


def approve_adjustment(adjustment, user):
    """Approuve et APPLIQUE l'ajustement : le stock bouge ici."""
    
    if adjustment.status != 'draft':
        raise TransitionRefusee("Seuls les ajustements en brouillon peuvent être approuvés")
    
    from .packaging import PackagingService

    from .verrous import exiger_hors_inventaire

    with transaction.atomic():
        exiger_hors_inventaire(
            adjustment.organization, adjustment.warehouse_id,
            adjustment.items.values_list('product_id', flat=True),
        )
        # Appliquer les ajustements
        from apps.inventory.assortiment import exiger_disponible_ici

        for item in adjustment.items.select_related('product').all():
            exiger_disponible_ici(item.product_id, adjustment.warehouse_id, verbe="l'ajuster")
            product_cost = item.product.cost_price if item.product.cost_price else Decimal('0.00')
            stock, created = Stock.objects.select_for_update().get_or_create(
                organization=adjustment.organization,
                product=item.product,
                variant=item.variant,
                warehouse=adjustment.warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': product_cost}
            )
            
            if not created and stock.avg_cost == 0 and product_cost > 0:
                stock.avg_cost = product_cost
            
            quantity_before = stock.quantity
            
            # Mettre à jour le coût moyen si un coût unitaire est fourni
            if item.unit_cost and item.unit_cost > 0 and item.quantity_difference > 0:
                if stock.quantity > 0:
                    total_existing = stock.quantity * stock.avg_cost
                    total_incoming = item.quantity_difference * item.unit_cost
                    stock.avg_cost = (
                        (total_existing + total_incoming) /
                        (stock.quantity + item.quantity_difference)
                    ).quantize(Decimal('0.01'))
                else:
                    stock.avg_cost = item.unit_cost
            
            # Le comptage physique fait foi sur les DEUX canaux : « j'ai
            # compté 3 casiers et 2 bouteilles » se pose tel quel, sans
            # repasser par une division. `reconcile` réaligne `quantity`.
            # Les lots, AVANT d'écrire le comptage : un manquant (constaté
            # après − avant, pas l'écart relevé à la création) sort d'abord ce
            # qui ne se vend plus. Un surplus n'a pas de date connue : il reste
            # hors lot.
            from . import lots

            prises = lots.sortir(
                organization=adjustment.organization, product=item.product,
                variant=item.variant, warehouse=adjustment.warehouse,
                quantite=max(Decimal('0'), quantity_before - item.quantity_counted),
                ordre=lots.COMPTAGE, user=user, line_id=item.id,
                notes=f"Ajustement {adjustment.reference}",
            )

            stock.quantity = item.quantity_counted
            if item.counted_loose_quantity is not None:
                stock.loose_quantity = item.counted_loose_quantity
            if item.counted_package_quantity is not None:
                stock.package_quantity = item.counted_package_quantity
            stock.last_counted_at = timezone.now()
            stock.last_movement_at = timezone.now()
            stock.save()

            # Déterminer le type de mouvement
            if item.quantity_difference > 0:
                movement_type = 'adjustment_in'
            else:
                movement_type = 'adjustment_out'

            # L'écart se relit en contenants dans l'historique : « il
            # manquait 2 cartons + 1 bouteille » parle au marchand, « -25 »
            # non. Le signe reste porté par `quantity`.
            # ⚠ Le partage se RECONSTITUE, il ne se divise pas. `loose_share`
            # découpe au facteur du PRODUIT et la division employait `factor`,
            # qui préfère celui FIGÉ sur la ligne : les deux pouvaient donc
            # diverger, et « 1,667 CARTON » partait en base. `split` rend les
            # deux compteurs d'un même découpage, sous UN seul facteur.
            factor = item.packaging_factor or PackagingService.factor(item.product)
            gap = abs(item.quantity_difference)
            package_gap, loose_gap = (
                PackagingService.split(gap, Decimal('0.000'), factor)
                if factor else (0, Decimal('0.000'))
            )
            package_gap = Decimal(package_gap)

            # Créer le mouvement
            mouvement = StockMovement.objects.create(
                organization=adjustment.organization,
                product=item.product,
                variant=item.variant,
                warehouse=adjustment.warehouse,
                batch=lots.lot_principal(prises),
                movement_type=movement_type,
                quantity=item.quantity_difference,
                unit_cost=item.unit_cost,
                quantity_before=quantity_before,
                quantity_after=stock.quantity,
                input_package_quantity=package_gap,
                input_loose_quantity=loose_gap,
                packaging_factor=factor,
                reference_type='stock_adjustment',
                reference_id=adjustment.id,
                notes=f"Ajustement {adjustment.reference}: {adjustment.get_adjustment_type_display()}",
                created_by=user
            )
            lots.rattacher(prises, mouvement)
        
        adjustment.status = 'approved'
        adjustment.approved_by = user
        adjustment.approved_at = maintenant()
        adjustment.save()

    # ⚠ HORS du `atomic` : prévenir n'est pas une partie de l'écriture
    # comptable, et un défaut de livraison ne doit pas annuler un ajustement
    # de stock déjà appliqué.
    from apps.notifications.services import decision_prise

    decision_prise(
        adjustment.organization,
        quoi="L'ajustement", reference=adjustment.reference,
        decidee_par=user, pour=adjustment.created_by, approuvee=True,
        entrepot=adjustment.warehouse_id,
        action_url='/dashboard/stock/adjustments',
    )

    return {'status': 'approved'}


def reject_adjustment(adjustment, user):
    """Rejette un ajustement en brouillon. Le stock ne bouge pas."""
    
    if adjustment.status != 'draft':
        raise TransitionRefusee("Seuls les ajustements en brouillon peuvent être rejetés")
    
    adjustment.status = 'rejected'
    adjustment.save()

    from apps.notifications.services import decision_prise

    decision_prise(
        adjustment.organization,
        quoi="L'ajustement", reference=adjustment.reference,
        decidee_par=user, pour=adjustment.created_by, approuvee=False,
        entrepot=adjustment.warehouse_id,
        action_url='/dashboard/stock/adjustments',
    )

    return {'status': 'rejected'}


# ---------------------------------------------------------------------------
# Déconditionnement manuel.
# ---------------------------------------------------------------------------


def unpack_stock(stock, user, packages=1):
    """
    Ouvre un ou plusieurs conditionnements sans attendre une vente.

    Sert au vendeur qui anticipe, et débloque le cas où le déconditionnement
    automatique est désactivé sur le produit.

    Corps partagé entre `StockViewSet.unpack` et le journal du terminal : c'est
    un geste de comptoir, il doit fonctionner hors ligne.
    """
    from .packaging import PackagingService

    try:
        packages = int(packages)
    except (TypeError, ValueError):
        packages = 0
    if packages < 1:
        raise TransitionRefusee("Indiquez combien de conditionnements ouvrir.")

    product = stock.product
    factor = PackagingService.factor(product)
    if factor is None:
        raise TransitionRefusee("Ce produit n'est pas vendu par conditionnement.")

    from .verrous import exiger_hors_inventaire

    with transaction.atomic():
        # Ouvrir un carton déplace des unités entre canaux : le comptage, qui
        # relève les deux canaux, ne s'y retrouverait plus.
        exiger_hors_inventaire(stock.organization, stock.warehouse_id, [stock.product_id])
        locked = Stock.objects.select_for_update().get(pk=stock.pk)
        _, loose = PackagingService.stored_split(locked, factor)
        opened, _movement = PackagingService.ensure_loose_available(
            locked, product,
            needed_loose=loose + packages * factor,
            user=user,
            reference_type='manual_unpack',
            force=True,
        )
        locked.last_movement_at = timezone.now()
        locked.save()

    locked.refresh_from_db()
    return {
        'packages_opened': opened,
        'stock_display': PackagingService.format_quantity(
            product, locked.quantity, locked.loose_quantity
        ),
    }


# ---------------------------------------------------------------------------
# Transitions d'une SESSION D'INVENTAIRE.
#
# Même partage que les transferts : le back-office et le journal du terminal
# appellent ces fonctions, il n'y a plus qu'un corps. C'est ici que se joue le
# meilleur usage mobile du produit - on compte debout dans le rayon, souvent
# sans réseau - donc chaque transition doit être rejouable par le journal.
# ---------------------------------------------------------------------------


def target_products(session):
    """
    Produits visés par la session, selon son périmètre.

    Extrait de la vue avec le reste : le journal démarre des sessions, et il
    doit cibler exactement les mêmes produits que le back-office.

    `Category.subtree_ids` est une méthode de CLASSE, et prend la liste des
    racines. L'appeler sur une instance sans argument lève `TypeError` : toute
    session portant sur une catégorie échouait donc au démarrage, en 500, des
    deux côtés (vue et journal). Aucun test ne l'avait vu, tous démarrant des
    sessions de périmètre `full`. Un seul parcours pour toutes les racines, ce
    qui est aussi ce qu'il fallait faire : une descente par catégorie visée
    rejouerait la même hiérarchie autant de fois qu'il y a de racines.
    """
    from django.db.models import F
    from apps.products.models import Category, Product

    base_qs = Product.objects.filter(
        organization=session.organization, is_active=True, track_inventory=True,
    )
    if session.scope_type == 'category':
        ids = Category.subtree_ids(list(session.categories.values_list('id', flat=True)))
        base_qs = base_qs.filter(category_id__in=ids)
    elif session.scope_type == 'product':
        base_qs = base_qs.filter(id__in=session.products.values_list('id', flat=True))

    # Seuls les produits RÉELLEMENT présents dans l'entrepôt, disponibles.
    return base_qs.filter(
        stocks__warehouse=session.warehouse,
        stocks__variant__isnull=True,
        stocks__quantity__gt=F('stocks__reserved_quantity'),
    ).distinct()


def start_inventory_session(session, user):
    """
    Démarre une session : verrouille le stock ciblé, en prend un INSTANTANÉ et
    engendre les lignes de comptage.

    L'instantané compte : la ligne retient le stock théorique ET sa part vrac au
    moment du départ. Sans elle, l'écart se comparerait à un attendu redécoupé
    au conditionnement du jour, c'est-à-dire à un attendu qui n'a jamais existé.
    """
    from .packaging import PackagingService

    if session.status != 'draft':
        raise TransitionRefusee(
            "Seules les sessions en brouillon peuvent être démarrées"
        )

    with transaction.atomic():
        lignes = []
        for product in target_products(session):
            stock = Stock.objects.filter(
                organization=session.organization,
                product=product,
                warehouse=session.warehouse,
                variant=None,
            ).first()

            quantite = stock.quantity if stock else Decimal('0.000')
            cout = Decimal('0.00')
            if stock and stock.avg_cost > 0:
                cout = stock.avg_cost
            elif product.cost_price:
                cout = product.cost_price

            lignes.append(InventoryCount(
                organization=session.organization,
                session=session,
                product=product,
                variant=None,
                quantity_expected=quantite,
                expected_loose_quantity=(
                    stock.loose_quantity if stock else Decimal('0.000')
                ),
                packaging_factor=PackagingService.factor(product),
                unit_cost=cout,
            ))

        InventoryCount.objects.bulk_create(lignes)

        session.status = 'in_progress'
        session.is_stock_locked = True
        session.started_at = maintenant()
        session.save()

    return session


def record_inventory_counts(session, user, lignes=None):
    """
    Enregistre le comptage d'une ou plusieurs lignes.

    Le comptage arrive en « X conditionnements + Y unités » dès que la ligne
    porte un facteur : c'est la forme sous laquelle on compte un rayon. La
    saisie simple reste acceptée pour les produits vendus à l'unité.

    Une ligne inconnue est IGNORÉE, pas refusée : un lot de comptages envoyé
    depuis un terminal ne doit pas être condamné en entier par une ligne
    supprimée entre-temps.
    """
    if session.status != 'in_progress':
        raise TransitionRefusee(
            "L'inventaire doit être en cours pour enregistrer des comptages"
        )

    lignes = lignes or []
    if not lignes:
        raise TransitionRefusee("Aucun comptage fourni")

    modifiees = []
    with transaction.atomic():
        for item in lignes:
            identifiant = item.get('id')
            compte = item.get('quantity_counted')
            notes = item.get('notes', '')

            if identifiant is None or compte is None:
                continue

            try:
                ligne = InventoryCount.objects.select_for_update().get(
                    id=identifiant, session=session,
                )
            except InventoryCount.DoesNotExist:
                continue

            paquets = item.get('counted_package_quantity')
            vrac = item.get('counted_loose_quantity')
            if ligne.packaging_factor and (paquets is not None or vrac is not None):
                ligne.counted_package_quantity = Decimal(str(paquets or 0))
                ligne.counted_loose_quantity = Decimal(str(vrac or 0))
            else:
                ligne.quantity_counted = Decimal(str(compte))
                ligne.counted_loose_quantity = Decimal(str(compte))
            ligne.is_counted = True
            ligne.counted_by = user
            ligne.counted_at = maintenant()
            if notes:
                ligne.notes = notes
            ligne.save()
            modifiees.append(str(ligne.id))

    return {
        'status': 'counted',
        'updated_count': len(modifiees),
        'updated_ids': modifiees,
    }


def submit_inventory_session(session, user):
    """
    Soumet la session pour révision, une fois TOUT compté.

    Le refus sur les lignes non comptées est volontaire : une session soumise à
    moitié appliquerait des écarts sur les seuls produits regardés, et
    laisserait croire que les autres sont justes.
    """
    from django.db.models import Sum

    if session.status != 'in_progress':
        raise TransitionRefusee("Seules les sessions en cours peuvent être soumises")

    manquants = session.counts.filter(is_counted=False).count()
    if manquants > 0:
        raise TransitionRefusee(
            f"{manquants} produit(s) n'ont pas encore été comptés"
        )

    totaux = session.counts.aggregate(
        total_expected=Sum('quantity_expected'),
        total_counted=Sum('quantity_counted'),
        total_diff=Sum('quantity_difference'),
        total_diff_value=Sum('difference_value'),
    )
    session.total_expected_quantity = totaux['total_expected'] or Decimal('0.000')
    session.total_counted_quantity = totaux['total_counted'] or Decimal('0.000')
    session.total_difference_quantity = totaux['total_diff'] or Decimal('0.000')
    session.total_difference_value = totaux['total_diff_value'] or Decimal('0.00')
    session.status = 'review'
    session.completed_at = maintenant()
    session.save()

    return session


def validate_inventory_session(session, user):
    """
    Valide la session : APPLIQUE les écarts au stock, écrit les mouvements et
    déverrouille.

    **Le comptage physique écrase les DEUX canaux.** Un rayon compté constate ce
    qui s'y trouve ; conserver l'ancien partage continuerait d'annoncer des
    contenants scellés qui n'existent plus.
    """
    if session.status != 'review':
        raise TransitionRefusee("Seules les sessions en révision peuvent être validées")

    with transaction.atomic():
        for ligne in session.counts.filter(is_counted=True).select_related('product'):
            if ligne.quantity_difference == 0:
                continue

            cout = ligne.unit_cost or (ligne.product.cost_price or Decimal('0.00'))
            stock, cree = Stock.objects.select_for_update().get_or_create(
                organization=session.organization,
                product=ligne.product,
                variant=ligne.variant,
                warehouse=session.warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': cout},
            )
            if not cree and stock.avg_cost == 0 and cout > 0:
                stock.avg_cost = cout

            avant = stock.quantity
            # Un manquant d'inventaire sort d'abord ce qui ne se vend plus ; un
            # surplus reste sans date. Avant `stock.save()`, comme toute sortie.
            from . import lots

            prises = lots.sortir(
                organization=session.organization, product=ligne.product,
                variant=ligne.variant, warehouse=session.warehouse,
                quantite=max(Decimal('0'), avant - ligne.quantity_counted),
                ordre=lots.COMPTAGE, user=user, line_id=ligne.id,
                notes=f"Inventaire {session.reference}",
            )
            stock.quantity = ligne.quantity_counted
            if ligne.packaging_factor:
                stock.loose_quantity = ligne.counted_loose_quantity
                stock.package_quantity = (
                    ligne.counted_package_quantity or Decimal('0.000')
                )
            stock.last_counted_at = timezone.now()
            stock.last_movement_at = timezone.now()
            stock.save()

            mouvement = StockMovement.objects.create(
                organization=session.organization,
                product=ligne.product,
                variant=ligne.variant,
                warehouse=session.warehouse,
                batch=lots.lot_principal(prises),
                movement_type=(
                    'adjustment_in' if ligne.quantity_difference > 0
                    else 'adjustment_out'
                ),
                quantity=ligne.quantity_difference,
                unit_cost=ligne.unit_cost,
                quantity_before=avant,
                quantity_after=stock.quantity,
                reference_type='inventory_session',
                reference_id=session.id,
                notes=f"Inventaire {session.reference}: {session.name}",
                created_by=user,
            )
            lots.rattacher(prises, mouvement)

        session.status = 'validated'
        session.is_stock_locked = False
        session.validated_at = maintenant()
        session.validated_by = user
        session.save()

    return session


def cancel_inventory_session(session, user):
    """Annule la session. Le stock ne bouge pas, et se déverrouille."""
    if session.status in ['validated', 'cancelled']:
        raise TransitionRefusee("Cette session ne peut pas être annulée")

    session.status = 'cancelled'
    session.is_stock_locked = False
    session.save()
    return session
