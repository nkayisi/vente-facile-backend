"""
Le hub Ventes (`/sales/today/` et `/sales/stats/`) : le périmètre de la liste,
et des montants en devise principale.

Les deux actions lisaient `Sale.objects.filter(organization=...)` en direct :
un caissier y recevait les ventes et le chiffre d'affaires de toute
l'organisation, que `GET /sales/` lui refuse une à une. Et `stats` additionnait
des francs et des dollars sous le symbole de la principale.

⚠ RÔLE BORNÉ : un caissier. En propriétaire, la moitié du périmètre n'est pas
exécutée.
"""
from decimal import Decimal as D

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.sales.models import Payment, Sale
from apps.sales.tests._helpers import make_cash_payment_method, make_org_with_users


class _HubBase(APITestCase):
    """Deux ventes réglées : A en devise principale, B en dollars au taux figé."""

    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.methode = make_cash_payment_method(self.org)
        # A : 100 en devise principale, par le caissier A.
        self.v_a = self._vente('VT-A', self.d['cashier_a'], D('100'), 'CDF', D('1'))
        # B : 10 USD au taux figé de 2 800, par le caissier B.
        self.v_b = self._vente('VT-B', self.d['cashier_b'], D('10'), 'USD', D('2800'))

    def _vente(self, ref, vendeur, total, devise, taux, statut='completed', paye=None):
        paye = total if paye is None else paye
        vente = Sale.objects.create(
            organization=self.org, warehouse=self.d['warehouse'],
            register=self.d['register'], reference=ref, status=statut,
            subtotal=total, total=total, amount_paid=paye,
            amount_due=total - paye, currency=devise,
            exchange_rate=taux, sold_by=vendeur, sale_date=timezone.now(),
        )
        if paye:
            Payment.objects.create(
                organization=self.org, sale=vente, payment_method=self.methode,
                amount=paye, currency=devise, status='completed',
                received_by=vendeur, paid_at=timezone.now(),
            )
        return vente

    def _get(self, qui, chemin):
        self.client.force_authenticate(qui)
        return self.client.get(chemin, HTTP_X_ORGANIZATION_ID=str(self.org.id))


class HubVentesPerimetreTests(_HubBase):
    def test_les_ventes_du_jour_d_un_caissier_sont_les_siennes(self):
        r = self._get(self.d['cashier_a'], '/api/v1/sales/today/')
        self.assertEqual(r.status_code, 200)
        lignes = r.data['results'] if isinstance(r.data, dict) else r.data
        self.assertEqual([v['reference'] for v in lignes], ['VT-A'])

    def test_les_chiffres_d_un_caissier_sont_les_siens(self):
        r = self._get(self.d['cashier_a'], '/api/v1/sales/stats/?period=today')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['summary']['count'], 1)
        self.assertEqual(D(r.data['summary']['total_sales']), D('100'))

    def test_les_chiffres_sont_convertis_au_taux_fige(self):
        # 100 + 10 × 2 800 : la somme brute rendait 110, sous le symbole du franc.
        r = self._get(self.d['owner'], '/api/v1/sales/stats/?period=today')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(D(r.data['summary']['total_sales']), D('28100'))
        self.assertEqual(D(r.data['summary']['average']), D('14050'))
        especes = r.data['by_payment_method'][0]
        self.assertEqual(D(especes['total']), D('28100'))

    def test_le_proprietaire_voit_toute_la_journee(self):
        r = self._get(self.d['owner'], '/api/v1/sales/today/')
        lignes = r.data['results'] if isinstance(r.data, dict) else r.data
        self.assertEqual(sorted(v['reference'] for v in lignes), ['VT-A', 'VT-B'])


class HubVentesToutesVentesEmisesTests(_HubBase):
    """
    Le hub compte TOUTE vente émise, comme le tableau de bord : la même journée
    ne sort plus à deux chiffres selon l'écran. Il ne comptait que les ventes
    réglées, si bien qu'une vente à crédit disparaissait de « Ventes du jour ».
    """

    def setUp(self):
        super().setUp()
        # Une vente à crédit sans acompte : 50 en devise principale.
        self._vente('VT-C', self.d['cashier_a'], D('50'), 'CDF', D('1'), statut='pending', paye=D('0'))
        # Une annulée et un brouillon : ce ne sont pas (ou plus) des ventes.
        self._vente('VT-X', self.d['cashier_a'], D('70'), 'CDF', D('1'), statut='cancelled', paye=D('0'))
        self._vente('VT-D', self.d['cashier_a'], D('90'), 'CDF', D('1'), statut='draft', paye=D('0'))

    def test_une_vente_a_credit_compte_une_annulee_non(self):
        r = self._get(self.d['cashier_a'], '/api/v1/sales/stats/?period=today')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['summary']['count'], 2)
        self.assertEqual(D(r.data['summary']['total_sales']), D('150'))
        self.assertEqual(D(r.data['summary']['average']), D('75'))
