"""
Le bénéfice et la valeur du stock : le PROPRIÉTAIRE seul.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE PERMISSION RÉSERVÉE, ET LE SERVEUR QUI LA TIENT.                        │
│                                                                              │
│ `finances.view` n'est portée que par le rôle propriétaire, et figure dans   │
│ `PERMISSIONS_RESERVEES_PROPRIETAIRE` : elle ne s'accorde jamais. Un autre   │
│ membre reçoit ces chiffres NULS (ou 403 sur une route qui ne porte qu'eux), │
│ ce que ce fichier éprouve route par route, document compris.                │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Les demandeurs sont BORNÉS (gérant, magasinier, caissier) : chacun sur les
routes que son rôle ouvre. Un test écrit en propriétaire seul ne verrait rien.
"""
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase
from rest_framework import serializers, status
from rest_framework.test import APITestCase

from apps.core.finances import ChampsFinanciersMixin

from apps.core.services import (
    PERMISSIONS_RESERVEES_PROPRIETAIRE,
    PermissionService,
    refuser_permissions_hors_portee,
)
from apps.inventory.models import Stock
from apps.organizations.models import OrganizationMembership
from apps.products.models import Product
from apps.sales.tests._helpers import make_org_with_users, make_user

STATS = '/api/v1/reports/statistics'


class _Socle(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.wh = self.d['warehouse']
        magasinier = make_user('stock@vf.test', 'Maga', 'Sinier')
        m = OrganizationMembership.objects.create(
            user=magasinier, organization=self.org,
            role=OrganizationMembership.Role.STOCK_KEEPER, is_active=True,
        )
        m.assigned_warehouses.add(self.wh)
        self.d['stock_keeper'] = magasinier

        produit = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV',
            cost_price=Decimal('10'), selling_price=Decimal('25'),
        )
        Stock.objects.create(
            organization=self.org, warehouse=self.wh, product=produit,
            quantity=Decimal('8'),
        )

    def _client(self, qui):
        self.client.force_authenticate(user=self.d[qui])
        self.client.credentials(HTTP_X_ORGANIZATION_ID=str(self.org.id))
        return self.client

    def _get(self, qui, url, **params):
        return self._client(qui).get(url, params)

    def _csv(self, qui, tab):
        r = self._get(qui, f'{STATS}/export/', tab=tab, export_format='csv')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content[:300])
        return (b''.join(r.streaming_content) if r.streaming else r.content).decode('utf-8-sig')


class PermissionReserveeTests(_Socle):
    def test_le_proprietaire_seul_la_porte(self):
        self.assertIn('finances.view', PERMISSIONS_RESERVEES_PROPRIETAIRE)
        for qui, attendu in (
            ('owner', True), ('manager', False), ('stock_keeper', False), ('cashier_a', False),
        ):
            m = OrganizationMembership.objects.get(user=self.d[qui], organization=self.org)
            self.assertEqual(
                'finances.view' in PermissionService.get_effective_permissions(m), attendu, qui,
            )

    def test_elle_ne_s_accorde_pas_meme_par_le_proprietaire(self):
        from rest_framework.exceptions import ValidationError

        proprio = OrganizationMembership.objects.get(user=self.d['owner'], organization=self.org)
        gerant = OrganizationMembership.objects.get(user=self.d['manager'], organization=self.org)
        with self.assertRaises(ValidationError):
            refuser_permissions_hors_portee(proprio, gerant, ['finances.view'])

    def test_une_valeur_deja_en_base_n_ouvre_rien(self):
        gerant = OrganizationMembership.objects.get(user=self.d['manager'], organization=self.org)
        gerant.extra_permissions = ['finances.view']
        gerant.save(update_fields=['extra_permissions'])
        self.assertNotIn('finances.view', PermissionService.get_effective_permissions(gerant))
        r = self._get('manager', f'{STATS}/stock/')
        self.assertIsNone(r.data['total_stock_value'])


class RoutesTests(_Socle):
    def test_les_releves_du_tableau_de_bord(self):
        proprio = self._get('owner', f'{STATS}/summary/').data['stock']
        self.assertEqual(Decimal(proprio['total_stock_value']), Decimal('80'))
        self.assertEqual(Decimal(proprio['total_stock_sale_value']), Decimal('200'))

        # `summary` s'ouvre à `dashboard.view` : le caissier le lit aussi.
        for qui in ('manager', 'stock_keeper', 'cashier_a'):
            r = self._get(qui, f'{STATS}/summary/')
            self.assertEqual(r.status_code, status.HTTP_200_OK, qui)
            self.assertIsNone(r.data['stock']['total_stock_value'], qui)
            self.assertIsNone(r.data['stock']['total_stock_sale_value'], qui)

    def test_le_detail_du_stock(self):
        proprio = self._get('owner', f'{STATS}/stock_details/').data['results'][0]
        self.assertEqual(Decimal(proprio['stock_value']), Decimal('80'))
        self.assertEqual(Decimal(proprio['sale_value']), Decimal('200'))

        gerant = self._get('manager', f'{STATS}/stock_details/').data['results'][0]
        self.assertIsNone(gerant['cost_price'])
        self.assertIsNone(gerant['stock_value'])
        self.assertIsNone(gerant['sale_value'])
        self.assertEqual(Decimal(gerant['current_stock']), Decimal('8'))

    def test_les_routes_du_benefice_se_ferment(self):
        for route in ('profit_margins', 'product_profits', 'sales-by-packaging'):
            self.assertEqual(
                self._get('owner', f'{STATS}/{route}/').status_code, status.HTTP_200_OK, route,
            )
            self.assertEqual(
                self._get('manager', f'{STATS}/{route}/').status_code,
                status.HTTP_403_FORBIDDEN, route,
            )

    def test_le_rapport_par_entrepot(self):
        proprio = self._get('owner', f'{STATS}/by-warehouse/').data
        self.assertIsNotNone(proprio['total']['gross_profit'])
        self.assertEqual(Decimal(proprio['total']['stock_sale_value']), Decimal('200'))

        gerant = self._get('manager', f'{STATS}/by-warehouse/').data
        for ligne in [*gerant['warehouses'], gerant['total']]:
            for cle in ('gross_profit', 'net_profit', 'result', 'stock_value', 'stock_sale_value'):
                self.assertIsNone(ligne[cle], cle)
        self.assertIsNotNone(gerant['total']['sales_total'])

    def test_le_tableau_de_bord_de_l_organisation(self):
        url = f'/api/v1/organizations/{self.org.id}/dashboard/'
        # Le gérant d'abord : le cache ne doit pas priver le propriétaire.
        for qui in ('manager', 'stock_keeper', 'cashier_a'):
            r = self._get(qui, url)
            self.assertEqual(r.status_code, status.HTTP_200_OK, qui)
            self.assertIsNone(r.data['cards']['gross_profit'], qui)
            self.assertIsNone(r.data['inventory']['stock_value'], qui)
            self.assertIsNone(r.data['inventory']['stock_sale_value'], qui)

        proprio = self._get('owner', url).data
        self.assertIsNotNone(proprio['cards']['gross_profit'])
        self.assertEqual(Decimal(proprio['inventory']['stock_value']), Decimal('80'))
        self.assertEqual(Decimal(proprio['inventory']['stock_sale_value']), Decimal('200'))

        # Puis l'inverse : le payload du propriétaire, en cache, n'atteint pas le gérant.
        self.assertIsNone(self._get('manager', url).data['cards']['gross_profit'])


class DocumentsTests(_Socle):
    def test_l_onglet_benefices_est_refuse(self):
        r = self._get('manager', f'{STATS}/export/', tab='profits', export_format='csv')
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self._get('owner', f'{STATS}/export/', tab='profits', export_format='csv').status_code,
            status.HTTP_200_OK,
        )

    def test_les_releves_globaux(self):
        self.assertIn('Valeur du stock (vente)', self._csv('owner', 'overview'))
        gerant = self._csv('manager', 'overview')
        self.assertNotIn('Valeur du stock', gerant)
        self.assertIn("Chiffre d'affaires", gerant)

    def test_l_onglet_stock(self):
        self.assertIn('Valeur de vente', self._csv('owner', 'stock'))
        gerant = self._csv('manager', 'stock')
        self.assertNotIn('Valeur', gerant.replace('Valeur vendue', ''))
        self.assertIn('Savon', gerant)

    def test_l_onglet_produits(self):
        self.assertNotIn('Valeur restante', self._csv('manager', 'products'))

    def test_le_rapport_par_entrepot(self):
        self.assertIn('Bénéfice', self._csv('owner', 'by-warehouse'))
        gerant = self._csv('manager', 'by-warehouse')
        self.assertNotIn('Bénéfice', gerant)
        self.assertNotIn("Valeur d'achat", gerant)
        self.assertNotIn('Valeur de vente', gerant)


class LeMasqueTests(SimpleTestCase):
    """
    `ChampsFinanciersMixin` : ce que chaque serializer financier délègue.

    ⚠ Sans requête, on MASQUE : un appel interne ne sait pas qui lira.
    """

    class _Ligne(ChampsFinanciersMixin, serializers.Serializer):
        nom = serializers.CharField()
        cout = serializers.CharField()
        champs_financiers = ('cout',)

    def _rendu(self, voit):
        requete = SimpleNamespace(_voit_finances=voit) if voit is not None else None
        return self._Ligne({'nom': 'Savon', 'cout': '10'}, context={'request': requete}).data

    def test_le_proprietaire_lit_le_cout(self):
        self.assertEqual(self._rendu(True), {'nom': 'Savon', 'cout': '10'})

    def test_un_autre_membre_le_recoit_nul(self):
        self.assertEqual(self._rendu(False), {'nom': 'Savon', 'cout': None})

    def test_sans_requete_on_masque(self):
        self.assertEqual(self._rendu(None), {'nom': 'Savon', 'cout': None})

    def test_le_cout_d_une_ligne_de_vente_est_masque(self):
        # Le coût d'achat d'une ligne donne le bénéfice de la ligne : la fiche
        # d'une vente, que le caissier lit, ne le porte pas.
        from apps.sales.serializers import SaleItemSerializer

        self.assertTrue(issubclass(SaleItemSerializer, ChampsFinanciersMixin))
        self.assertIn('cost_price', SaleItemSerializer.champs_financiers)
