"""
« Paiements en attente » : deux statuts en une liste, et un résumé par devise.

La page chargeait 200 ventes par statut puis cherchait et sommait dans le
navigateur : au-delà, des factures dues étaient introuvables, et « Total à
recevoir » était faux sans que rien ne le dise. La liste filtre désormais au
serveur (`status_in`, `search`) et `pending-summary` résume EXACTEMENT ce que
la liste filtrée contient.

⚠ RÔLE BORNÉ : un caissier. En propriétaire, la moitié du périmètre n'est pas
exécutée.
"""
from decimal import Decimal as D

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.sales.models import Sale
from apps.sales.tests._helpers import make_org_with_users

ATTENTE = 'status_in=pending,partially_paid'


class PaiementsEnAttenteTests(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        a, b = self.d['cashier_a'], self.d['cashier_b']
        self._vente('VT-A1', a, 'pending', D('100'), D('0'), 'CDF')
        self._vente('VT-A2', a, 'partially_paid', D('50'), D('20'), 'CDF')
        self._vente('VT-A3', a, 'partially_paid', D('10'), D('4'), 'USD')
        self._vente('VT-A4', a, 'completed', D('70'), D('70'), 'CDF')
        # Le collègue : jamais dans la liste ni dans le résumé du caissier A.
        self._vente('VT-B1', b, 'pending', D('999'), D('0'), 'CDF')

    def _vente(self, ref, vendeur, statut, total, paye, devise):
        return Sale.objects.create(
            organization=self.org, warehouse=self.d['warehouse'],
            register=self.d['register'], reference=ref, status=statut,
            subtotal=total, total=total, amount_paid=paye, amount_due=total - paye,
            currency=devise, exchange_rate=D('1') if devise == 'CDF' else D('2800'),
            sold_by=vendeur, sale_date=timezone.now(),
        )

    def _get(self, chemin, qui=None):
        self.client.force_authenticate(qui or self.d['cashier_a'])
        return self.client.get(chemin, HTTP_X_ORGANIZATION_ID=str(self.org.id))

    def test_la_liste_lit_les_deux_statuts_au_serveur(self):
        r = self._get(f'/api/v1/sales/?{ATTENTE}&page_size=2')
        self.assertEqual(r.status_code, 200)
        # Toute la liste est comptée, même si une page n'en montre que deux.
        self.assertEqual(r.data['count'], 3)
        self.assertEqual(len(r.data['results']), 2)

    def test_la_recherche_se_fait_au_serveur(self):
        r = self._get(f'/api/v1/sales/?{ATTENTE}&search=VT-A2')
        self.assertEqual([v['reference'] for v in r.data['results']], ['VT-A2'])

    def test_le_resume_ventile_par_devise_sans_rien_sommer_entre_elles(self):
        r = self._get(f'/api/v1/sales/pending-summary/?{ATTENTE}')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['count'], 3)
        self.assertEqual(r.data['by_status'], {'partially_paid': 2, 'pending': 1})
        par_devise = {l['currency']: l for l in r.data['by_currency']}
        self.assertEqual(set(par_devise), {'CDF', 'USD'})
        self.assertEqual(D(par_devise['CDF']['amount_due']), D('130'))
        self.assertEqual(D(par_devise['CDF']['amount_paid']), D('20'))
        self.assertEqual(par_devise['CDF']['count'], 2)
        self.assertEqual(D(par_devise['USD']['amount_due']), D('6'))

    def test_le_resume_suit_la_recherche_comme_la_liste(self):
        r = self._get(f'/api/v1/sales/pending-summary/?{ATTENTE}&search=VT-A3')
        self.assertEqual(r.data['count'], 1)
        self.assertEqual([l['currency'] for l in r.data['by_currency']], ['USD'])

    def test_le_resume_ne_regroupe_pas_vente_par_vente(self):
        # Le tri par défaut (`-sale_date`) entrerait dans le GROUP BY : une
        # ligne par vente au lieu d'une par devise.
        r = self._get(f'/api/v1/sales/pending-summary/?{ATTENTE}')
        self.assertEqual(len(r.data['by_currency']), 2)

    def test_le_proprietaire_voit_aussi_les_ventes_du_collegue(self):
        r = self._get(f'/api/v1/sales/pending-summary/?{ATTENTE}', self.d['owner'])
        self.assertEqual(r.data['count'], 4)
