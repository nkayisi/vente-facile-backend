"""
Services métier pour l'app Sales.

Centralise la logique de décrémentation/réincrémentation du stock pour
éviter la duplication entre SaleCreateSerializer.create, SaleViewSet.add_payment
et SaleViewSet.cancel.
"""
from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from apps.core.bulk import bulk_update_rows
from apps.core.exceptions import StockInsuffisant

logger = logging.getLogger(__name__)


TWO_PLACES = Decimal('0.01')


class SaleStockService:
    """Centralise la décrémentation et la restitution du stock pour une vente."""

    @staticmethod
    def is_committed(sale) -> bool:
        """True si le stock a déjà été décrémenté pour cette vente (StockMovement de type sale)."""
        from apps.inventory.models import StockMovement
        return StockMovement.objects.filter(
            reference_type='sale',
            reference_id=sale.id,
            movement_type='sale',
        ).exists()

    @staticmethod
    def decrement_au_reglement(sale, user):
        """
        Le décrément différé d'une ANCIENNE vente à crédit, quand son solde est payé.

        ┌──────────────────────────────────────────────────────────────────┐
        │ UN RÈGLEMENT NE SE REFUSE PAS POUR UN RAYON VIDE.                │
        │                                                                  │
        │ Depuis le 20 octobre 2026, une vente sort son stock à l'émission │
        │ (`apply_decrement` sort alors sur `is_committed`). Seules les    │
        │ ventes à crédit d'avant attendent encore le leur, qui part au    │
        │ paiement du solde. La marchandise est chez le client depuis des  │
        │ semaines : refuser son argent parce que le rayon ne la compte    │
        │ plus serait pire que l'écart. Le décrément est alors abandonné,  │
        │ NOMMÉ au journal, et `verifier_deploiement` compte ces ventes.   │
        └──────────────────────────────────────────────────────────────────┘
        """
        # ⚠ Une marchandise remise au client il y a des semaines ne se refuse
        # pas non plus pour un lot périmé depuis : sans cette tolérance,
        # `LotPerime` (un `StockInsuffisant`) ferait abandonner le décrément.
        from apps.inventory.peremption import tolerance_peremption

        try:
            with transaction.atomic(), tolerance_peremption(sale.organization):
                SaleStockService.apply_decrement(sale, user)
        except StockInsuffisant as exc:
            logger.warning(
                "Vente %s réglée sans sortie de stock : %s", sale.reference, exc,
            )

    @staticmethod
    @transaction.atomic
    def apply_decrement(sale, user):
        """
        Décrémente le stock pour chaque item de la vente (avec FIFO sur les lots
        si le produit a un suivi de stock). Refuse toute ligne au-delà du stock
        (`exiger_disponible`, re-vérifié sous le verrou).

        Idempotent : ne fait rien si `is_committed(sale)` est True.
        """
        from apps.inventory import lots
        from apps.inventory.models import Stock, StockMovement
        from apps.inventory.packaging import PackagingService
        from apps.inventory.peremption import exiger_vendable, quantites_perimees

        if SaleStockService.is_committed(sale):
            return

        warehouse = sale.warehouse
        if not warehouse:
            return

        # Si la vente provient d'une conversion de devis et a réservé du
        # stock, libérer la réservation avant le décrément effectif. Sinon
        # ``reserved_quantity`` resterait gonflée alors que ``quantity``
        # baisse, biaisant ``available_quantity`` négativement.
        if sale.stock_reserved:
            SaleStockService.release_reservation(sale, user)

        org = sale.organization
        items = list(sale.items.select_related('product', 'variant').order_by('product_id'))
        # La part périmée de chaque rayon, lue UNE fois pour toute la vente :
        # une requête par ligne coûtait autant d'allers-retours qu'un panier a
        # d'articles, sous les verrous de stock.
        perimes = quantites_perimees(org, warehouse, [
            (i.product_id, i.variant_id) for i in items if i.product.track_inventory
        ])

        for item in items:
            if not item.product.track_inventory:
                continue

            # ⚠ LE VERROU DU STOCK D'ABORD, LES LOTS ENSUITE. Les lots étaient
            # pris ici, avant la ligne de stock, quand une saisie manuelle
            # prenait la ligne de stock avant les lots : deux gestes simultanés
            # sur le même article pouvaient s'interbloquer.
            # Stock agrégé : verrou, contrôle du disponible, décrément
            product_cost = item.product.cost_price or Decimal('0.00')
            cost = item.cost_price if item.cost_price and item.cost_price > 0 else product_cost
            stock, created = Stock.objects.select_for_update().get_or_create(
                organization=org,
                product=item.product,
                variant=item.variant,
                warehouse=warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': cost},
            )
            if not created and stock.avg_cost == 0 and cost > 0:
                stock.avg_cost = cost

            quantity_before = stock.quantity

            # Conditionnement - sous le verrou pris ci-dessus, ce qui empêche
            # deux ventes simultanées d'ouvrir chacune un emballage pour le
            # même besoin.
            package_quantity = item.package_quantity or Decimal('0.000')
            loose_needed = item.loose_quantity

            # Vendre en gros exige des emballages encore scellés : on ne remet
            # pas des unités déjà sorties dans un emballage neuf.
            PackagingService.assert_sealed_available(
                stock, item.product, package_quantity
            )

            # Servir au détail : ouvrir juste ce qu'il faut, sans interrompre le
            # caissier. Les mouvements créés sont rattachés à la vente et
            # remontés dans la réponse pour l'informer.
            if loose_needed > 0:
                PackagingService.ensure_loose_available(
                    stock, item.product, loose_needed, user=user,
                    reference_type='sale', reference_id=sale.id,
                )

            # Toute la transaction se défait si une ligne manque de stock.
            PackagingService.exiger_disponible(stock, item.product, item.quantity, 'vendre')
            # Puis le VENDABLE : ce qui n'existe qu'en lots périmés ne se vend pas.
            exiger_vendable(
                item.product, item.quantity, stock.available_quantity,
                perimes.get((item.product_id, item.variant_id)),
            )
            # Les lots, AVANT `stock.save()` : en date d'abord, échéance la plus
            # proche d'abord ; les périmés en dernier (atteints seulement sous la
            # tolérance d'un ancien terminal).
            prises = lots.sortir(
                organization=org, product=item.product, variant=item.variant,
                warehouse=warehouse, quantite=item.quantity, ordre=lots.VENTE,
                user=user, line_id=item.id, notes=f"Vente {sale.reference}",
            )

            # Les deux canaux se décrémentent séparément, chacun dans son
            # compteur : la vente en gros retire des conditionnements scellés,
            # la vente au détail retire des unités déjà ouvertes.
            PackagingService.apply_delta(
                stock, item.product,
                delta_packages=-package_quantity,
                delta_loose=-loose_needed,
            )
            stock.last_movement_at = timezone.now()
            stock.save()

            mouvement = StockMovement.objects.create(
                organization=org,
                product=item.product,
                variant=item.variant,
                warehouse=warehouse,
                batch=lots.lot_principal(prises) or item.batch,
                movement_type='sale',
                quantity=-item.quantity,
                unit_cost=item.cost_price,
                quantity_before=quantity_before,
                quantity_after=stock.quantity,
                input_package_quantity=package_quantity,
                input_loose_quantity=loose_needed,
                packaging_factor=item.packaging_factor,
                reference_type='sale',
                reference_id=sale.id,
                notes=f"Vente {sale.reference}",
                created_by=user,
            )
            lots.rattacher(prises, mouvement)

    @staticmethod
    @transaction.atomic
    def reserve_stock(sale, user):
        """
        Réserve du stock pour une vente (conversion de devis).

        Incrémente ``Stock.reserved_quantity`` pour chaque item, sous lock.
        Marque ``sale.stock_reserved = True`` pour rendre l'opération
        idempotente. Lève ``StockInsuffisant`` si la quantité disponible
        (``quantity - reserved_quantity``) est insuffisante.

        À appeler à la conversion d'un Quotation → Sale, pour empêcher
        qu'un autre cashier ne vende les mêmes unités pendant la fenêtre
        entre conversion et encaissement.
        """
        from apps.inventory.models import Stock

        if sale.stock_reserved:
            return

        warehouse = sale.warehouse
        if not warehouse:
            return

        org = sale.organization

        for item in sale.items.select_related('product', 'variant').order_by('product_id'):
            if not item.product.track_inventory:
                continue

            stock = Stock.objects.select_for_update().filter(
                organization=org,
                product=item.product,
                variant=item.variant,
                warehouse=warehouse,
            ).first()

            if stock is None:
                raise StockInsuffisant(
                    f"Stock indisponible pour {item.product.name} "
                    f"dans l'entrepôt {warehouse.name}."
                )

            available = stock.quantity - stock.reserved_quantity
            if item.quantity > available:
                raise StockInsuffisant(
                    f"Stock disponible insuffisant pour {item.product.name}. "
                    f"Disponible (hors réservations) : {available}, "
                    f"demandé : {item.quantity}."
                )

            stock.reserved_quantity = stock.reserved_quantity + item.quantity
            stock.save()

        sale.stock_reserved = True
        sale.save(update_fields=['stock_reserved'])

    @staticmethod
    @transaction.atomic
    def release_reservation(sale, user):
        """
        Libère la réservation faite par ``reserve_stock``. Idempotent :
        ne fait rien si ``sale.stock_reserved`` est ``False``.

        À appeler :
        - Avant la décrémentation effective (``apply_decrement``) pour
          libérer la réservation avant que ``Stock.quantity`` soit modifié.
        - À l'annulation d'une vente en pending qui n'avait pas encore été
          encaissée mais avait réservé son stock.
        """
        from apps.inventory.models import Stock
        from decimal import Decimal as _D

        if not sale.stock_reserved:
            return

        warehouse = sale.warehouse
        if not warehouse:
            sale.stock_reserved = False
            sale.save(update_fields=['stock_reserved'])
            return

        org = sale.organization

        for item in sale.items.select_related('product', 'variant').order_by('product_id'):
            if not item.product.track_inventory:
                continue

            stock = Stock.objects.select_for_update().filter(
                organization=org,
                product=item.product,
                variant=item.variant,
                warehouse=warehouse,
            ).first()

            if stock is None:
                continue

            stock.reserved_quantity = max(
                _D('0.000'), stock.reserved_quantity - item.quantity
            )
            stock.save()

        sale.stock_reserved = False
        sale.save(update_fields=['stock_reserved'])

    @staticmethod
    @transaction.atomic
    def revert(sale, user):
        """
        Ré-incrémente le stock pour chaque item (mouvements `return_in`).
        Ne fait rien si le stock n'avait pas été décrémenté.

        Les mouvements de déconditionnement de la vente ne sont **pas** annulés :
        un emballage ouvert le reste. Ils portent `quantity = 0`, ils
        n'influencent donc aucun total.
        """
        from apps.inventory.models import Stock, StockMovement
        from apps.inventory.packaging import PackagingService

        if not SaleStockService.is_committed(sale):
            return

        warehouse = sale.warehouse
        if not warehouse:
            return

        org = sale.organization

        # Remettre en rayon une vente annulée est un mouvement comme un autre :
        # pas sous un comptage (décision du 2026-11-13). L'annulation entière
        # est refusée, plutôt qu'une annulation sans remise en stock qui
        # laisserait le rayon court de ce que le client a rendu.
        from apps.inventory.verrous import exiger_hors_inventaire
        exiger_hors_inventaire(
            org, warehouse.id,
            sale.items.filter(product__track_inventory=True).values_list('product_id', flat=True),
        )

        from apps.inventory.assortiment import retablir_si_retire
        from apps.inventory.models import ProductAvailabilityEvent

        for item in sale.items.select_related('product', 'variant').order_by('product_id'):
            if not item.product.track_inventory:
                continue

            # Remise CORRECTIVE : le client rend ce qu'il a acheté ; l'article
            # redevient disponible d'office s'il avait été retiré, et c'est tracé.
            retablir_si_retire(
                org, item.product_id, warehouse.id, user=user, reference=sale.reference or '',
                origine=ProductAvailabilityEvent.Origine.CORRECTION_ANNULATION_VENTE,
            )
            product_cost = item.product.cost_price or Decimal('0.00')
            cost = item.cost_price if item.cost_price and item.cost_price > 0 else product_cost
            stock, created = Stock.objects.select_for_update().get_or_create(
                organization=org,
                product=item.product,
                variant=item.variant,
                warehouse=warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': cost},
            )
            if not created and stock.avg_cost == 0 and cost > 0:
                stock.avg_cost = cost

            quantity_before = stock.quantity

            # Recalcul du coût moyen pondéré au retour
            if cost > 0 and item.quantity > 0:
                if stock.quantity > 0:
                    total_existing = stock.quantity * stock.avg_cost
                    total_incoming = item.quantity * item.cost_price
                    stock.avg_cost = (
                        (total_existing + total_incoming) /
                        (stock.quantity + item.quantity)
                    ).quantize(TWO_PLACES)
                else:
                    stock.avg_cost = item.cost_price

            # Les unités reviennent en vrac : un client qui rend 2 bouteilles ne
            # reconstitue pas un emballage scellé, même si la ligne d'origine
            # portait sur des conditionnements entiers.
            PackagingService.apply_delta(
                stock, item.product,
                delta_packages=0,
                delta_loose=item.quantity,
            )
            stock.last_movement_at = timezone.now()
            stock.save()

            # Les lots retrouvent exactement ce que la vente leur a pris (moins
            # ce qu'un retour partiel leur a déjà rendu). Une vente d'avant le
            # registre ne retrouve rien : la marchandise revient sans date.
            from apps.inventory import lots

            prises = lots.rendre(
                line_id=item.id, user=user, notes=f"Annulation vente {sale.reference}",
            )

            mouvement = StockMovement.objects.create(
                organization=org,
                product=item.product,
                variant=item.variant,
                warehouse=warehouse,
                batch=lots.lot_principal(prises),
                movement_type='return_in',
                quantity=item.quantity,
                unit_cost=item.cost_price,
                quantity_before=quantity_before,
                quantity_after=stock.quantity,
                # Le retour se relit dans ses propres termes : tout revient en
                # vrac. Sans ces champs, l'historique d'une annulation se lisait
                # en unités brutes, contrairement à celui d'un retour client.
                input_package_quantity=Decimal('0.000'),
                input_loose_quantity=item.quantity,
                packaging_factor=item.packaging_factor,
                reference_type='sale_cancel',
                reference_id=sale.id,
                notes=f"Annulation vente {sale.reference}",
                created_by=user,
            )
            lots.rattacher(prises, mouvement)

    @staticmethod
    @transaction.atomic
    def apply_return(sale_return, user):
        """
        Remet en stock les articles d'un retour client approuvé.

        Extrait de ``SaleReturnViewSet.approve``, où il dupliquait le recalcul de
        coût moyen de ``revert``. Les garder séparés aurait obligé à maintenir
        la mise à jour du vrac à deux endroits.

        Les unités reviennent **en vrac** : un client qui rend 2 bouteilles ne
        reconstitue pas un emballage scellé.
        """
        from apps.inventory.models import Stock, StockMovement
        from apps.inventory.packaging import PackagingService

        original_sale = sale_return.original_sale
        warehouse = original_sale.warehouse
        if not warehouse:
            return

        org = sale_return.organization

        from apps.inventory.verrous import exiger_hors_inventaire
        exiger_hors_inventaire(
            org, warehouse.id,
            sale_return.items.filter(
                restock=True, original_item__product__track_inventory=True,
            ).values_list('original_item__product_id', flat=True),
        )

        items = (
            sale_return.items.filter(restock=True)
            .select_related('original_item__product', 'original_item__variant')
            .order_by('original_item__product_id')
        )

        for item in items:
            original_item = item.original_item
            product = original_item.product
            if not product.track_inventory:
                continue

            from apps.inventory.assortiment import retablir_si_retire
            from apps.inventory.models import ProductAvailabilityEvent

            # Remise CORRECTIVE : on ne bloque jamais un client qui rapporte un
            # article ; il redevient disponible d'office, et c'est tracé.
            retablir_si_retire(
                org, product.id, warehouse.id, user=user,
                reference=sale_return.reference or '',
                origine=ProductAvailabilityEvent.Origine.CORRECTION_RETOUR,
            )
            product_cost = product.cost_price or Decimal('0.00')
            cost = (
                original_item.cost_price
                if original_item.cost_price and original_item.cost_price > 0
                else product_cost
            )
            stock, created = Stock.objects.select_for_update().get_or_create(
                organization=org,
                product=product,
                variant=original_item.variant,
                warehouse=warehouse,
                defaults={'quantity': Decimal('0.000'), 'avg_cost': cost},
            )
            if not created and stock.avg_cost == 0 and cost > 0:
                stock.avg_cost = cost

            quantity_before = stock.quantity

            # Recalcul du coût moyen pondéré au retour
            if cost > 0 and item.quantity > 0:
                if stock.quantity > 0:
                    total_existing = stock.quantity * stock.avg_cost
                    total_incoming = item.quantity * original_item.cost_price
                    stock.avg_cost = (
                        (total_existing + total_incoming) /
                        (stock.quantity + item.quantity)
                    ).quantize(TWO_PLACES)
                else:
                    stock.avg_cost = original_item.cost_price

            PackagingService.apply_delta(
                stock, product,
                delta_packages=0,
                delta_loose=item.quantity,
            )
            stock.last_movement_at = timezone.now()
            stock.save()

            # Le retour revient dans les lots que la vente a pris, jamais plus
            # qu'elle n'en a pris : retours partiels cumulés.
            from apps.inventory import lots

            prises = lots.rendre(
                line_id=original_item.id, quantite=item.quantity, user=user,
                notes=f"Retour {sale_return.reference}",
            )

            mouvement = StockMovement.objects.create(
                organization=org,
                product=product,
                variant=original_item.variant,
                warehouse=warehouse,
                batch=lots.lot_principal(prises),
                movement_type='return_in',
                quantity=item.quantity,
                unit_cost=original_item.cost_price,
                quantity_before=quantity_before,
                quantity_after=stock.quantity,
                input_loose_quantity=item.quantity,
                packaging_factor=original_item.packaging_factor,
                reference_type='sale_return',
                reference_id=sale_return.id,
                notes=f"Retour {sale_return.reference}",
                created_by=user,
            )
            lots.rattacher(prises, mouvement)


# =============================================================================
# MULTI-DEVISE : conversion des règlements et de la monnaie rendue
# =============================================================================

RATE_QUANTIZE = Decimal('0.000001')


def resolve_sale_currency(organization_id, currency=None, exchange_rate=None):
    """
    Devise de facture + taux snapshot d'une vente, résolus côté serveur.

    Délègue à ``CurrencyService.resolve``, point d'entrée unique du projet.
    Non strict : une vente ne doit jamais échouer parce qu'une devise
    historique a été désactivée depuis.
    """
    from apps.settings.services import CurrencyService

    return CurrencyService.resolve(organization_id, currency, exchange_rate)


def resolve_tender(sale_currency, organization, tendered_amount, currency=None,
                   exchange_rate=None):
    """
    Convertit un montant remis par le client (exprimé dans `currency`) vers la
    devise de la vente `sale_currency`.

    Convention de retour : ``exchange_rate`` = unités de devise de la VENTE pour
    1 unité de ``currency`` ⇒ ``amount = tendered_amount × exchange_rate``.

    - Si ``currency`` est vide ou identique à la devise de la vente : taux 1.
    - Sinon, si un taux est fourni (front) et > 0 : on l'utilise tel quel.
    - Sinon : conversion via ``CurrencyService`` (passe par la devise principale).

    Retourne ``(amount_in_sale_currency, currency, exchange_rate)``.
    """
    tendered_amount = Decimal(tendered_amount)
    currency = (currency or '').strip()

    if not currency or currency == sale_currency:
        return tendered_amount.quantize(TWO_PLACES), sale_currency, Decimal('1.000000')

    if exchange_rate is not None and Decimal(exchange_rate) > 0:
        rate = Decimal(exchange_rate)
        return (tendered_amount * rate).quantize(TWO_PLACES), currency, rate

    # ⚠ Le taux ENREGISTRÉ doit être celui qui a servi : `resolve_change`
    # recalcule le montant exact d'un règlement par `tendered × exchange_rate`.
    # Le taux de `CurrencyService.convert`, quantifié à six décimales, y
    # aurait ajouté des centaines de francs. Douze décimales : celles du champ.
    from apps.settings.services import CurrencyService
    rate = CurrencyService.taux_brut(currency, sale_currency, organization)
    if rate is None:
        result = CurrencyService.convert(
            tendered_amount, currency, sale_currency, organization
        )
        return result['converted_amount'], currency, result['exchange_rate']
    rate = rate.quantize(Decimal('0.000000000001'), rounding=ROUND_HALF_UP)
    return (tendered_amount * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP), currency, rate


def create_payment(sale, user, *, payment_method=None, payment_method_id=None,
                   tendered_amount=None, amount=None, currency=None,
                   exchange_rate=None, reference='', notes='', status='completed'):
    """
    Crée un ``Payment`` pour ``sale`` en convertissant le montant remis dans la
    devise de la vente. ``tendered_amount`` est prioritaire ; à défaut ``amount``
    est traité comme le montant remis (rétro-compatibilité mono-devise).

    Ne met PAS à jour ``sale.amount_paid`` - l'appelant agrège les ``payment.amount``.
    Retourne le ``Payment`` créé.
    """
    from apps.sales.models import Payment

    tendered = tendered_amount if tendered_amount is not None else amount
    if tendered is None:
        raise ValidationError("Montant du règlement manquant.")

    applied, ccy, rate = resolve_tender(
        sale.currency, sale.organization, tendered, currency, exchange_rate
    )

    if payment_method is not None and payment_method_id is None:
        payment_method_id = getattr(payment_method, 'id', payment_method)

    return Payment.objects.create(
        sale=sale,
        organization=sale.organization,
        payment_method_id=payment_method_id,
        amount=applied,
        tendered_amount=Decimal(tendered).quantize(TWO_PLACES),
        currency=ccy,
        exchange_rate=rate,
        reference=reference or '',
        notes=notes or '',
        received_by=user,
        status=status,
    )


@transaction.atomic
def get_loyalty_payment_method(organization):
    """
    Moyen de paiement « cagnotte fidélité » de l'organisation, créé au besoin.

    Ce n'est pas de l'argent physique : il est exclu des mouvements de caisse et
    du comptage de clôture de session.
    """
    from apps.sales.models import PaymentMethod

    method, _ = PaymentMethod.objects.get_or_create(
        organization=organization,
        method_type=PaymentMethod.MethodType.LOYALTY,
        defaults={
            'name': 'Cagnotte fidélité',
            'code': 'LOYALTY',
            'is_active': True,
        },
    )
    return method


@transaction.atomic
def get_advance_payment_method(organization):
    """
    Moyen de paiement « avance client » de l'organisation, créé au besoin.

    Comme la cagnotte de fidélité, ce n'est pas un encaissement : l'argent est
    entré au tiroir quand l'avance a été enregistrée. Il est donc exclu des
    mouvements de caisse, et le comptage de clôture (qui ne compte que
    ``method_type='cash'``) l'ignore déjà.
    """
    from apps.sales.models import PaymentMethod

    method, _ = PaymentMethod.objects.get_or_create(
        organization=organization,
        method_type=PaymentMethod.MethodType.ADVANCE,
        defaults={
            'name': 'Avance client',
            'code': 'ADVANCE',
            'is_active': True,
        },
    )
    return method


@transaction.atomic
def recalculer_solde_et_statut(sale, change_currency=None, avec_monnaie=True):
    """
    Pose `amount_due`, le statut, et la monnaie rendue s'il y a lieu.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ CETTE FORMULE ÉTAIT ÉCRITE CINQ FOIS.                                    │
    │                                                                          │
    │ `SaleCreateSerializer.create`, `consume_advance`, `apply_payment_to_sale`,│
    │ la conversion d'un devis, et une commande de rattrapage - plus une        │
    │ sixième copie MORTE, `Sale.calculate_totals()`, qui n'avait aucun         │
    │ appelant et qui est le premier endroit où l'on serait allé « corriger »   │
    │ les totaux.                                                              │
    │                                                                          │
    │ Les trois copies vivantes avaient déjà divergé sur le cas `pending` :     │
    │ deux d'entre elles ne le produisaient jamais, et c'était juste chez elles │
    │ (un règlement a forcément été encaissé) mais faux comme règle générale.   │
    └──────────────────────────────────────────────────────────────────────────┘

    `avec_monnaie` est à `False` quand le surplus ne peut pas être rendu : une
    avance client consommée n'ouvre pas le tiroir, l'argent y est entré le jour
    où l'avance a été versée.

    Ne sauvegarde pas : l'appelant maîtrise le moment de l'écriture, et plusieurs
    d'entre eux ont d'autres champs à poser dans le même `save()`.
    """
    sale.amount_paid = sale.amount_paid.quantize(TWO_PLACES)
    sale.amount_due = (sale.total - sale.amount_paid).quantize(TWO_PLACES)

    if sale.amount_paid >= sale.total:
        if avec_monnaie:
            cible = change_currency or sale.change_currency or sale.currency
            change_amount, resolue, _ = resolve_change(sale, cible)
            sale.change_amount = change_amount
            sale.change_currency = resolue
        sale.amount_due = Decimal('0.00')
        sale.status = 'completed'
    else:
        # Rien à rendre tant qu'il reste à payer. Posé EXPLICITEMENT : sans
        # cela un `change_amount` résiduel survivrait à un règlement partiel,
        # et le tiroir annoncerait une monnaie rendue qui n'a pas eu lieu.
        sale.change_amount = Decimal('0.00')
        # Rien n'a été encaissé du tout : la facture est due en entier.
        sale.status = 'partially_paid' if sale.amount_paid > 0 else 'pending'

    return sale.status


def register_sale_debt(sale, user, notes=''):
    """
    Porte au compte du client ce qui reste à payer sur une facture émise, puis
    consomme immédiatement l'avance dont il dispose dans la devise de la facture.

    Point d'entrée unique pour les deux chemins qui émettent une facture non
    soldée : la création d'une vente et la conversion d'un devis.

    Sur l'avance, l'ordre compte. On inscrit d'abord la dette **entière** née de
    la vente : c'est elle que le contrôle de limite de crédit doit voir, et le
    solde créditeur l'absorbe arithmétiquement (``-A + due``). Reste à en porter
    la trace côté FACTURE, ce qui manquait : ``available_advance`` n'était appelée
    nulle part, si bien qu'après une avance la vente suivante restait ``pending``
    avec un ``amount_due`` positif alors que le client ne devait plus rien. Le
    solde et la somme des factures ouvertes divergeaient, en violation de
    l'invariant que vérifie ``test_debt_and_open_invoices_never_diverge``.

    Le montant disponible est donc mesuré **avant** l'inscription de la dette,
    sans quoi on lirait le reliquat au lieu de la part consommée.

    Retourne ``(transaction_dette, montant_avance_consommé)``.
    """
    from apps.contacts import services as contacts_services

    if not sale.customer or sale.amount_due <= 0:
        return None, Decimal('0.00')

    available = contacts_services.available_advance(sale.customer, sale.currency)
    due_before = sale.amount_due

    txn = contacts_services.apply_debt(
        sale.customer, due_before,
        currency=sale.currency,
        sale=sale,
        reference=sale.reference,
        notes=notes,
        user=user,
    )

    consumed = min(available, due_before)
    if consumed <= 0:
        return txn, Decimal('0.00')

    # Règlement sans encaissement : l'argent est déjà au tiroir depuis
    # `record_customer_advance`. Aucun mouvement de caisse ici, et aucun
    # mouvement de solde non plus - `apply_debt` ci-dessus a déjà tout compté.
    create_payment(
        sale, user,
        payment_method_id=get_advance_payment_method(sale.organization).id,
        tendered_amount=consumed,
        currency=sale.currency,
        notes=f"Avance client imputée sur {sale.reference}",
    )

    sale.amount_paid = (sale.amount_paid + consumed).quantize(TWO_PLACES)
    # Une avance consommée ne rend AUCUNE monnaie : l'argent est entré au
    # tiroir le jour où le client a versé son avance, pas aujourd'hui.
    became_complete = (
        recalculer_solde_et_statut(sale, avec_monnaie=False) == 'completed'
    )
    sale.save(update_fields=['amount_paid', 'amount_due', 'status'])

    if became_complete:
        if sale.warehouse:
            SaleStockService.decrement_au_reglement(sale, user)
        from apps.settings.services import LoyaltyService
        LoyaltyService.award_for_sale(sale, user=user)

    return txn, consumed


def remaining_loyalty_allowance(sale, program):
    """
    Ce qu'il reste de la facture réglable avec la cagnotte, dans sa devise.

    Le plafond porte sur le **total de la facture**, pas sur le reste à payer :
    sinon deux règlements successifs en cagnotte (50 % de 100, puis 50 % des 50
    restants) dépasseraient la part autorisée sans jamais la franchir en
    apparence. On retranche donc tout ce qui a déjà été réglé en cagnotte, que ce
    soit la remise posée à la création (``loyalty_redemption_amount``) ou les
    règlements ultérieurs portés par le moyen de paiement « fidélité ».
    """
    from apps.sales.models import Payment, PaymentMethod

    if program is None:
        return Decimal('0.00')

    allowance = program.max_redeemable_amount(sale.total)
    already = sale.loyalty_redemption_amount or Decimal('0.00')
    already += (
        sale.payments
        .filter(payment_method__method_type=PaymentMethod.MethodType.LOYALTY)
        .exclude(status=Payment.Status.FAILED)
        .aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    )
    return max(Decimal('0.00'), (allowance - already).quantize(Decimal('0.01')))


@transaction.atomic
def apply_payment_to_sale(sale_id, user, *, payment_method_id=None,
                          tendered_amount=None, currency=None, exchange_rate=None,
                          change_currency=None, reference='', notes='',
                          award_loyalty=True, loyalty_amount_used=0,
                          receipt_number=None):
    """
    Applique un règlement à une facture existante, de bout en bout.

    Point d'entrée UNIQUE : utilisé par ``SaleViewSet.add_payment`` (règlement
    depuis la facture) ET par ``CustomerViewSet.record_payment`` (règlement
    depuis la fiche client). Avant ce lot, le second ne touchait aucune facture :
    le solde du client bougeait pendant que la vente restait ``partially_paid``,
    et comme la vente n'atteignait jamais ``completed``, les points de fidélité
    n'étaient jamais attribués.

    Enchaîne, sous verrou sur la vente : création du règlement, recalcul des
    montants, monnaie rendue, décrément de stock, attribution des points,
    mouvement de caisse et mise à jour de la dette client.

    ``@transaction.atomic`` n'est pas décoratif : le ``select_for_update``
    ci-dessous lève ``TransactionManagementError`` sous PostgreSQL s'il est
    exécuté hors transaction, et ``SaleViewSet.add_payment`` appelle cette
    fonction sans ouvrir de bloc. Le défaut restait invisible en dev (SQLite
    ignore ``select_for_update``) et en test (``APITestCase`` enveloppe chaque
    test dans un ``atomic``). Il garantit aussi que la séquence règlement →
    stock → points → caisse → dette est tout ou rien : un échec en cours de
    route laissait jusqu'ici une facture payée avec une dette non soldée.

    Retourne ``(sale, payment)``.
    """
    from apps.sales.models import Sale

    sale = (
        Sale.objects.select_related('customer', 'organization', 'warehouse')
        .select_for_update(of=('self',))
        .get(pk=sale_id)
    )
    if sale.status in ['completed', 'cancelled', 'refunded']:
        raise ValidationError("Impossible d'ajouter un paiement à cette vente")

    previous_status = sale.status
    due_before = sale.amount_due

    # Un numéro de reçu pour TOUTE l'opération, pas un par ligne : un règlement
    # peut créer plusieurs `Payment` (points puis espèces) et un mouvement de
    # dette, alors que le client ne repart qu'avec un seul papier.
    #
    # `receipt_number` peut être imposé par l'appelant : `record_payment` solde
    # plusieurs factures d'un seul versement, et ces factures doivent partager le
    # numéro du reçu unique remis au client.
    if receipt_number is None:
        from apps.core.numbering import (
            PREFIX_DEBT_PAYMENT, allocate_document_number,
        )

        receipt_number = allocate_document_number(
            sale.organization, PREFIX_DEBT_PAYMENT,
        )

    payments = []

    # 1) Règlement en cagnotte d'abord : il réduit le reste à payer en argent.
    loyalty_resolution = None
    if loyalty_amount_used and loyalty_amount_used > 0 and sale.customer:
        from apps.settings.services import LoyaltyService

        program = LoyaltyService.active_program(sale.organization)
        # Plafond : la cagnotte ne solde jamais toute la facture. Borné aussi
        # par le reste à payer, sinon un règlement en cagnotte dépasserait le dû.
        allowance = min(
            remaining_loyalty_allowance(sale, program), sale.amount_due,
        )
        loyalty_resolution = LoyaltyService.resolve_redemption(
            sale.customer, sale.organization, loyalty_amount_used, allowance,
            target_currency=sale.currency,
        )
        if loyalty_resolution is None:
            raise ValidationError(
                "Cagnotte inutilisable : solde insuffisant, part de la facture "
                "réglable avec la cagnotte déjà atteinte, ou aucun programme de "
                "fidélité actif."
            )
        payments.append(create_payment(
            sale, user,
            payment_method_id=get_loyalty_payment_method(sale.organization).id,
            tendered_amount=loyalty_resolution['amount'],
            currency=sale.currency,
            notes=f"Cagnotte utilisée : {loyalty_resolution['amount']} {sale.currency}",
        ))

    # 2) Puis le règlement en argent, s'il y en a un.
    if tendered_amount is not None and Decimal(tendered_amount) > 0:
        payments.append(create_payment(
            sale, user,
            payment_method_id=payment_method_id,
            tendered_amount=tendered_amount,
            currency=currency,
            exchange_rate=exchange_rate,
            reference=reference,
            notes=notes,
        ))

    if not payments:
        raise ValidationError("Aucun règlement à appliquer.")

    for p in payments:
        p.receipt_number = receipt_number
    from apps.sales.models import Payment as _PaymentModel

    bulk_update_rows(
        _PaymentModel.objects.filter(pk__in=[p.pk for p in payments]),
        receipt_number=receipt_number,
    )

    payment = payments[-1]
    # Un règlement en échec n'a rien encaissé : le compter gonflerait `amount_paid`
    # et solderait une facture impayée. `sync/services._recompute_affected_sales`
    # et `remaining_loyalty_allowance` filtrent déjà ainsi ; les trois chemins de
    # calcul de `amount_paid` doivent donner le même résultat.
    from apps.sales.models import Payment as PaymentModel

    applied_payments = [p for p in payments if p.status != PaymentModel.Status.FAILED]
    for p in applied_payments:
        sale.amount_paid += p.amount
    recalculer_solde_et_statut(sale, change_currency=change_currency)
    change_amount = sale.change_amount or Decimal('0.00')
    resolved_change_currency = sale.change_currency

    sale.save()

    # Débit effectif de la cagnotte, une fois la vente enregistrée.
    if loyalty_resolution:
        from apps.settings.services import LoyaltyService
        LoyaltyService.persist_redemption(
            sale, loyalty_resolution, user=user, payment=payments[0],
        )

    if sale.status == 'completed' and previous_status != 'completed':
        if not sale.warehouse:
            from apps.inventory.models import Warehouse as WarehouseModel
            default_wh = WarehouseModel.objects.filter(
                organization=sale.organization,
                is_default=True, is_active=True, is_deleted=False,
            ).first() or WarehouseModel.objects.filter(
                organization=sale.organization,
                is_active=True, is_deleted=False,
            ).first()
            if default_wh:
                sale.warehouse = default_wh
                sale.save(update_fields=['warehouse'])

        SaleStockService.decrement_au_reglement(sale, user)

        if award_loyalty and sale.customer:
            from apps.settings.services import LoyaltyService
            LoyaltyService.award_for_sale(sale, user=user)

    # Caisse : dans la devise réellement remise. Un règlement en cagnotte n'est
    # pas de l'argent physique et ne doit pas entrer au tiroir.
    from apps.cashbook.services import (
        record_change, record_debt_collection_payment, record_sale_payment_income,
    )
    for p in applied_payments:
        # Ni la cagnotte ni une avance déjà versée ne sont un encaissement :
        # l'argent de l'avance est entré au tiroir quand elle a été enregistrée.
        if p.payment_method and p.payment_method.method_type in ('loyalty', 'advance'):
            continue
        if sale.sale_type == 'credit' and sale.customer:
            record_debt_collection_payment(
                sale.organization, sale, p, sale.customer, user,
            )
        else:
            record_sale_payment_income(sale.organization, sale, p, user)
    if change_amount > 0:
        record_change(
            sale.organization, sale, change_amount, resolved_change_currency, user,
        )

    # Dette client : on ne solde QUE ce qui était réellement dû. Le surplus est
    # rendu physiquement au client (monnaie), le lui créditer en plus reviendrait
    # à le compter deux fois.
    if sale.customer and due_before > 0:
        from apps.contacts import services as contacts_services
        applied = sum((p.amount for p in applied_payments), Decimal('0.00'))
        settled = min(applied, due_before)
        if settled > 0:
            contacts_services.settle_debt(
                sale.customer, settled,
                currency=sale.currency,
                sale=sale,
                reference=sale.reference,
                notes=f"Paiement sur facture {sale.reference}",
                user=user,
                receipt_number=receipt_number,
                payment_method=(
                    payment.payment_method.method_type
                    if payment.payment_method else 'cash'
                ),
            )

    return sale, payment


# Le plus grand écart qu'un arrondi au centime peut laisser sur UN règlement.
_DEMI_CENTIME = Decimal('0.005')


def _ecart_d_arrondi_des_reglements(sale):
    """
    Ce que les arrondis au centime de la devise de FACTURE ont retranché aux
    règlements remis dans une autre devise.

    `Payment.amount` est le montant remis converti puis ARRONDI au centime :
    1 700 000 FC à 2 300 y valent 739,13 $ quand ils valent 739,1304 $. Cet
    arrondi est juste pour l'encaissé (c'est lui qui solde la facture), faux
    pour la monnaie, que le client compte en billets.

    ⚠ UN ÉCART PLUS GRAND QU'UN DEMI-CENTIME N'EST PAS UN ARRONDI. C'est un
    règlement dont le taux enregistré n'est pas celui qui a servi (les anciens
    règlements convertis par le serveur gardaient un taux à six décimales).
    Il est ignoré : mieux vaut la monnaie d'avant qu'une monnaie fausse de
    plusieurs centaines de francs.
    """
    from apps.sales.models import Payment

    ecart = Decimal('0')
    reglements = (
        sale.payments.exclude(status=Payment.Status.FAILED)
        .exclude(currency=sale.currency)
        .exclude(currency='')
        .only('amount', 'tendered_amount', 'exchange_rate', 'currency')
    )
    for p in reglements:
        if not p.tendered_amount or not p.exchange_rate:
            continue
        exact = Decimal(p.tendered_amount) * Decimal(p.exchange_rate) - Decimal(p.amount)
        if abs(exact) <= _DEMI_CENTIME:
            ecart += exact
    return ecart


def resolve_change(sale, change_currency=None):
    """
    La monnaie à rendre, dans ``change_currency`` (choix du caissier ; défaut
    = devise de la vente).

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ DEPUIS LES BILLETS REMIS, AVEC UN SEUL ARRONDI.                         │
    │                                                                          │
    │ Le surplus était `amount_paid - total`, des montants déjà arrondis au   │
    │ centime de la facture, puis reconverti et arrondi encore. Une vente de   │
    │ 575 $ réglée 1 700 000 FC rendait 377 499 FC au lieu de 377 500 : un     │
    │ centime de dollar vaut 23 francs, perdus par le client et gardés par le  │
    │ tiroir. Le surplus reprend désormais l'écart d'arrondi de chaque         │
    │ règlement étranger, se convertit au taux BRUT, et ne s'arrondit qu'une   │
    │ fois, aux décimales de la devise rendue (le franc à l'unité).           │
    │                                                                          │
    │ C'est la règle de `monnaieARendre` (`@vente-facile/core/pos`), que       │
    │ l'écran et le ticket du terminal appliquent avant la synchronisation :   │
    │ `test_monnaie_exacte.py` porte LES MÊMES CAS que son test.               │
    └──────────────────────────────────────────────────────────────────────────┘

    La facture doit être couverte (``amount_paid >= total``, sommes arrondies,
    comme le statut) : en deçà il reste à payer et rien n'est rendu.

    Retourne ``(change_amount, change_currency, exchange_rate)``, le taux
    menant de la devise de la vente à celle de la monnaie ;
    ``(0, devise, 1)`` s'il n'y a rien à rendre.
    """
    from apps.core.exports import currency_decimals

    change_currency = (change_currency or '').strip() or sale.currency
    rien = (Decimal('0.00'), change_currency, Decimal('1.000000'))
    if sale.amount_paid < sale.total:
        return rien

    surplus = sale.amount_paid - sale.total + _ecart_d_arrondi_des_reglements(sale)
    if surplus <= 0:
        return rien

    taux = Decimal('1')
    if change_currency != sale.currency:
        from apps.settings.services import CurrencyService
        brut = CurrencyService.taux_brut(sale.currency, change_currency, sale.organization)
        if brut is None:
            # Devise de la monnaie inconnue de l'établissement : on garde le
            # repli d'avant, plutôt que de rendre une parité inventée.
            result = CurrencyService.convert(
                surplus, sale.currency, change_currency, sale.organization
            )
            return result['converted_amount'], change_currency, result['exchange_rate']
        taux = brut

    pas = Decimal(1).scaleb(-currency_decimals(change_currency))
    montant = (surplus * taux).quantize(pas, rounding=ROUND_HALF_UP)
    if montant <= 0:
        return rien
    return montant.quantize(TWO_PLACES), change_currency, taux


# ---------------------------------------------------------------------------
# ANNULATION D'UNE VENTE : le corps partagé par la vue et par le journal.
# ---------------------------------------------------------------------------


class AnnulationRefusee(Exception):
    """Refus métier déterministe sur une annulation : à ne jamais réessayer."""


def cancel_sale(sale, user, *, reason='', autorise_toutes_ventes=False):
    """
    Annule une vente et défait tout ce qu'elle avait fait.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ QUATRE DIVERGENCES ENTRE LA VUE ET LE JOURNAL, TOUTES SUR DE L'ARGENT.  │
    │                                                                          │
    │ 1. « On n'annule que ses propres ventes » : le back-office refuse 403 à  │
    │    un caissier qui touche la vente d'un autre. Le journal l'acceptait.   │
    │ 2. Le MOUVEMENT DE CAISSE d'annulation, quand la vente avait été payée : │
    │    la vue l'écrit, le journal non. Le tiroir gardait donc en caisse un   │
    │    encaissement qui venait d'être annulé, et le Z du soir constatait un  │
    │    écart inexplicable.                                                   │
    │ 3. L'écriture client : la vue passe par `settle_debt` de type            │
    │    ADJUSTMENT, RATTACHÉE à la vente ; le journal par `adjust_balance`,   │
    │    qui écrit un autre type et ne rattache rien. Deux annulations         │
    │    identiques laissaient deux traces différentes selon la surface.       │
    │ 4. `sale.notes` : le journal l'ÉCRASAIT avec le motif, la vue n'y touche │
    │    pas. Un motif d'annulation effaçait la note du caissier.              │
    └──────────────────────────────────────────────────────────────────────────┘

    ``autorise_toutes_ventes`` porte le droit du gérant. Il est passé par
    l'appelant, qui seul sait de quelle requête il vient.

    Rend `True` si l'annulation a eu lieu, `False` si la vente l'était déjà :
    dans ce second cas le verdict doit être un SUCCÈS, sans quoi le terminal
    réessaierait indéfiniment une annulation déjà faite.
    """
    from django.db import transaction

    from apps.contacts import services as contacts_services
    from apps.settings.services import LoyaltyService

    if sale.sold_by_id != user.id and not autorise_toutes_ventes:
        raise AnnulationRefusee("Vous ne pouvez annuler que vos propres ventes.")

    if sale.status in ('cancelled', 'refunded'):
        return False

    with transaction.atomic():
        # Idempotents tous les deux : ne font rien si la réservation n'existe
        # pas, ou si le stock n'a jamais été engagé.
        SaleStockService.release_reservation(sale, user)
        SaleStockService.revert(sale, user)

        if sale.amount_paid > 0:
            from apps.cashbook.services import record_sale_cancellation

            record_sale_cancellation(
                organization=sale.organization,
                sale=sale,
                amount=sale.amount_paid,
                user=user,
            )

        # À la création on a inscrit `amount_due` en dette ; chaque règlement en
        # a soldé exactement la part réellement due. L'impact net encore porté
        # par le solde est donc le `amount_due` courant : c'est ce qu'on retire.
        if sale.customer and sale.amount_due > 0:
            contacts_services.settle_debt(
                sale.customer, sale.amount_due,
                currency=sale.currency,
                transaction_type=(
                    contacts_services.CustomerTransaction.TransactionType.ADJUSTMENT
                ),
                sale=sale,
                reference=sale.reference,
                notes=f"Annulation vente {sale.reference}",
                user=user,
            )

        # Idempotent : on ne crée un REVERSAL que s'il n'en existe pas déjà.
        LoyaltyService.reverse_sale_transactions(sale, user)

        # Une vente annulée ne doit plus rien : laisser `amount_due` positif la
        # ferait ressortir de tout filtre `amount_due__gt=0` et elle serait
        # recomptée en créance alors que la dette vient d'être retirée.
        sale.amount_due = Decimal('0.00')
        sale.status = 'cancelled'
        if reason:
            # Le motif s'AJOUTE, il n'efface pas : la note du caissier peut
            # porter ce qu'il faut pour comprendre l'annulation.
            sale.internal_notes = (
                f"{sale.internal_notes}\n{reason}".strip()
                if sale.internal_notes else reason
            )
        sale.save()

    return True
