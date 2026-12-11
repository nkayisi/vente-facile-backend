"""
L'assortiment d'un entrepôt : le service (`apps/inventory/assortiment.py`).

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN ARTICLE N'EST DISPONIBLE QUE LÀ OÙ ON L'A RENDU DISPONIBLE.              │
│                                                                              │
│ Ces tests éprouvent les gestes (rendre disponible, retirer, copier, rétablir)│
│ et l'invariant qu'ils tiennent : une ligne de stock non nulle n'existe que   │
│ dans un entrepôt où l'article est disponible.                                │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from decimal import Decimal

from django.test import TestCase

from apps.inventory import assortiment
from apps.inventory.models import (
    InventorySession, ProductAvailability, ProductAvailabilityEvent, Stock,
    StockTransfer, StockTransferItem, Warehouse,
)
from apps.products.models import Product
from apps.sales.tests._helpers import make_org_with_users

Origine = ProductAvailabilityEvent.Origine
Action = ProductAvailabilityEvent.Action


class _Assortiment(TestCase):

    def setUp(self):
        ctx = make_org_with_users()
        self.__dict__.update(ctx)
        self.depot_a = self.warehouse
        self.depot_b = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Boutique B', code='WH-B',
        )
        self.riz = self._article('Riz')
        self.huile = self._article('Huile')

    def _article(self, nom, **kw):
        kw.setdefault('track_inventory', True)
        return Product.objects.create(
            organization=self.org, name=nom, slug=nom.lower(), sku=nom.upper(),
            cost_price=Decimal('100'), selling_price=Decimal('200'),
            tax_rate=Decimal('0'), is_taxable=False, **kw,
        )

    def _vivantes(self, **filtres):
        return ProductAvailability._base_manager.filter(is_deleted=False, **filtres)

    def _rendre(self, produits, entrepots, **kw):
        kw.setdefault('origine', Origine.MANUEL)
        return assortiment.rendre_disponible(self.org, produits, entrepots, **kw)


class RendreDisponibleTests(_Assortiment):

    def test_cree_une_ligne_par_paire_et_un_evenement(self):
        ajoutes, deja = self._rendre(
            [self.riz.id, self.huile.id], [self.depot_a.id, self.depot_b.id], user=self.owner,
        )
        self.assertEqual(len(ajoutes), 4)
        self.assertEqual(deja, [])
        self.assertEqual(self._vivantes().count(), 4)
        evts = ProductAvailabilityEvent.objects.filter(action=Action.AJOUT)
        self.assertEqual(evts.count(), 4)
        self.assertTrue(all(e.user_id == self.owner.id for e in evts))

    def test_deja_disponible_n_ecrit_rien(self):
        self._rendre([self.riz.id], [self.depot_a.id])
        ajoutes, deja = self._rendre([self.riz.id], [self.depot_a.id])
        self.assertEqual(ajoutes, [])
        self.assertEqual(deja, [(str(self.riz.id), str(self.depot_a.id))])
        self.assertEqual(ProductAvailabilityEvent.objects.count(), 1)

    def test_un_retrait_puis_un_ajout_RESTAURE_la_meme_ligne(self):
        """Le terminal garde l'identifiant, et `updated_at` avance (sinon le tirage ne la reverrait pas)."""
        self._rendre([self.riz.id], [self.depot_a.id])
        ligne = self._vivantes().get()
        assortiment.retirer(self.org, [self.riz.id], [self.depot_a.id], origine=Origine.MANUEL)
        retiree = ProductAvailability._base_manager.get(pk=ligne.pk)
        self.assertTrue(retiree.is_deleted)
        self.assertIsNotNone(retiree.deleted_at)

        self._rendre([self.riz.id], [self.depot_a.id])
        restauree = ProductAvailability._base_manager.get(pk=ligne.pk)
        self.assertFalse(restauree.is_deleted)
        self.assertIsNone(restauree.deleted_at)
        self.assertGreater(restauree.updated_at, retiree.updated_at)
        self.assertEqual(ProductAvailability._base_manager.count(), 1)

    def test_une_paire_inseree_par_un_geste_SIMULTANE_ne_fait_pas_echouer_celui_ci(self):
        """
        Deux gestes sur une paire neuve ne trouvent rien à verrouiller : le
        second bute sur l'unicité. On simule l'insertion concurrente entre la
        lecture et l'écriture ; le geste doit aboutir, sur UNE ligne.
        """
        from unittest import mock

        from django.db.models.query import QuerySet

        reel = QuerySet.bulk_create
        deja_fait = []

        def concurrent(qs, objs, *a, **kw):
            if qs.model is ProductAvailability and not deja_fait:
                deja_fait.append(True)
                reel(ProductAvailability._base_manager.all(), [ProductAvailability(
                    organization_id=self.org.id, product_id=self.riz.id,
                    warehouse_id=self.depot_a.id,
                )])
            return reel(qs, objs, *a, **kw)

        with mock.patch.object(QuerySet, 'bulk_create', concurrent):
            ajoutes, deja = self._rendre([self.riz.id], [self.depot_a.id])

        self.assertEqual(len(ajoutes) + len(deja), 1)
        self.assertEqual(self._vivantes(product=self.riz, warehouse=self.depot_a).count(), 1)


class LecturesTests(_Assortiment):

    def test_filtrer_disponibles_sans_exception_pour_les_non_suivis(self):
        service = self._article('Livraison', track_inventory=False)
        self._rendre([self.riz.id], [self.depot_a.id])
        qs = Product.objects.filter(organization=self.org)
        ids = set(assortiment.filtrer_disponibles(qs, [self.depot_a.id]).values_list('id', flat=True))
        self.assertEqual(ids, {self.riz.id})
        self.assertNotIn(service.id, ids)

    def test_none_ne_filtre_rien_et_vide_ne_rend_rien(self):
        qs = Product.objects.filter(organization=self.org)
        self.assertEqual(assortiment.filtrer_disponibles(qs, None).count(), 2)
        self.assertEqual(assortiment.filtrer_disponibles(qs, []).count(), 0)

    def test_nulle_part_et_hors_assortiment(self):
        self._rendre([self.riz.id], [self.depot_a.id])
        qs = Product.objects.filter(organization=self.org)
        self.assertEqual(list(assortiment.filtrer_nulle_part(qs)), [self.huile])
        self.assertEqual(
            set(assortiment.filtrer_hors_assortiment(qs, self.depot_a.id)), {self.huile},
        )
        self.assertEqual(
            set(assortiment.filtrer_hors_assortiment(qs, self.depot_b.id)), {self.riz, self.huile},
        )

    def test_un_retrait_sort_de_la_liste(self):
        self._rendre([self.riz.id], [self.depot_a.id])
        assortiment.retirer(self.org, [self.riz.id], [self.depot_a.id], origine=Origine.MANUEL)
        qs = Product.objects.filter(organization=self.org)
        self.assertEqual(assortiment.filtrer_disponibles(qs, [self.depot_a.id]).count(), 0)


class ExigencesTests(_Assortiment):

    def test_exiger_disponibles_nomme_les_articles_et_l_entrepot(self):
        self._rendre([self.riz.id], [self.depot_a.id])
        with self.assertRaises(assortiment.DisponibiliteRefusee) as ctx:
            assortiment.exiger_disponibles([self.riz.id, self.huile.id], self.depot_a.id)
        refus = ctx.exception
        self.assertEqual(refus.code, 'article_indisponible')
        self.assertIn('Huile', str(refus))
        self.assertIn('Main WH', str(refus))
        self.assertEqual([a['name'] for a in refus.articles], ['Huile'])

    def test_exiger_disponible_ici_refuse_une_ligne_retiree(self):
        self._rendre([self.riz.id], [self.depot_a.id])
        assortiment.exiger_disponible_ici(self.riz.id, self.depot_a.id)
        assortiment.retirer(self.org, [self.riz.id], [self.depot_a.id], origine=Origine.MANUEL)
        with self.assertRaises(assortiment.DisponibiliteRefusee):
            assortiment.exiger_disponible_ici(self.riz.id, self.depot_a.id)


class RetraitTests(_Assortiment):

    def setUp(self):
        super().setUp()
        self._rendre([self.riz.id, self.huile.id], [self.depot_a.id])

    def _retirer_riz(self, **kw):
        return assortiment.retirer(
            self.org, [self.riz.id], [self.depot_a.id], origine=Origine.MANUEL, **kw,
        )

    def _code_du_refus(self):
        retires, refus = self._retirer_riz()
        self.assertEqual(retires, [])
        self.assertEqual(len(refus), 1)
        return refus[0][1], refus[0][2]

    def test_retrait_libre_quand_rien_ne_bloque(self):
        retires, refus = self._retirer_riz()
        self.assertEqual(retires, [(str(self.riz.id), str(self.depot_a.id))])
        self.assertEqual(refus, [])
        self.assertTrue(ProductAvailabilityEvent.objects.filter(action=Action.RETRAIT).exists())

    def test_bloque_par_le_stock(self):
        Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_a, quantity=Decimal('3'),
        )
        code, message = self._code_du_refus()
        self.assertEqual(code, 'stock_restant')
        self.assertIn('Riz', message)
        self.assertTrue(self._vivantes(product=self.riz).exists())

    def test_bloque_par_le_reserve(self):
        Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_a,
            quantity=Decimal('0'), reserved_quantity=Decimal('2'),
        )
        codes = [c for c, _ in assortiment.bloquants_de_retrait(self.org, self.riz.id, self.depot_a.id)]
        self.assertIn('stock_reserve', codes)

    def test_bloque_par_un_transfert_en_route_vers_l_entrepot(self):
        self._rendre([self.riz.id], [self.depot_b.id])
        transfert = StockTransfer.objects.create(
            organization=self.org, reference='TR-1', status='in_transit',
            source_warehouse=self.depot_b, destination_warehouse=self.depot_a,
            requested_by=self.owner,
        )
        StockTransferItem.objects.create(
            organization=self.org, transfer=transfert, product=self.riz,
            quantity_requested=Decimal('1'),
        )
        code, message = self._code_du_refus()
        self.assertEqual(code, 'transfert_en_route')
        self.assertIn('TR-1', message)

    def test_un_transfert_termine_ne_bloque_pas(self):
        transfert = StockTransfer.objects.create(
            organization=self.org, reference='TR-2', status='completed',
            source_warehouse=self.depot_b, destination_warehouse=self.depot_a,
            requested_by=self.owner,
        )
        StockTransferItem.objects.create(
            organization=self.org, transfer=transfert, product=self.riz,
            quantity_requested=Decimal('1'),
        )
        retires, refus = self._retirer_riz()
        self.assertEqual(len(retires), 1)

    def test_bloque_par_un_inventaire_en_cours(self):
        session = InventorySession.objects.create(
            organization=self.org, warehouse=self.depot_a, reference='INV-1',
            name='Inventaire', scope_type=InventorySession.ScopeType.PRODUCT,
            status=InventorySession.Status.IN_PROGRESS, is_stock_locked=True,
        )
        session.products.add(self.riz)
        code, message = self._code_du_refus()
        self.assertEqual(code, 'inventaire_en_cours')
        self.assertIn('INV-1', message)

    def test_tout_ou_rien_leve_au_premier_refus(self):
        Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_a, quantity=Decimal('3'),
        )
        with self.assertRaises(assortiment.RetraitRefuse) as ctx:
            assortiment.retirer(
                self.org, [self.huile.id, self.riz.id], [self.depot_a.id],
                origine=Origine.MANUEL, tout_ou_rien=True,
            )
        self.assertEqual(ctx.exception.code, 'stock_restant')
        # Rien n'est retiré, l'huile comprise.
        self.assertEqual(self._vivantes(warehouse=self.depot_a).count(), 2)

    def test_un_retrait_groupe_retire_ce_qui_peut_l_etre(self):
        Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_a, quantity=Decimal('3'),
        )
        retires, refus = assortiment.retirer(
            self.org, [self.huile.id, self.riz.id], [self.depot_a.id], origine=Origine.GROUPE,
        )
        self.assertEqual(retires, [(str(self.huile.id), str(self.depot_a.id))])
        self.assertEqual([r[1] for r in refus], ['stock_restant'])


class DocumentsOuvertsTests(_Assortiment):
    """
    Un document encore ouvert qui attend l'article dans l'entrepôt bloque son
    retrait, et le refus le NOMME. Chaque cause a son contrôle : le même
    document clos, ou dans un AUTRE entrepôt, ne bloque rien. Sans ces
    contrôles, un filtre qui bloquerait tout passerait les tests.
    """

    def setUp(self):
        super().setUp()
        from apps.contacts.models import Customer, Supplier

        self._rendre([self.riz.id], [self.depot_a.id, self.depot_b.id])
        self.fournisseur = Supplier.objects.create(organization=self.org, name='Grossiste')
        self.client_ = Customer.objects.create(organization=self.org, name='Client', code='C1')

    def _codes(self, entrepot=None):
        entrepot = entrepot or self.depot_a
        return [
            (code, message)
            for code, message in assortiment.bloquants_de_retrait(self.org, self.riz.id, entrepot.id)
        ]

    def _commande(self, statut='sent', recu='0', entrepot=None, reference='CMD-1'):
        from apps.purchases.models import PurchaseOrder, PurchaseOrderItem

        commande = PurchaseOrder.objects.create(
            organization=self.org, reference=reference, supplier=self.fournisseur,
            warehouse=entrepot or self.depot_a, order_date='2026-12-01', status=statut,
        )
        ligne = PurchaseOrderItem.objects.create(
            organization=self.org, purchase_order=commande, product=self.riz,
            quantity_ordered=Decimal('4'), quantity_received=Decimal(recu),
            unit_price=Decimal('10'),
        )
        return commande, ligne

    def test_une_commande_ouverte_bloque_et_se_nomme(self):
        self._commande()
        codes = self._codes()
        self.assertEqual([c for c, _ in codes], ['commande_ouverte'])
        self.assertIn('CMD-1', codes[0][1])

    def test_une_commande_entierement_recue_ou_annulee_ne_bloque_pas(self):
        self._commande(statut='partially_received', recu='4')
        self.assertEqual(self._codes(), [])
        self._commande(statut='cancelled', reference='CMD-2')
        self.assertEqual(self._codes(), [])

    def test_une_commande_d_un_AUTRE_entrepot_ne_bloque_pas_celui_ci(self):
        self._commande(entrepot=self.depot_b)
        self.assertEqual(self._codes(), [])
        self.assertEqual([c for c, _ in self._codes(self.depot_b)], ['commande_ouverte'])

    def test_une_reception_en_brouillon_bloque(self):
        from datetime import date

        from apps.purchases.models import GoodsReceipt, GoodsReceiptItem

        commande, ligne = self._commande(statut='received', recu='4')
        bon = GoodsReceipt.objects.create(
            organization=self.org, reference='BR-1', purchase_order=commande,
            warehouse=self.depot_a, status='draft', receipt_date=date.today(),
            received_by=self.owner,
        )
        GoodsReceiptItem.objects.create(
            organization=self.org, goods_receipt=bon, purchase_order_item=ligne,
            product=self.riz, quantity_received=Decimal('4'),
            quantity_accepted=Decimal('4'), unit_cost=Decimal('10'),
        )
        self.assertEqual([c for c, _ in self._codes()], ['reception_en_attente'])
        bon.status = 'completed'
        bon.save(update_fields=['status'])
        self.assertEqual(self._codes(), [])

    def test_un_ajustement_en_attente_bloque(self):
        from apps.inventory.models import StockAdjustment, StockAdjustmentItem

        ajustement = StockAdjustment.objects.create(
            organization=self.org, reference='ADJ-1', warehouse=self.depot_a,
            adjustment_type='count', status='draft',
        )
        StockAdjustmentItem.objects.create(
            organization=self.org, adjustment=ajustement, product=self.riz,
            quantity_counted=Decimal('1'), quantity_expected=Decimal('0'),
            quantity_difference=Decimal('1'),
        )
        self.assertEqual([c for c, _ in self._codes()], ['ajustement_en_attente'])
        ajustement.status = 'approved'
        ajustement.save(update_fields=['status'])
        self.assertEqual(self._codes(), [])

    def _devis(self, statut='sent', jours=30, reference='DEV-1'):
        from datetime import timedelta

        from django.utils import timezone

        from apps.sales.models import Quotation, QuotationItem

        devis = Quotation.objects.create(
            organization=self.org, reference=reference, customer=self.client_,
            warehouse=self.depot_a, status=statut, subtotal=Decimal('200'),
            total=Decimal('200'), valid_until=timezone.localdate() + timedelta(days=jours),
            created_by=self.owner,
        )
        QuotationItem.objects.create(
            organization=self.org, quotation=devis, product=self.riz,
            quantity=Decimal('1'), unit_price=Decimal('200'), total=Decimal('200'),
        )
        return devis

    def test_un_devis_encore_valable_bloque(self):
        self._devis()
        self.assertEqual([c for c, _ in self._codes()], ['devis_ouvert'])

    def test_un_devis_perime_ou_converti_ne_bloque_pas(self):
        self._devis(jours=-1)
        self.assertEqual(self._codes(), [])
        self._devis(statut='converted', reference='DEV-2')
        self.assertEqual(self._codes(), [])

    def test_une_requisition_ouverte_bloque(self):
        from apps.purchases.models import Requisition, RequisitionItem

        piece = Requisition.objects.create(
            organization=self.org, warehouse=self.depot_a, reference='REQ-1',
            status=Requisition.Status.SUBMITTED,
        )
        RequisitionItem.objects.create(
            organization=self.org, requisition=piece, product=self.riz,
            quantity_requested=Decimal('5'),
        )
        self.assertEqual([c for c, _ in self._codes()], ['requisition_ouverte'])
        piece.status = Requisition.Status.APPROVED
        piece.save(update_fields=['status'])
        self.assertEqual(self._codes(), [])

    def test_le_retrait_est_refuse_et_l_article_reste_disponible(self):
        self._commande()
        retires, refus = assortiment.retirer(
            self.org, [self.riz.id], [self.depot_a.id], origine=Origine.MANUEL,
        )
        self.assertEqual(retires, [])
        self.assertEqual([r[1] for r in refus], ['commande_ouverte'])
        self.assertTrue(self._vivantes(product=self.riz, warehouse=self.depot_a).exists())


class CopieEtRetablissementTests(_Assortiment):

    def test_copier_ajoute_sans_jamais_retirer(self):
        autre = self._article('Sucre')
        self._rendre([self.riz.id, self.huile.id], [self.depot_a.id])
        self._rendre([autre.id], [self.depot_b.id])
        ajoutes = assortiment.copier_assortiment(self.org, self.depot_a.id, self.depot_b.id)
        self.assertEqual(len(ajoutes), 2)
        self.assertEqual(
            set(self._vivantes(warehouse=self.depot_b).values_list('product_id', flat=True)),
            {self.riz.id, self.huile.id, autre.id},
        )
        self.assertEqual(
            ProductAvailabilityEvent.objects.filter(origine=Origine.COPIE).count(), 2,
        )

    def test_retablir_si_retire_trace_la_correction(self):
        self.assertTrue(assortiment.retablir_si_retire(
            self.org, self.riz.id, self.depot_a.id,
            origine=Origine.CORRECTION_RETOUR, reference='RET-1',
        ))
        self.assertFalse(assortiment.retablir_si_retire(
            self.org, self.riz.id, self.depot_a.id, origine=Origine.CORRECTION_RETOUR,
        ))
        evt = ProductAvailabilityEvent.objects.get()
        self.assertEqual((evt.origine, evt.reference), (Origine.CORRECTION_RETOUR, 'RET-1'))


class FiletTests(_Assortiment):
    """`Stock.save` : une ligne qui passe de zéro à du stock hors assortiment est réparée et tracée."""

    def test_un_stock_cree_hors_assortiment_rend_l_article_disponible(self):
        Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_b, quantity=Decimal('5'),
        )
        self.assertTrue(assortiment.est_disponible(self.riz.id, self.depot_b.id))
        self.assertEqual(
            ProductAvailabilityEvent.objects.filter(origine=Origine.FILET).count(), 1,
        )

    def test_une_ligne_a_zero_ne_declenche_rien(self):
        Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_b, quantity=Decimal('0'),
        )
        self.assertFalse(assortiment.est_disponible(self.riz.id, self.depot_b.id))

    def test_une_ligne_deja_pleine_ne_relit_pas_l_assortiment(self):
        self._rendre([self.riz.id], [self.depot_a.id])
        stock = Stock.objects.create(
            organization=self.org, product=self.riz, warehouse=self.depot_a, quantity=Decimal('5'),
        )
        # `reconcile` lit l'article : on le précharge, pour ne compter que l'écriture.
        stock = Stock.objects.select_related('product').get(pk=stock.pk)
        stock.quantity = Decimal('7')
        with self.assertNumQueries(1):
            stock.save(update_fields=['quantity'])


class SuppressionDEntrepotTests(_Assortiment):

    def test_supprimer_un_entrepot_retire_son_assortiment(self):
        from apps.inventory.entrepots import supprimer

        self._rendre([self.riz.id, self.huile.id], [self.depot_b.id])
        supprimer(self.depot_b)
        self.assertEqual(self._vivantes(warehouse=self.depot_b).count(), 0)
