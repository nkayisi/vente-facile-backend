"""
Le rapport de caisse journalier : un mouvement annulé est listé, pas compté.

Ses totaux (entrées, sorties, flux net) comptaient les mouvements annulés,
quand ses soldes d'ouverture et de clôture les écartaient : deux chiffres du
même rapport qui se contredisaient. La liste les garde, MARQUÉS : c'est là
qu'on vient chercher ce qui a été rectifié.

⚠ Rôle : le gérant (`reports.view`), borné à son entrepôt.
"""
from decimal import Decimal as D

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.cashbook.models import CashMovement
from apps.sales.models import Sale
from apps.sales.tests._helpers import make_org_with_users


class RapportCaisseAnnulesTests(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.vente = Sale.objects.create(
            organization=self.org, warehouse=self.d['warehouse'],
            register=self.d['register'], reference='VT-1', status='completed',
            subtotal=D('500'), total=D('500'), amount_paid=D('500'), currency='CDF',
            sold_by=self.d['manager'], sale_date=timezone.now(),
        )
        self._mvt('MC-1', 'in', D('500'), annule=False, description='Encaissement')
        self._mvt('MC-2', 'in', D('300'), annule=True, description='Saisie en double')
        self._mvt('MC-3', 'out', D('40'), annule=True, description='Sortie rectifiée')

    def _mvt(self, ref, sens, montant, *, annule, description):
        CashMovement.objects.create(
            organization=self.org, sale=self.vente, direction=sens,
            movement_type='sale' if sens == 'in' else 'other_out',
            amount=montant, currency='CDF', exchange_rate=D('1'),
            balance_after=D('0'), reference=ref, description=description,
            movement_date=timezone.now(), created_by=self.d['manager'],
            is_cancelled=annule,
        )

    def _rapport(self):
        self.client.force_authenticate(self.d['manager'])
        r = self.client.get(
            '/api/v1/reports/statistics/daily_cash_report/',
            {'date': timezone.localdate().isoformat()},
            HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def test_les_totaux_ecartent_les_mouvements_annules(self):
        rapport = self._rapport()['report']
        self.assertEqual(D(rapport['expenses']), D('0'))
        self.assertEqual(rapport['expenses_count'], 0)
        self.assertEqual(D(rapport['net_cash_flow']), D('500'))

    def test_la_liste_les_garde_et_les_marque(self):
        lignes = self._rapport()['movements']['results']
        self.assertEqual(len(lignes), 3)
        marques = sorted(l['description'] for l in lignes if '(annulé)' in l['description'])
        self.assertEqual(marques, ['Saisie en double (annulé)', 'Sortie rectifiée (annulé)'])
