"""
« Ma journée » : la portée par rôle, les définitions, et le document.

┌──────────────────────────────────────────────────────────────────────────────┐
│ PAR DÉFAUT, CHACUN VOIT SA PROPRE JOURNÉE, PROPRIÉTAIRE COMPRIS.             │
│                                                                              │
│ Les filtres élargissent : un entrepôt montre toute sa journée, une personne  │
│ la sienne. Le caissier n'a aucun filtre : tout paramètre qui n'est pas       │
│ lui-même rend 400 `journee_personnelle`, quelles que soient ses cases.       │
└──────────────────────────────────────────────────────────────────────────────┘

Les rôles sont BORNÉS (gérant d'un seul dépôt, magasinier, caissiers) : un
test écrit en propriétaire n'exécuterait pas la moitié du périmètre.

Le jeu d'essai, journée du jour :

  Dépôt A (Main WH)                       Dépôt B
  - caissier A : 500 comptant             - caissier C : 300
  - caissier A : 200 à crédit, dû 150     - propriétaire : 70
  - caissier A : 1 000 ANNULÉE (exclue)
  - caissier B : 900
  - gérant : 100

  Encaissé : A reçoit 500 sur sa vente ; B reçoit 60 sur le crédit de A ;
  A règle 20 en cagnotte (exclue : ce n'est pas de l'argent).
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.inventory.models import StockMovement, Warehouse
from apps.organizations.models import OrganizationMembership
from apps.products.models import Product, Unit
from apps.reports.ma_journee import JOURNEE_PERSONNELLE
from apps.sales.models import Payment, PaymentMethod, Sale
from apps.sales.tests._helpers import make_cash_payment_method, make_org_with_users, make_user

D = Decimal


class MaJourneePorteeTests(APITestCase):
    URL = '/api/v1/reports/statistics/my-day/'
    URL_DOC = '/api/v1/reports/statistics/my-day-export/'

    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.wh_a = self.d['warehouse']
        self.wh_b = Warehouse.objects.create(
            organization=self.org, branch=self.d['branch'],
            name='Boutique B', code='WH-B',
        )
        self.cashier_c = self._membre('c@vf.test', OrganizationMembership.Role.CASHIER, self.wh_b)
        self.magasinier = self._membre(
            'stock@vf.test', OrganizationMembership.Role.STOCK_KEEPER, self.wh_a,
        )

        a, b = self.d['cashier_a'], self.d['cashier_b']
        self.v_a = self._vente(a, 'VT-A-1', '500', self.wh_a)
        self.v_a_credit = self._vente(
            a, 'VT-A-2', '200', self.wh_a, due='150', etat=Sale.Status.PENDING,
        )
        self._vente(a, 'VT-A-3', '1000', self.wh_a, etat=Sale.Status.CANCELLED)
        self._vente(b, 'VT-B-1', '900', self.wh_a)
        self._vente(self.d['manager'], 'VT-M-1', '100', self.wh_a)
        self._vente(self.cashier_c, 'VT-C-1', '300', self.wh_b)
        self._vente(self.d['owner'], 'VT-O-1', '70', self.wh_b)

        especes = make_cash_payment_method(self.org)
        cagnotte = PaymentMethod.objects.create(
            organization=self.org, name='Cagnotte', code='LOY',
            method_type=PaymentMethod.MethodType.LOYALTY, is_active=True,
        )
        self._paiement(self.v_a, '500', a, especes)
        # B encaisse la dette d'une vente de A : c'est SA journée qui la porte.
        self._paiement(self.v_a_credit, '60', b, especes)
        self._paiement(self.v_a, '20', a, cagnotte)

        unite = Unit.objects.create(organization=self.org, name='piece', symbol='pce')
        self.produit = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV',
            unit=unite, cost_price=D('1'), selling_price=D('2'),
        )
        self._mouvement(StockMovement.MovementType.ADJUSTMENT_IN, '12', self.magasinier)
        # Une sortie de VENTE doublonnerait la liste des ventes : exclue.
        self._mouvement(StockMovement.MovementType.SALE, '-1', self.magasinier)

    # --- Fabriques -------------------------------------------------------------

    def _membre(self, email, role, entrepot):
        user = make_user(email, 'Mem', 'Bre')
        m = OrganizationMembership.objects.create(
            user=user, organization=self.org, role=role, is_active=True,
        )
        m.assigned_warehouses.set([entrepot])
        return user

    def _vente(self, vendeur, reference, total, entrepot, *, due='0',
               etat=Sale.Status.COMPLETED):
        return Sale.objects.create(
            organization=self.org, warehouse=entrepot, sold_by=vendeur,
            reference=reference, status=etat,
            subtotal=D(total), total=D(total),
            amount_paid=D(total) - D(due), amount_due=D(due),
            currency='CDF', exchange_rate=D('1'),
        )

    def _paiement(self, vente, montant, receveur, moyen):
        return Payment.objects.create(
            organization=self.org, sale=vente, payment_method=moyen,
            amount=D(montant), currency='CDF', exchange_rate=D('1'),
            status=Payment.Status.COMPLETED, received_by=receveur,
        )

    def _mouvement(self, type_, quantite, auteur):
        return StockMovement.objects.create(
            organization=self.org, product=self.produit, warehouse=self.wh_a,
            movement_type=type_, quantity=D(quantite),
            quantity_before=D('0'), quantity_after=D(quantite), created_by=auteur,
        )

    def _appel(self, qui, url=None, **params):
        self.client.force_authenticate(user=qui)
        return self.client.get(
            url or self.URL, params, HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )

    @staticmethod
    def _total(r):
        return D(r.data['sales']['total'])

    # --- Le défaut : sa propre journée ---------------------------------------

    def test_chacun_voit_SA_journee_par_defaut_proprietaire_compris(self):
        attendus = {
            'cashier_a': D('700'),   # 500 + 200 à crédit, l'annulée exclue
            'cashier_b': D('900'),
            'manager': D('100'),
            'owner': D('70'),
        }
        for cle, total in attendus.items():
            with self.subTest(role=cle):
                r = self._appel(self.d[cle])
                self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
                self.assertEqual(self._total(r), total)
                self.assertEqual(r.data['scope']['kind'], 'moi')
                self.assertEqual(r.data['scope']['label'], 'Mes opérations')

    def test_le_credit_est_compte_et_l_annulee_exclue(self):
        r = self._appel(self.d['cashier_a'])
        self.assertEqual(r.data['sales']['count'], 2)
        self.assertEqual(D(r.data['sales']['on_credit']), D('150'))
        self.assertEqual(r.data['sales']['on_credit_count'], 1)

    def test_l_encaisse_NET_retire_la_monnaie_rendue(self):
        from django.utils import timezone

        from apps.cashbook.models import CashMovement

        CashMovement.objects.create(
            organization=self.org, movement_type=CashMovement.MovementType.CHANGE,
            direction='out', amount=D('30'), currency='CDF', exchange_rate=D('1'),
            balance_after=D('0'), sale=self.v_a, created_by=self.d['cashier_a'],
            reference='MC-TEST-1', movement_date=timezone.now(),
            description='Monnaie rendue',
        )
        r = self._appel(self.d['cashier_a'])
        self.assertEqual(D(r.data['payments']['total']), D('500'))
        self.assertEqual(D(r.data['payments']['change']), D('30'))
        self.assertEqual(D(r.data['payments']['net']), D('470'))

    def test_l_encaisse_est_celui_du_RECEVEUR_hors_cagnotte(self):
        """60 reçus par B sur une vente de A sont dans le tiroir de B."""
        a = self._appel(self.d['cashier_a'])
        self.assertEqual(D(a.data['payments']['total']), D('500'))
        b = self._appel(self.d['cashier_b'])
        self.assertEqual(D(b.data['payments']['total']), D('60'))

    # --- Le caissier ---------------------------------------------------------

    def test_le_caissier_n_a_AUCUN_filtre_meme_avec_ses_cases(self):
        m = OrganizationMembership.objects.get(user=self.d['cashier_a'], organization=self.org)
        m.consult_all_warehouses = True
        m.extra_permissions = ['sales.view_all']
        m.save()
        for params in (
            {'warehouse': str(self.wh_a.id)},
            {'all_warehouses': '1'},
            {'all_users': '1'},
            {'user': str(self.d['cashier_b'].id)},
        ):
            with self.subTest(params=params):
                r = self._appel(self.d['cashier_a'], **params)
                self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(r.data['code'], 'journee_personnelle')
                self.assertIn(JOURNEE_PERSONNELLE, str(r.data['user']))

    def test_le_caissier_peut_se_nommer_lui_meme(self):
        r = self._appel(self.d['cashier_a'], user=str(self.d['cashier_a'].id))
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(self._total(r), D('700'))

    # --- Le gérant -----------------------------------------------------------

    def test_le_gerant_voit_TOUT_son_entrepot_en_le_choisissant(self):
        r = self._appel(self.d['manager'], warehouse=str(self.wh_a.id))
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        # 500 + 200 + 900 + 100 : tous les auteurs du dépôt A, rien de B.
        self.assertEqual(self._total(r), D('1700'))
        self.assertEqual(r.data['scope']['kind'], 'equipe')
        self.assertEqual(r.data['scope']['label'], "Main WH · toute l'équipe")

    def test_le_gerant_vise_un_collegue(self):
        r = self._appel(self.d['manager'], user=str(self.d['cashier_b'].id))
        self.assertEqual(self._total(r), D('900'))
        self.assertEqual(r.data['scope']['label'], 'Cash B')

    def test_toute_l_equipe_de_mes_entrepots(self):
        r = self._appel(self.d['manager'], all_users='1')
        self.assertEqual(self._total(r), D('1700'))
        self.assertEqual(r.data['scope']['label'], "Toute l'équipe de mes entrepôts")

    def test_hors_perimetre_est_REFUSE_jamais_vide(self):
        for params in (
            {'warehouse': str(self.wh_b.id)},
            {'all_warehouses': '1'},
            {'user': str(self.cashier_c.id)},
        ):
            with self.subTest(params=params):
                r = self._appel(self.d['manager'], **params)
                self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)

    # --- Le propriétaire -----------------------------------------------------

    def test_le_proprietaire_voit_tout_l_etablissement(self):
        r = self._appel(self.d['owner'], all_warehouses='1')
        self.assertEqual(self._total(r), D('2070'))
        self.assertEqual(r.data['scope']['label'], "Tout l'établissement")

    def test_le_proprietaire_vise_n_importe_qui(self):
        r = self._appel(self.d['owner'], user=str(self.cashier_c.id))
        self.assertEqual(self._total(r), D('300'))

    # --- Le magasinier -------------------------------------------------------

    def test_le_magasinier_voit_ses_mouvements_et_pas_de_liste_de_ventes(self):
        r = self._appel(self.magasinier)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertFalse(r.data['can_list_sales'])
        self.assertIsNone(r.data['sales']['lines'])
        self.assertEqual(r.data['stock']['count'], 1)
        self.assertEqual(r.data['stock']['by_type'][0]['type'], 'adjustment_in')

    def test_un_caissier_n_a_pas_le_bloc_stock(self):
        r = self._appel(self.d['cashier_a'])
        self.assertIsNone(r.data['stock'])
        self.assertTrue(r.data['can_list_sales'])
        self.assertEqual(
            [v['reference'] for v in r.data['sales']['lines']], ['VT-A-1', 'VT-A-2'],
        )

    # --- Les heures ----------------------------------------------------------

    def test_aucun_seau_au_dela_de_l_heure_courante(self):
        from django.utils import timezone

        r = self._appel(self.d['owner'], all_warehouses='1')
        heures = [int(h['hour']) for h in r.data['hours']]
        self.assertTrue(heures)
        self.assertEqual(heures[-1], timezone.localtime().hour)
        self.assertEqual(heures, list(range(heures[0], heures[-1] + 1)))

    # --- Le document ---------------------------------------------------------

    def test_le_document_sort_aux_trois_formats(self):
        for fmt in ('pdf', 'xlsx', 'csv'):
            with self.subTest(fmt=fmt):
                r = self._appel(self.d['manager'], url=self.URL_DOC, export_format=fmt)
                self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_le_document_NOMME_la_portee_et_couvre_l_ecran(self):
        r = self._appel(
            self.d['manager'], url=self.URL_DOC, export_format='csv',
            warehouse=str(self.wh_a.id),
        )
        texte = b''.join(r.streaming_content).decode('utf-8-sig') if r.streaming else r.content.decode('utf-8-sig')
        self.assertIn('Rapport de la journée', texte)
        self.assertIn("Main WH · toute l'équipe", texte)
        for ref in ('VT-A-1', 'VT-A-2', 'VT-B-1', 'VT-M-1'):
            self.assertIn(ref, texte)
        for ref in ('VT-A-3', 'VT-C-1', 'VT-O-1'):
            self.assertNotIn(ref, texte)

    def test_le_document_du_magasinier_liste_ses_mouvements(self):
        r = self._appel(self.magasinier, url=self.URL_DOC, export_format='csv')
        texte = r.content.decode('utf-8-sig')
        self.assertIn('Savon', texte)
        self.assertNotIn('VT-', texte)

    def test_le_caissier_ne_filtre_pas_le_document_non_plus(self):
        r = self._appel(
            self.d['cashier_a'], url=self.URL_DOC, export_format='pdf',
            warehouse=str(self.wh_a.id),
        )
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r.data['code'], 'journee_personnelle')
