"""
L'assortiment côté terminal : la table tirée, sa capacité, et les trois actes.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN TERMINAL ANCIEN NE VOIT PAS LA TABLE, ET C'EST CE QUI LE PROTÈGE.         │
│                                                                              │
│ Il insérerait les lignes d'une table qu'il n'a pas : « no such table », à    │
│ chaque cycle. `product_availabilities` n'est donc listée, au manifeste comme │
│ à la sonde, qu'au client qui déclare `capacites=assortiment`.                │
└──────────────────────────────────────────────────────────────────────────────┘

Le rôle est BORNÉ (gérant) : la table est bornée par entrepôt, et en
propriétaire le périmètre sort en amont.
"""
from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.inventory.assortiment import est_disponible, rendre_disponible, retirer
from apps.inventory.models import (
    ProductAvailability,
    ProductAvailabilityEvent,
    Stock,
    Warehouse,
)
from apps.organizations.models import OrganizationMembership
from apps.products.models import Product
from apps.sales.tests._helpers import make_org_with_users

MANIFESTE = '/api/v1/sync/pull/manifest/'
SONDE = '/api/v1/sync/pull/changed/'
TIRAGE = '/api/v1/sync/pull/'
OPERATIONS = '/api/v1/sync/operations/'
TABLE = 'product_availabilities'
Origine = ProductAvailabilityEvent.Origine


class _Base(APITestCase):
    def setUp(self):
        ctx = make_org_with_users()
        self.__dict__.update(ctx)
        self.nord = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Dépôt Nord', code='NORD',
        )
        # Un dépôt que le gérant ne voit pas : ses lignes ne descendent pas chez lui.
        self.sud = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Dépôt Sud', code='SUD',
        )
        OrganizationMembership.objects.get(
            user=self.manager, organization=self.org,
        ).assigned_warehouses.add(self.nord)
        self.savon = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV',
            selling_price=Decimal('1000.00'), track_inventory=True, is_active=True,
        )
        self.client.force_authenticate(user=self.manager)

    def _h(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def _noms_du_manifeste(self, **params):
        r = self.client.get(MANIFESTE, params, **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        return {t['name'] for t in r.data['tables']}


class CapaciteTests(_Base):

    def test_un_terminal_ANCIEN_ne_voit_pas_la_table(self):
        self.assertNotIn(TABLE, self._noms_du_manifeste())
        self.assertIn('products', self._noms_du_manifeste())

    def test_le_nouveau_binaire_la_voit_en_la_declarant(self):
        self.assertIn(TABLE, self._noms_du_manifeste(capacites='assortiment'))

    def test_la_sonde_suit_la_meme_regle(self):
        rendre_disponible(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        ancien = self.client.post(SONDE, {'cursors': {}}, format='json', **self._h())
        self.assertNotIn(TABLE, ancien.data['changed'])
        neuf = self.client.post(
            SONDE, {'cursors': {}, 'capacites': ['assortiment']}, format='json', **self._h(),
        )
        self.assertIn(TABLE, neuf.data['changed'])
        self.assertEqual(neuf.data['tables'], ancien.data['tables'] + 1)


class TirageTests(_Base):

    def _tirer(self, **params):
        # Un curseur nul ne voyage pas : le terminal omet la clé.
        params = {k: v for k, v in params.items() if v is not None}
        r = self.client.get(TIRAGE, {'table': TABLE, **params}, **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        return r.data

    def test_le_gerant_ne_tire_que_les_paires_de_ses_entrepots(self):
        rendre_disponible(
            self.org, [self.savon.id], [self.warehouse.id, self.nord.id, self.sud.id],
            origine=Origine.MANUEL,
        )
        paires = {r['warehouse_id'] for r in self._tirer()['rows']}
        self.assertEqual(paires, {str(self.warehouse.id), str(self.nord.id)})

    def test_retirer_pose_une_pierre_tombale_et_rendre_restaure_la_MEME_ligne(self):
        rendre_disponible(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        page = self._tirer()
        ligne = page['rows'][0]['id']

        retirer(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        suite = self._tirer(cursor=page['next_cursor'], deleted_cursor=page['next_deleted_cursor'])
        self.assertEqual(suite['deleted_ids'], [ligne])

        rendre_disponible(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        retour = self._tirer(
            cursor=suite['next_cursor'], deleted_cursor=suite['next_deleted_cursor'],
        )
        # Le terminal garde son identifiant : la ligne revient, elle ne naît pas.
        self.assertEqual([r['id'] for r in retour['rows']], [ligne])
        self.assertEqual(ProductAvailability._base_manager.filter(product=self.savon).count(), 1)


class ActesTests(_Base):

    def _journal(self, kind, payload, op_id='66666666-6666-4666-8666-666666666666'):
        return self.client.post(OPERATIONS, {'operations': [{
            'operation_id': op_id, 'kind': kind, 'seq': 1, 'depends_on': [],
            'occurred_at': timezone.now().isoformat(), 'payload': payload,
        }]}, format='json', **self._h())

    def _verdict(self, reponse, attendu):
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
        resultat = reponse.data['results'][0]
        self.assertEqual(resultat['verdict'], attendu, resultat)
        return resultat

    def test_rendre_disponible_ici(self):
        self._verdict(self._journal('product.make_available', {
            'product': str(self.savon.id), 'warehouses': [str(self.nord.id)],
        }), 'applied')
        self.assertTrue(est_disponible(self.savon.id, self.nord.id))

    def test_hors_de_ses_entrepots_d_action_c_est_refuse(self):
        self._verdict(self._journal('product.make_available', {
            'product': str(self.savon.id), 'warehouses': [str(self.sud.id)],
        }), 'rejected')
        self.assertFalse(est_disponible(self.savon.id, self.sud.id))

    def test_sans_le_droit_l_acte_attend_une_decision(self):
        self.client.force_authenticate(user=self.cashier_a)
        self._verdict(self._journal('product.make_available', {
            'product': str(self.savon.id), 'warehouses': [str(self.warehouse.id)],
        }), 'blocked')

    def test_un_retrait_bloque_est_refuse_en_nommant_sa_cause(self):
        rendre_disponible(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        Stock.objects.create(
            organization=self.org, product=self.savon, warehouse=self.warehouse,
            quantity=Decimal('3'),
        )
        resultat = self._verdict(self._journal('product.withdraw', {
            'product': str(self.savon.id), 'warehouse': str(self.warehouse.id),
        }), 'rejected')
        self.assertEqual(resultat['errors']['code'], 'stock_restant')
        self.assertTrue(est_disponible(self.savon.id, self.warehouse.id))

    def test_un_retrait_libre_passe(self):
        rendre_disponible(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        self._verdict(self._journal('product.withdraw', {
            'product': str(self.savon.id), 'warehouse': str(self.warehouse.id),
        }), 'applied')
        self.assertFalse(est_disponible(self.savon.id, self.warehouse.id))

    def test_copier_un_assortiment_ajoute_sans_rien_retirer(self):
        huile = Product.objects.create(
            organization=self.org, name='Huile', slug='huile', sku='HUI',
            selling_price=Decimal('5000.00'), track_inventory=True, is_active=True,
        )
        rendre_disponible(self.org, [self.savon.id], [self.warehouse.id], origine=Origine.MANUEL)
        rendre_disponible(self.org, [huile.id], [self.nord.id], origine=Origine.MANUEL)
        self._verdict(self._journal('warehouse.copy_assortment', {
            'source': str(self.warehouse.id), 'destination': str(self.nord.id),
        }), 'applied')
        self.assertTrue(est_disponible(self.savon.id, self.nord.id))
        self.assertTrue(est_disponible(huile.id, self.nord.id))
