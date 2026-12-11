"""
L'assortiment au moment d'ÉCRIRE : il refuse les entrées, et rétablit d'office.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE ENTRÉE NE REND JAMAIS UN ARTICLE DISPONIBLE D'OFFICE.                    │
│                                                                              │
│ Vente, devis, réquisition, mouvement d'entrée, livraison de masse, transfert │
│ (destination), ajustement, commande d'achat et réception : un article non    │
│ disponible dans l'entrepôt est REFUSÉ, en le nommant (`article_indisponible`,│
│ avec `articles` et `entrepot` dans le corps). Le refus tombe au web comme    │
│ par le journal du terminal, sauf pour l'acte qu'un terminal n'a pas fait     │
│ sous la règle (`ToleranceDuTerminalTests`).                                  │
│                                                                              │
│ UNE REMISE CORRECTIVE N'EST JAMAIS REFUSÉE.                                  │
│                                                                              │
│ Annulation d'une vente, retour client approuvé, annulation d'un transfert   │
│ expédié, annulation d'un retour fournisseur : la marchandise revient, et    │
│ l'article redevient disponible d'office, tracé sous son vrai nom.           │
└──────────────────────────────────────────────────────────────────────────────┘

Le rôle est BORNÉ (gérant) : en propriétaire, le périmètre sort en amont et la
moitié du code ne serait pas exécutée.

⚠ Un article est « retiré DE FORCE » ici (`_retirer_de_force`) : le retrait
ordinaire est refusé tant que le rayon porte du stock, et c'est justement ce
cas-là qu'une remise corrective doit réparer sans rien demander.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.contacts.models import Customer, Supplier
from apps.inventory.assortiment import (
    est_disponible,
    rendre_disponible,
    tolerance_du_terminal,
    tolerer,
)
from apps.inventory.models import (
    ProductAvailability,
    ProductAvailabilityEvent,
    Stock,
    StockTransfer,
    Warehouse,
)
from apps.organizations.models import Organization
from apps.products.models import Product
from apps.sales.models import RegisterSession, Sale, SaleReturn
from apps.sales.tests._helpers import make_cash_payment_method, make_org_with_users

OPERATIONS = '/api/v1/sync/operations/'
Origine = ProductAvailabilityEvent.Origine


def _retirer_de_force(produit, entrepot):
    """L'article sort de l'assortiment, rayon plein : l'état qu'une correction répare."""
    ProductAvailability.objects.get(product=produit, warehouse=entrepot).soft_delete()


def _evenement(produit, entrepot, origine):
    return ProductAvailabilityEvent.objects.filter(
        product=produit, warehouse=entrepot, origine=origine,
        action=ProductAvailabilityEvent.Action.AJOUT,
    ).exists()


class _Base(APITestCase):
    def setUp(self):
        ctx = make_org_with_users()
        self.__dict__.update(ctx)
        make_cash_payment_method(self.org)
        self.nord = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Dépôt Nord', code='NORD',
        )
        self.manager.memberships.get(organization=self.org).assigned_warehouses.add(self.nord)

        self.dispo = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV',
            selling_price=Decimal('1000.00'), cost_price=Decimal('600.00'),
            track_inventory=True, is_active=True,
        )
        rendre_disponible(self.org, [self.dispo.id], [self.warehouse.id], origine=Origine.MANUEL)
        Stock.objects.create(
            organization=self.org, product=self.dispo, warehouse=self.warehouse,
            quantity=Decimal('20.000'), avg_cost=Decimal('600.00'),
        )
        # Un article qui existe, mais disponible NULLE PART.
        self.absent = Product.objects.create(
            organization=self.org, name='Huile', slug='huile', sku='HUI',
            selling_price=Decimal('5000.00'), cost_price=Decimal('3000.00'),
            track_inventory=True, is_active=True,
        )
        self.acheteur = Customer.objects.create(
            organization=self.org, name='Client', code='C1', phone='09',
            credit_limit=Decimal('0'),
        )
        RegisterSession.objects.create(
            organization=self.org, register=self.register, opened_by=self.manager,
            opening_balance=Decimal('0'), status='open',
        )
        self.client.force_authenticate(user=self.manager)

    def _h(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def _post(self, url, corps):
        return self.client.post(url, corps, format='json', **self._h())

    def _refus(self, reponse, entrepot):
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST, reponse.data)
        self.assertEqual(reponse.data.get('code'), 'article_indisponible', reponse.data)
        self.assertEqual(reponse.data['articles'], [{'id': str(self.absent.id), 'name': 'Huile'}])
        self.assertEqual(reponse.data['entrepot']['name'], entrepot.name)

    def _vente(self, produit, quantite='1', prix='1000.00'):
        return {
            'register': str(self.register.id), 'warehouse': str(self.warehouse.id),
            'sale_type': 'credit', 'is_pos': True, 'customer': str(self.acheteur.id),
            'items': [{'product': str(produit.id), 'quantity': quantite, 'unit_price': prix}],
            'payments': [],
        }

    def _journal(self, kind, payload, quand=None, op_id='55555555-5555-4555-8555-555555555555',
                 marque=True):
        """
        Un acte du journal. `marque` : le terminal l'a fait EN appliquant la
        règle (`regle_assortiment`) ; `None` l'omet, comme un binaire antérieur.
        """
        quand = quand or timezone.now()
        operation = {
            'operation_id': op_id, 'kind': kind, 'seq': 1, 'depends_on': [],
            'occurred_at': quand.isoformat(), 'payload': payload,
        }
        if marque is not None:
            operation['regle_assortiment'] = marque
        return self._post(OPERATIONS, {'operations': [operation]})

    def _verdict(self, reponse, attendu):
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
        resultat = reponse.data['results'][0]
        self.assertEqual(resultat['verdict'], attendu, resultat)
        return resultat


class VenteTests(_Base):

    def test_le_back_office_refuse_un_article_indisponible_en_le_nommant(self):
        self._refus(self._post('/api/v1/sales/', self._vente(self.absent, prix='5000.00')),
                    self.warehouse)
        self.assertFalse(Sale.objects.exists())

    def test_un_article_disponible_se_vend(self):
        # Contrôle : sans lui, un refus de tout passerait le test du dessus.
        r = self._post('/api/v1/sales/', self._vente(self.dispo))
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)

    def test_le_journal_refuse_aussi_et_nomme_l_article(self):
        resultat = self._verdict(
            self._journal('sale.create', self._vente(self.absent, prix='5000.00')), 'rejected',
        )
        self.assertEqual(resultat['errors']['code'], 'article_indisponible')
        self.assertEqual(resultat['errors']['articles'][0]['name'], 'Huile')


class ToleranceDuTerminalTests(_Base):
    """
    Un acte que son terminal n'a PAS fait sous la règle passe : un binaire
    antérieur (aucune marque), ou un terminal avant son premier tirage complet
    (marque fausse). Ses articles deviennent disponibles d'office dans
    l'entrepôt de l'acte, et c'est tracé avec l'identifiant de l'opération.
    """

    OP = '66666666-6666-4666-8666-666666666666'

    def setUp(self):
        super().setUp()
        # Un service : aucun contrôle de stock ne vient masquer celui de l'assortiment.
        self.service = Product.objects.create(
            organization=self.org, name='Livraison', slug='livraison', sku='LIV',
            selling_price=Decimal('500.00'), cost_price=Decimal('0'),
            track_inventory=False, is_active=True,
        )

    def _evenement_compat(self, produit, entrepot):
        return ProductAvailabilityEvent.objects.filter(
            product=produit, warehouse=entrepot, origine=Origine.COMPAT_TERMINAL,
            action=ProductAvailabilityEvent.Action.AJOUT, operation_id=self.OP,
        ).exists()

    def test_une_vente_SANS_marque_passe_et_c_est_trace(self):
        self._verdict(self._journal('sale.create', self._vente(self.service, prix='500.00'),
                                    op_id=self.OP, marque=None), 'applied')
        self.assertTrue(est_disponible(self.service.id, self.warehouse.id))
        self.assertTrue(self._evenement_compat(self.service, self.warehouse))

    def test_une_marque_FAUSSE_vaut_l_absence_de_marque(self):
        # Un 3.3.0 avant son premier tirage complet : son comptoir vendait tout.
        self._verdict(self._journal('sale.create', self._vente(self.service, prix='500.00'),
                                    op_id=self.OP, marque=False), 'applied')
        self.assertTrue(est_disponible(self.service.id, self.warehouse.id))

    def test_une_vente_MARQUEE_suit_la_regle(self):
        # Contrôle : sans lui, une tolérance accordée à tout passerait les deux du dessus.
        resultat = self._verdict(
            self._journal('sale.create', self._vente(self.service, prix='500.00')), 'rejected',
        )
        self.assertEqual(resultat['errors']['code'], 'article_indisponible')
        self.assertFalse(est_disponible(self.service.id, self.warehouse.id))

    def test_une_valeur_qui_n_est_pas_VRAI_ne_marque_pas(self):
        # Une chaîne n'est pas une marque : seule la valeur booléenne vraie l'est.
        self._verdict(self._journal('sale.create', self._vente(self.service, prix='500.00'),
                                    marque='true'), 'applied')

    def test_le_back_office_n_est_jamais_tolere(self):
        self._refus(self._post('/api/v1/sales/', self._vente(self.absent, prix='5000.00')),
                    self.warehouse)

    def test_un_mouvement_d_entree_SANS_marque_passe(self):
        corps = {
            'product': str(self.absent.id), 'warehouse': str(self.warehouse.id),
            'movement_type': 'purchase', 'quantity': '5', 'unit_cost': '3000',
        }
        self._verdict(self._journal('stock_movement.create', corps, marque=None), 'applied')
        self.assertEqual(
            Stock.objects.get(product=self.absent, warehouse=self.warehouse).quantity,
            Decimal('5.000'),
        )
        self.assertTrue(est_disponible(self.absent.id, self.warehouse.id))

    def test_une_livraison_de_masse_SANS_marque_passe(self):
        corps = {
            'warehouse': str(self.warehouse.id), 'movement_type': 'purchase',
            'lines': [{'product': str(self.absent.id), 'quantity': '4', 'unit_cost': '3000'}],
        }
        self._verdict(self._journal('stock_movement.bulk_create', corps, marque=None), 'applied')
        self.assertTrue(est_disponible(self.absent.id, self.warehouse.id))

    def test_un_acte_refuse_pour_une_AUTRE_raison_ne_laisse_rien(self):
        """
        L'article sans stock est rendu disponible par la tolérance, puis la vente
        est refusée sur le stock : l'`atomic` de l'opération défait les deux.
        """
        self._verdict(self._journal('sale.create', self._vente(self.absent, prix='5000.00'),
                                    marque=None), 'rejected')
        self.assertFalse(est_disponible(self.absent.id, self.warehouse.id))
        self.assertFalse(ProductAvailabilityEvent.objects.filter(
            product=self.absent, origine=Origine.COMPAT_TERMINAL,
        ).exists())

    def test_la_tolerance_ne_sort_pas_de_l_etablissement(self):
        """
        L'entrepôt vient du CORPS de l'opération : celui d'un autre établissement
        ne reçoit rien, quoi qu'on y écrive.
        """
        autre = Organization.objects.create(name='Autre', slug='autre')
        etranger = Warehouse.objects.create(organization=autre, name='Ailleurs', code='AIL')
        corps = self._vente(self.service, prix='500.00')
        corps['warehouse'] = str(etranger.id)
        corps.pop('register')
        self._journal('sale.create', corps, marque=None)
        self.assertFalse(ProductAvailability._base_manager.filter(warehouse=etranger).exists())


class TolererTests(_Base):
    """
    `tolerer` directement : par le journal, une vente dans l'entrepôt d'autrui
    est de toute façon refusée et tout est défait, ce qui masquerait un
    contrôle d'appartenance oublié.
    """

    def test_hors_tolerance_rien(self):
        self.assertFalse(tolerer({str(self.absent.id)}, self.warehouse.id))
        self.assertFalse(est_disponible(self.absent.id, self.warehouse.id))

    def test_sous_tolerance_l_article_devient_disponible(self):
        with tolerance_du_terminal(self.org, user=self.manager):
            self.assertTrue(tolerer({str(self.absent.id)}, self.warehouse.id))
        self.assertTrue(est_disponible(self.absent.id, self.warehouse.id))

    def test_jamais_dans_l_entrepot_d_un_autre(self):
        autre = Organization.objects.create(name='Autre', slug='autre')
        etranger = Warehouse.objects.create(organization=autre, name='Ailleurs', code='AIL')
        with tolerance_du_terminal(self.org, user=self.manager):
            self.assertFalse(tolerer({str(self.absent.id)}, etranger.id))
        self.assertFalse(ProductAvailability._base_manager.filter(warehouse=etranger).exists())

    def test_jamais_l_article_d_un_autre(self):
        autre = Organization.objects.create(name='Autre', slug='autre')
        etranger = Product.objects.create(
            organization=autre, name='Secret', slug='secret', sku='SEC',
            selling_price=Decimal('1.00'), cost_price=Decimal('1.00'), is_active=True,
        )
        with tolerance_du_terminal(self.org, user=self.manager):
            self.assertFalse(tolerer({str(etranger.id)}, self.warehouse.id))
        self.assertFalse(ProductAvailability._base_manager.filter(product=etranger).exists())


class EntreesTests(_Base):

    def test_un_mouvement_d_entree_est_refuse(self):
        corps = {
            'product': str(self.absent.id), 'warehouse': str(self.warehouse.id),
            'movement_type': 'purchase', 'quantity': '5', 'unit_cost': '3000',
        }
        self._refus(self._post('/api/v1/stock-movements/', corps), self.warehouse)
        self.assertFalse(Stock.objects.filter(product=self.absent).exists())

        resultat = self._verdict(self._journal('stock_movement.create', corps), 'rejected')
        self.assertEqual(resultat['errors']['code'], 'article_indisponible')

    def test_la_livraison_de_masse_nomme_SA_ligne(self):
        r = self._post('/api/v1/stock-movements/bulk/', {
            'warehouse': str(self.warehouse.id), 'movement_type': 'purchase',
            'lines': [
                {'product': str(self.dispo.id), 'quantity': '5', 'unit_cost': '600'},
                {'product': str(self.absent.id), 'quantity': '5', 'unit_cost': '3000'},
            ],
        })
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        # Le corps tel que le client le lit : le JSON écrit ses clés en chaînes.
        lignes = r.json()['lines']
        self.assertEqual(set(lignes), {'1'}, lignes)
        self.assertIn('Huile', lignes['1']['product'][0])
        # La livraison est un tout : la ligne valide n'est pas entrée non plus.
        self.assertEqual(
            Stock.objects.get(product=self.dispo, warehouse=self.warehouse).quantity,
            Decimal('20.000'),
        )

    def test_un_transfert_est_refuse_si_la_DESTINATION_ne_l_a_pas(self):
        corps = {
            'source_warehouse': str(self.warehouse.id),
            'destination_warehouse': str(self.nord.id),
            'items': [{'product': str(self.dispo.id), 'quantity_requested': '2'}],
        }
        r = self._post('/api/v1/stock-transfers/', corps)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['code'], 'article_indisponible', r.data)
        self.assertEqual(r.data['entrepot']['name'], 'Dépôt Nord')

        rendre_disponible(self.org, [self.dispo.id], [self.nord.id], origine=Origine.MANUEL)
        self.assertEqual(self._post('/api/v1/stock-transfers/', corps).status_code,
                         status.HTTP_201_CREATED)

    def test_un_ajustement_est_refuse(self):
        self._refus(self._post('/api/v1/stock-adjustments/', {
            'warehouse': str(self.warehouse.id), 'adjustment_type': 'count',
            'items': [{'product': str(self.absent.id), 'quantity_counted': '3',
                       'quantity_expected': '0', 'unit_cost': '3000'}],
        }), self.warehouse)

    def test_un_devis_est_refuse(self):
        r = self._post('/api/v1/quotations/', {
            'customer': str(self.acheteur.id),
            'warehouse': str(self.warehouse.id),
            'valid_until': (date.today() + timedelta(days=30)).isoformat(),
            'items': [{'product': str(self.absent.id), 'quantity': '1', 'unit_price': '5000.00'}],
        })
        self._refus(r, self.warehouse)

    def test_une_requisition_est_refusee(self):
        self._refus(self._post('/api/v1/requisitions/', {
            'warehouse': str(self.warehouse.id),
            'items': [{'product': str(self.absent.id), 'quantity_requested': '5'}],
        }), self.warehouse)

    def test_une_commande_d_achat_est_refusee(self):
        fournisseur = Supplier.objects.create(organization=self.org, name='Grossiste', code='FRN')
        self._refus(self._post('/api/v1/purchase-orders/', {
            'supplier': str(fournisseur.id), 'warehouse': str(self.warehouse.id),
            'order_date': date.today().isoformat(), 'currency': 'CDF',
            'items': [{'product': str(self.absent.id), 'quantity_ordered': '5',
                       'unit_price': '3000.00'}],
        }), self.warehouse)


class RemisesCorrectivesTests(_Base):

    def test_annuler_une_vente_rend_l_article_disponible_d_office(self):
        r = self._post('/api/v1/sales/', self._vente(self.dispo, quantite='2'))
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        _retirer_de_force(self.dispo, self.warehouse)

        r = self._post(f"/api/v1/sales/{r.data['id']}/cancel/", {'reason': 'Erreur'})
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertTrue(est_disponible(self.dispo.id, self.warehouse.id))
        self.assertTrue(_evenement(self.dispo, self.warehouse, Origine.CORRECTION_ANNULATION_VENTE))

    def test_un_retour_client_approuve_rend_l_article_disponible_d_office(self):
        r = self._post('/api/v1/sales/', self._vente(self.dispo, quantite='2'))
        vente = Sale.objects.get(pk=r.data['id'])
        r = self._post('/api/v1/sale-returns/', {
            'original_sale': str(vente.id), 'reason': 'Défectueux',
            'items': [{'original_item': str(vente.items.first().id), 'quantity': '1',
                       'restock': True}],
        })
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        retour = SaleReturn.objects.get(pk=r.data['id'])
        _retirer_de_force(self.dispo, self.warehouse)

        r = self._post(f'/api/v1/sale-returns/{retour.id}/approve/', {})
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertTrue(est_disponible(self.dispo.id, self.warehouse.id))
        self.assertTrue(_evenement(self.dispo, self.warehouse, Origine.CORRECTION_RETOUR))

    def test_annuler_un_transfert_expedie_rend_l_article_disponible_a_la_SOURCE(self):
        from apps.inventory.services import approve_transfer, cancel_transfer, ship_transfer

        rendre_disponible(self.org, [self.dispo.id], [self.nord.id], origine=Origine.MANUEL)
        r = self._post('/api/v1/stock-transfers/', {
            'source_warehouse': str(self.warehouse.id),
            'destination_warehouse': str(self.nord.id),
            'items': [{'product': str(self.dispo.id), 'quantity_requested': '2'}],
        })
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        transfert = StockTransfer.objects.filter(organization=self.org).latest('created_at')
        approve_transfer(transfert, self.owner)
        ship_transfer(transfert, self.owner)
        _retirer_de_force(self.dispo, self.warehouse)

        cancel_transfer(transfert, self.owner)
        self.assertTrue(est_disponible(self.dispo.id, self.warehouse.id))
        self.assertTrue(_evenement(
            self.dispo, self.warehouse, Origine.CORRECTION_ANNULATION_TRANSFERT,
        ))


class ReceptionTests(_Base):
    """La réception d'une commande passée avant que l'article ne soit retiré."""

    def test_la_reception_est_refusee_et_rien_n_entre(self):
        from apps.inventory.assortiment import DisponibiliteRefusee
        from apps.purchases.models import (
            GoodsReceipt,
            GoodsReceiptItem,
            PurchaseOrder,
            PurchaseOrderItem,
        )
        from apps.purchases.services import completer_reception

        fournisseur = Supplier.objects.create(organization=self.org, name='Grossiste', code='FRN')
        commande = PurchaseOrder.objects.create(
            organization=self.org, reference='CMD-ASS-1', supplier=fournisseur,
            warehouse=self.warehouse, status='confirmed', order_date=date.today(),
            currency='CDF', subtotal=Decimal('15000'), total=Decimal('15000'),
            amount_due=Decimal('15000'),
        )
        ligne = PurchaseOrderItem.objects.create(
            organization=self.org, purchase_order=commande, product=self.absent,
            quantity_ordered=Decimal('5'), unit_price=Decimal('3000'),
            subtotal=Decimal('15000'), total=Decimal('15000'),
        )
        bon = GoodsReceipt.objects.create(
            organization=self.org, reference='BR-ASS-1', purchase_order=commande,
            warehouse=self.warehouse, status='draft', receipt_date=date.today(),
            received_by=self.owner,
        )
        GoodsReceiptItem.objects.create(
            organization=self.org, goods_receipt=bon, purchase_order_item=ligne,
            product=self.absent, quantity_received=Decimal('5'),
            quantity_accepted=Decimal('5'), unit_cost=Decimal('3000'),
        )
        with self.assertRaises(DisponibiliteRefusee):
            completer_reception(bon, self.owner)
        self.assertFalse(Stock.objects.filter(product=self.absent).exists())


class CreationParUnTerminalAncienTests(_Base):
    """
    `product.create` d'un terminal antérieur à l'assortiment, qui n'envoie pas
    `warehouses` : l'article naît disponible là où l'auteur agit, et NULLE PART
    quand il n'a aucun entrepôt actif où agir (décision du 2026-12-11).
    """

    def _creer(self, sku, warehouses=None, op_id='66666666-6666-4666-8666-666666666666'):
        payload = {
            'id': op_id, 'name': f'Article {sku}', 'sku': sku,
            'selling_price': '1000.00', 'cost_price': '700.00',
        }
        if warehouses is not None:
            payload['warehouses'] = warehouses
        return self._journal('product.create', payload, op_id=op_id, marque=None)

    def _sans_entrepot_actif(self):
        ferme = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Dépôt fermé', code='FERME',
            is_active=False,
        )
        self.manager.memberships.get(organization=self.org).assigned_warehouses.set([ferme])

    def test_l_article_nait_dans_les_entrepots_ou_l_auteur_agit(self):
        resultat = self._verdict(self._creer('ANC-1'), 'applied')
        produit = Product.objects.get(id=resultat['server_ids']['product'])
        entrepots = set(ProductAvailability.objects.filter(product=produit).values_list(
            'warehouse_id', flat=True,
        ))
        self.assertEqual(entrepots, {self.warehouse.id, self.nord.id})
        self.assertTrue(ProductAvailabilityEvent.objects.filter(
            product=produit, origine=Origine.COMPAT_TERMINAL,
        ).exists())

    def test_sans_entrepot_actif_l_article_nait_disponible_nulle_part(self):
        self._sans_entrepot_actif()
        resultat = self._verdict(self._creer('ANC-2'), 'applied')
        produit = Product.objects.get(id=resultat['server_ids']['product'])
        self.assertFalse(ProductAvailability.objects.filter(product=produit).exists())

    def test_un_terminal_a_jour_reste_refuse_sur_une_liste_vide(self):
        # Le drapeau ne vaut que pour le chemin de compatibilité : un terminal
        # qui envoie `warehouses` doit en choisir au moins un.
        self._sans_entrepot_actif()
        self._verdict(self._creer('ANC-3', warehouses=[]), 'rejected')
        self.assertFalse(Product.objects.filter(sku='ANC-3').exists())
