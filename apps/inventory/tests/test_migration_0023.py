"""
`inventory/0023` sur de vraies lignes : la reprise de l'assortiment.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LA REPRISE EST STRICTE.                                                     │
│                                                                              │
│ Un article devient disponible là où il a une ligne de stock (même à zéro),  │
│ et là où une opération EN COURS le suppose (transfert en route, commande    │
│ d'achat ouverte, ajustement en attente). Nulle part ailleurs : un service, │
│ ou un article jamais approvisionné, reste à affecter.                       │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from datetime import date
from decimal import Decimal

from apps.core.tests.migrations_harness import MigrationDataTestCase

D = Decimal


class RepriseDeLAssortimentTests(MigrationDataTestCase):
    migrate_from = ('inventory', '0022_disponibilite_des_articles')
    migrate_to = ('inventory', '0023_reprise_disponibilite')
    # La migration qui retire la caisse (`sales.0029`) en dépend, de loin.
    defaire_les_dependants = True

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        Branch = apps.get_model('organizations', 'Branch')
        Warehouse = apps.get_model('inventory', 'Warehouse')
        Product = apps.get_model('products', 'Product')
        Stock = apps.get_model('inventory', 'Stock')
        StockLocation = apps.get_model('inventory', 'StockLocation')
        StockTransfer = apps.get_model('inventory', 'StockTransfer')
        StockTransferItem = apps.get_model('inventory', 'StockTransferItem')
        StockAdjustment = apps.get_model('inventory', 'StockAdjustment')
        StockAdjustmentItem = apps.get_model('inventory', 'StockAdjustmentItem')
        Supplier = apps.get_model('contacts', 'Supplier')
        PurchaseOrder = apps.get_model('purchases', 'PurchaseOrder')
        PurchaseOrderItem = apps.get_model('purchases', 'PurchaseOrderItem')

        org = self.org = Organization.objects.create(name='Reprise', slug='reprise')
        branch = Branch.objects.create(organization=org, name='Main', code='MAIN')

        def depot(code, **kw):
            return Warehouse.objects.create(
                organization=org, branch=branch, name=code, code=code, **kw,
            )

        def article(nom, **kw):
            return Product.objects.create(
                organization=org, name=nom, slug=nom.lower(), sku=nom.upper(), **kw,
            )

        self.a, self.b, self.c = depot('A'), depot('B'), depot('C')
        self.mort = depot('MORT', is_deleted=True)

        self.riz = article('Riz')
        self.huile = article('Huile')
        self.jamais = article('Jamais')
        self.service = article('Service', track_inventory=False)
        self.transit = article('Transit')
        self.commande = article('Commande')
        self.ajuste = article('Ajuste')
        self.clos = article('Clos')

        # Deux lignes du même article dans A (dont une à zéro, sur un
        # emplacement) : UNE paire. La ligne à zéro de B compte aussi.
        emplacement = StockLocation.objects.create(organization=org, warehouse=self.a, name='R1', code='R1')
        Stock.objects.create(organization=org, product=self.riz, warehouse=self.a, quantity=D('5'))
        Stock.objects.create(
            organization=org, product=self.riz, warehouse=self.a, location=emplacement, quantity=D('0'),
        )
        Stock.objects.create(organization=org, product=self.huile, warehouse=self.b, quantity=D('0'))
        # Un entrepôt supprimé ne reçoit rien.
        Stock.objects.create(organization=org, product=self.huile, warehouse=self.mort, quantity=D('0'))

        # Un transfert EN ROUTE de A vers C : les deux bouts.
        en_route = StockTransfer.objects.create(
            organization=org, reference='TR-1', status='in_transit',
            source_warehouse=self.a, destination_warehouse=self.c,
        )
        StockTransferItem.objects.create(
            organization=org, transfer=en_route, product=self.transit, quantity_requested=D('2'),
        )
        # Un transfert TERMINÉ ne suppose plus rien.
        fini = StockTransfer.objects.create(
            organization=org, reference='TR-2', status='completed',
            source_warehouse=self.a, destination_warehouse=self.b,
        )
        StockTransferItem.objects.create(
            organization=org, transfer=fini, product=self.clos, quantity_requested=D('1'),
        )

        fournisseur = Supplier.objects.create(organization=org, code='F1', name='Grossiste')
        ouverte = PurchaseOrder.objects.create(
            organization=org, reference='CMD-1', supplier=fournisseur,
            order_date=date(2026, 12, 1), warehouse=self.b, status='sent',
        )
        PurchaseOrderItem.objects.create(
            organization=org, purchase_order=ouverte, product=self.commande,
            quantity_ordered=D('4'), unit_price=D('10'),
        )

        ajustement = StockAdjustment.objects.create(
            organization=org, reference='ADJ-1', warehouse=self.c,
            adjustment_type='count', status='pending',
        )
        StockAdjustmentItem.objects.create(
            organization=org, adjustment=ajustement, product=self.ajuste,
            quantity_counted=D('1'), quantity_expected=D('0'), quantity_difference=D('1'),
        )

    def _paires(self):
        Dispo = self.apps_apres.get_model('inventory', 'ProductAvailability')
        return set(Dispo.objects.filter(is_deleted=False).values_list('product_id', 'warehouse_id'))

    def test_le_stock_rend_disponible_la_ou_il_se_trouve(self):
        paires = self._paires()
        self.assertIn((self.riz.id, self.a.id), paires)
        self.assertIn((self.huile.id, self.b.id), paires)

    def test_plusieurs_lignes_d_une_paire_donnent_UNE_disponibilite(self):
        Dispo = self.apps_apres.get_model('inventory', 'ProductAvailability')
        self.assertEqual(Dispo.objects.filter(product_id=self.riz.id).count(), 1)

    def test_sans_ligne_de_stock_l_article_n_est_disponible_nulle_part(self):
        pids = {p for p, _ in self._paires()}
        self.assertNotIn(self.jamais.id, pids)
        self.assertNotIn(self.service.id, pids)

    def test_un_entrepot_supprime_ne_recoit_rien(self):
        self.assertNotIn(self.mort.id, {w for _, w in self._paires()})

    def test_les_operations_en_cours_rendent_disponible(self):
        paires = self._paires()
        self.assertIn((self.transit.id, self.a.id), paires)
        self.assertIn((self.transit.id, self.c.id), paires)
        self.assertIn((self.commande.id, self.b.id), paires)
        self.assertIn((self.ajuste.id, self.c.id), paires)

    def test_un_transfert_termine_ne_rend_rien_disponible(self):
        self.assertNotIn(self.clos.id, {p for p, _ in self._paires()})

    def test_horodatages_poses_et_un_evenement_par_paire(self):
        Dispo = self.apps_apres.get_model('inventory', 'ProductAvailability')
        Event = self.apps_apres.get_model('inventory', 'ProductAvailabilityEvent')
        lignes = list(Dispo.objects.all())
        self.assertEqual(len(lignes), len(self._paires()))
        self.assertTrue(all(l.updated_at and l.created_at and l.since for l in lignes))
        self.assertEqual(Event.objects.filter(origine='reprise', action='ajout').count(), len(lignes))

    def test_rejouer_la_reprise_ne_cree_aucun_doublon(self):
        import importlib

        from django.apps import apps as registre

        module = importlib.import_module('apps.inventory.migrations.0023_reprise_disponibilite')
        Dispo = self.apps_apres.get_model('inventory', 'ProductAvailability')
        Event = self.apps_apres.get_model('inventory', 'ProductAvailabilityEvent')
        avant = (Dispo.objects.count(), Event.objects.count())
        module.reprendre(registre, None)
        self.assertEqual((Dispo.objects.count(), Event.objects.count()), avant)
