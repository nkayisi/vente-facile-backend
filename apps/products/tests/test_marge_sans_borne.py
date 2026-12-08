"""
La marge d'un article n'a pas de borne de chiffres.

`ProductDetailSerializer.profit_margin` portait `max_digits=5`, or DRF quantise
la SORTIE avec `context.prec = max_digits` et lève `InvalidOperation` au-delà.
C'est une marge sur COÛT : un article acheté 10 et vendu 110 (1 000 %) rendait
500 sur sa fiche, et rien ne disait pourquoi.
"""
from decimal import Decimal as D

from rest_framework.test import APITestCase

from apps.products.models import Product
from apps.sales.tests._helpers import make_org_with_users


class MargeSansBorneTests(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.client.force_authenticate(user=self.d['owner'])

    def _fiche(self, cout, prix):
        article = Product.objects.create(
            organization=self.org, name='Article', slug='article', sku='ART-1',
            cost_price=D(cout), selling_price=D(prix), track_inventory=False,
        )
        return self.client.get(
            f'/api/v1/products/{article.id}/', HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )

    def test_une_marge_de_mille_pour_cent_se_lit(self):
        r = self._fiche('10', '110')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(D(r.data['profit_margin']), D('1000.00'))

    def test_une_marge_ordinaire_ne_change_pas(self):
        r = self._fiche('40', '50')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(D(r.data['profit_margin']), D('25.00'))
