"""
La valeur du stock au PRIX DE VENTE, et qui la lit.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUE LE STOCK RAPPORTERAIT, CANAL PAR CANAL.                              │
│                                                                              │
│ Détail seul : quantité × prix de détail. Gros seul : quantité × prix de gros │
│ ÷ contenu. Gros et détail : scellés au prix de gros, vrac au prix de détail. │
│ Sans prix de gros, tout se vend au détail.                                   │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ LES MÊMES CAS vivent dans le miroir du terminal
(`mobile/vf-marchand/src/data/valorisation.test.ts`) : changer un attendu d'un
seul côté ferait annoncer deux valeurs pour le même rayon.

⚠ Le demandeur borné est un GÉRANT : il lit le stock (`stock.view`) mais pas
les finances, et c'est précisément ce que la seconde moitié éprouve.
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.inventory.models import Stock
from apps.products.models import Product, ProductVariant
from apps.sales.tests._helpers import make_org_with_users


def _article(org, sku, **champs):
    defauts = {
        'name': sku, 'slug': sku.lower(), 'sku': sku,
        'cost_price': Decimal('10'), 'selling_price': Decimal('100'),
    }
    defauts.update(champs)
    return Product.objects.create(organization=org, **defauts)


class _Socle(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.wh = self.d['warehouse']

    def _stock(self, produit, quantite, *, scelles=Decimal('0'), vrac=Decimal('0'), variante=None):
        return Stock.objects.create(
            organization=self.org, warehouse=self.wh, product=produit, variant=variante,
            quantity=Decimal(quantite), package_quantity=Decimal(scelles),
            loose_quantity=Decimal(vrac),
        )

    def _valeur(self, stock):
        return (
            Stock.objects.filter(pk=stock.pk)
            .annotate(v=Stock.sale_value_expression())
            .values_list('v', flat=True).get()
        )


class RegleDuCanalTests(_Socle):
    def test_detail_seul(self):
        s = self._stock(_article(self.org, 'DET'), 10)
        self.assertEqual(self._valeur(s), Decimal('1000'))

    def test_detail_seul_ignore_le_prix_de_gros_INDICATIF(self):
        """`wholesale_price` d'un article au détail est un prix indicatif à la pièce."""
        produit = _article(self.org, 'DET-IND', wholesale_price=Decimal('80'))
        self.assertEqual(self._valeur(self._stock(produit, 10)), Decimal('1000'))

    def test_gros_seul_au_prix_de_gros(self):
        produit = _article(
            self.org, 'GROS', selling_mode='wholesale_only', units_per_package=12,
            wholesale_price=Decimal('600'), selling_price=Decimal('0'),
        )
        s = self._stock(produit, 24, scelles=2)
        self.assertEqual(self._valeur(s), Decimal('1200'))

    def test_gros_et_detail_scelles_au_gros_et_vrac_au_detail(self):
        produit = _article(
            self.org, 'MIXTE', selling_mode='wholesale_and_retail', units_per_package=12,
            wholesale_price=Decimal('1000'), selling_price=Decimal('100'),
        )
        s = self._stock(produit, 29, scelles=2, vrac=5)
        # 2 casiers × 1 000 + 5 bouteilles × 100
        self.assertEqual(self._valeur(s), Decimal('2500'))

    def test_sans_prix_de_gros_tout_se_vend_au_detail(self):
        produit = _article(
            self.org, 'MIXTE-SANS', selling_mode='wholesale_and_retail', units_per_package=12,
            wholesale_price=None, selling_price=Decimal('100'),
        )
        s = self._stock(produit, 29, scelles=2, vrac=5)
        self.assertEqual(self._valeur(s), Decimal('2900'))

    def test_le_prix_de_la_variante_prime(self):
        produit = _article(self.org, 'VAR')
        variante = ProductVariant.objects.create(
            organization=self.org, product=produit, name='Grand', sku='VAR-G',
            selling_price=Decimal('150'),
        )
        s = self._stock(produit, 2, variante=variante)
        self.assertEqual(self._valeur(s), Decimal('300'))

    def test_les_deux_totaux_en_un_agregat(self):
        self._stock(_article(self.org, 'A'), 10)                       # achat 100, vente 1 000
        self._stock(_article(self.org, 'B', cost_price=Decimal('5')), 4)  # achat 20, vente 400
        totaux = Stock.totaux_valorises(Stock.objects.filter(organization=self.org))
        self.assertEqual(totaux['achat'], Decimal('120'))
        self.assertEqual(totaux['vente'], Decimal('1400'))


class LeProprietaireSeulTests(_Socle):
    """Les valeurs du stock ne sortent du serveur que pour le propriétaire."""

    def setUp(self):
        super().setUp()
        self._stock(_article(self.org, 'A'), 10)
        self._stock(_article(self.org, 'B'), 4)

    def _get(self, qui, url, **params):
        self.client.force_authenticate(user=self.d[qui])
        self.client.credentials(HTTP_X_ORGANIZATION_ID=str(self.org.id))
        return self.client.get(url, params)

    def test_la_valorisation_du_PERIMETRE_FILTRE(self):
        """
        Les tuiles « Valeur totale » sommaient la PAGE affichée : la route
        valorise tout ce que les filtres retiennent, et rien d'autre.
        """
        r = self._get('owner', '/api/v1/stocks/valuation/')
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content[:300])
        self.assertEqual(Decimal(r.data['stock_value']), Decimal('140'))
        self.assertEqual(Decimal(r.data['sale_value']), Decimal('1400'))

        r = self._get('owner', '/api/v1/stocks/valuation/', search='A')
        self.assertEqual(Decimal(r.data['sale_value']), Decimal('1000'))

    def test_la_valorisation_est_FERMEE_au_gerant(self):
        r = self._get('manager', '/api/v1/stocks/valuation/')
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)

    def test_les_lignes_de_stock_du_proprietaire_portent_leurs_valeurs(self):
        r = self._get('owner', '/api/v1/stocks/')
        ligne = r.data['results'][0]
        self.assertIsNotNone(ligne['stock_value'])
        self.assertIsNotNone(ligne['sale_value'])
        self.assertIsNotNone(ligne['avg_cost'])

    def test_les_lignes_de_stock_du_gerant_n_en_portent_aucune(self):
        r = self._get('manager', '/api/v1/stocks/')
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertTrue(r.data['results'])
        for ligne in r.data['results']:
            self.assertIsNone(ligne['stock_value'])
            self.assertIsNone(ligne['sale_value'])
            self.assertIsNone(ligne['avg_cost'])

    def test_les_entrepots(self):
        proprio = self._get('owner', '/api/v1/warehouses/').data['results'][0]
        self.assertEqual(Decimal(proprio['stock_value']), Decimal('140'))
        self.assertEqual(Decimal(proprio['stock_sale_value']), Decimal('1400'))

        for ligne in self._get('manager', '/api/v1/warehouses/').data['results']:
            self.assertIsNone(ligne['stock_value'])
            self.assertIsNone(ligne['stock_sale_value'])

        detail = self._get('manager', f'/api/v1/warehouses/{self.wh.id}/').data
        self.assertIsNone(detail['stock_value'])
        self.assertIsNone(detail['stock_sale_value'])

    def test_le_resume_d_un_entrepot(self):
        url = f'/api/v1/warehouses/{self.wh.id}/stock-summary/'
        proprio = self._get('owner', url).data
        self.assertEqual(Decimal(proprio['total_value']), Decimal('140'))
        self.assertEqual(Decimal(proprio['total_sale_value']), Decimal('1400'))

        gerant = self._get('manager', url).data
        self.assertIsNone(gerant['total_value'])
        self.assertIsNone(gerant['total_sale_value'])
        self.assertEqual(gerant['total_products'], 2)

    def test_l_export_du_niveau_de_stock(self):
        def csv(qui):
            r = self._get(qui, '/api/v1/stocks/export/', export_format='csv')
            self.assertEqual(r.status_code, status.HTTP_200_OK)
            return (b''.join(r.streaming_content) if r.streaming else r.content).decode('utf-8-sig')

        self.assertIn('Valeur vente', csv('owner'))
        gerant = csv('manager')
        self.assertNotIn('Valeur vente', gerant)
        self.assertNotIn('Valeur achat', gerant)
        self.assertNotIn('Coût unit.', gerant)
