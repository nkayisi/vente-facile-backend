"""
La visibilité des ventes : un caissier ne voit que ses propres ventes, un gérant
et un propriétaire voient tout. (Ce test vivait dans le fichier des sessions de
caisse, supprimées avec la caisse.)
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.sales.models import Sale

from ._helpers import make_org_with_users as _make_org_with_users


class SaleVisibilityTests(APITestCase):
    """Un cashier ne voit que ses propres ventes ; manager/owner voient tout."""

    def setUp(self):
        ctx = _make_org_with_users()
        self.__dict__.update(ctx)
        # Une vente pour cashier_a, une pour cashier_b
        for u, ref in [(self.cashier_a, 'VT-TEST-A'), (self.cashier_b, 'VT-TEST-B')]:
            Sale.objects.create(
                organization=self.org, reference=ref,
                warehouse=self.warehouse, sold_by=u,
                total=Decimal('1000'), amount_paid=Decimal('1000'),
                status='completed', is_pos=True,
            )

    def _list(self):
        return self.client.get(
            '/api/v1/sales/',
            HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )

    def test_cashier_sees_only_own_sales(self):
        self.client.force_authenticate(user=self.cashier_a)
        resp = self._list()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        refs = [s['reference'] for s in resp.data['results']]
        self.assertIn('VT-TEST-A', refs)
        self.assertNotIn('VT-TEST-B', refs)

    def test_manager_sees_all_sales(self):
        self.client.force_authenticate(user=self.manager)
        resp = self._list()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        refs = [s['reference'] for s in resp.data['results']]
        self.assertIn('VT-TEST-A', refs)
        self.assertIn('VT-TEST-B', refs)
