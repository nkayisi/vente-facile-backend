"""
Le solde d'une caisse est la SOMME de ses mouvements, plus le dernier « solde après ».

┌──────────────────────────────────────────────────────────────────────────────┐
│ L'ANCIEN CALCUL SE TROMPAIT DANS TROIS CAS, ET CE FICHIER LES REJOUE TOUS.  │
│                                                                              │
│ `_report_by_currency` et `balance` lisaient le `balance_after` du dernier    │
│ mouvement par date. Le scénario ci-dessous est bâti pour que ce chiffre soit │
│ FAUX : un mouvement rejoué du journal, antidaté, que la chaîne a perdu ; un  │
│ mouvement annulé resté dans la chaîne ; et un apport d'un AUTRE entrepôt,    │
│ que la chaîne de l'établissement compte et que le gérant ne doit pas voir.   │
│ Les `balance_after` sont ceux que `services._movement` aurait écrits.        │
└──────────────────────────────────────────────────────────────────────────────┘

Le demandeur est le GÉRANT (rôle borné) : un propriétaire sort en amont du
périmètre entrepôt, et la moitié du code ne serait pas exécutée.
"""
from datetime import datetime
from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.cashbook.models import CashMovement
from apps.inventory.models import Warehouse
from apps.organizations.models import OrganizationMembership
from apps.sales.models import Register, RegisterSession
from apps.sales.tests._helpers import make_org_with_users, make_user

BASE = '/api/v1/cash-movements'


def _le(annee, mois, jour, heure=10, minute=0):
    """Un instant à Kinshasa : le jour du marchand, pas celui de Greenwich."""
    return timezone.make_aware(datetime(annee, mois, jour, heure, minute))


class _CaisseDuGerant(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.session = RegisterSession.objects.create(
            organization=self.org, register=self.d['register'],
            opened_by=self.d['manager'], status='closed',
            opening_balance=Decimal('0'),
        )
        # Un second dépôt, que le gérant n'a pas.
        depot = Warehouse.objects.create(
            organization=self.org, branch=self.d['branch'],
            name='Réserve', code='RES',
        )
        caisse = Register.objects.create(
            organization=self.org, branch=self.d['branch'], warehouse=depot,
            name='Caisse réserve', code='C2',
        )
        self.session_ailleurs = RegisterSession.objects.create(
            organization=self.org, register=caisse,
            opened_by=self.d['cashier_b'], status='closed',
            opening_balance=Decimal('0'),
        )
        self.client.force_authenticate(user=self.d['manager'])
        self.client.credentials(HTTP_X_ORGANIZATION_ID=str(self.org.id))

    def mvt(self, quand, sens, montant, devise='CDF', *, session=None,
            annule=False, apres='0', type_=None):
        self._numero = getattr(self, '_numero', 0) + 1
        return CashMovement.objects.create(
            reference=f'MC-TEST-{self._numero:04d}',
            organization=self.org,
            movement_type=type_ or ('other_in' if sens == 'in' else 'other_out'),
            direction=sens, amount=Decimal(montant), currency=devise,
            movement_date=quand, created_by=self.d['manager'],
            session=session or self.session, is_cancelled=annule,
            balance_after=Decimal(apres),
        )

    def get(self, chemin, **params):
        r = self.client.get(f'{BASE}/{chemin}/', params)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content[:300])
        return r.data

    @staticmethod
    def par_devise(rapport):
        return {l['currency']: l for l in rapport['by_currency']}


class OuvertureTests(_CaisseDuGerant):
    """Octobre 2026 s'ouvre sur ce que septembre a réellement laissé."""

    def setUp(self):
        super().setUp()
        self.mvt(_le(2026, 9, 10), 'in', '1000', apres='1000')
        # Annulé : il reste dans la chaîne écrite après lui.
        self.mvt(_le(2026, 9, 12), 'in', '999', apres='1999', annule=True)
        # Un autre dépôt : la chaîne de l'établissement le compte.
        self.mvt(_le(2026, 9, 15), 'in', '5000', apres='6999',
                 session=self.session_ailleurs)
        self.mvt(_le(2026, 9, 25), 'out', '200', apres='6799')
        # Rejoué du journal APRÈS le 25, mais daté du 20 (l'heure du geste) :
        # son solde part du 25, et aucun mouvement suivant ne le reprendra.
        self.mvt(_le(2026, 9, 20), 'in', '300', apres='7099')
        self.mvt(_le(2026, 9, 18), 'in', '50', devise='USD', apres='50')
        self.mvt(_le(2026, 10, 3), 'in', '400', apres='7199')

    def octobre(self):
        return self.par_devise(self.get('monthly-report', year=2026, month=10))

    def test_un_mouvement_rejoue_antidate_compte_dans_l_ouverture(self):
        # 1000 − 200 + 300 : le rejeu y est, l'annulé et l'autre dépôt non.
        self.assertEqual(self.octobre()['CDF']['opening_balance'], Decimal('1100.00'))

    def test_un_annule_avant_la_fenetre_ne_compte_pas(self):
        CashMovement.objects.filter(amount=Decimal('300')).delete()
        self.assertEqual(self.octobre()['CDF']['opening_balance'], Decimal('800.00'))

    def test_l_ouverture_d_un_gerant_ignore_l_autre_entrepot(self):
        cloture = self.octobre()['CDF']['closing_balance']
        self.assertEqual(cloture, Decimal('1500.00'))
        self.assertNotEqual(cloture, Decimal('7199.00'))

    def test_chaque_devise_a_son_ouverture(self):
        self.assertEqual(self.octobre()['USD']['opening_balance'], Decimal('50.00'))

    def test_l_ouverture_d_un_mois_est_la_cloture_du_precedent(self):
        septembre = self.par_devise(self.get('monthly-report', year=2026, month=9))
        self.assertEqual(
            septembre['CDF']['closing_balance'], self.octobre()['CDF']['opening_balance'],
        )


class SoldeCourantTests(_CaisseDuGerant):
    """Le solde après chaque mouvement du jour, dans SA devise."""

    def setUp(self):
        super().setUp()
        self.mvt(_le(2026, 10, 2), 'in', '1000')
        self.premier = self.mvt(_le(2026, 10, 3, 8), 'in', '100')
        self.mvt(_le(2026, 10, 3, 9), 'in', '20', devise='USD')
        self.mvt(_le(2026, 10, 3, 11), 'out', '30')

    def jour(self, **params):
        return self.get('daily-report', date='2026-10-03', **params)

    def test_le_solde_courant_du_dernier_mouvement_egale_la_cloture(self):
        rapport = self.jour()
        dernier_cdf = [m for m in rapport['movements']['results'] if m['currency'] == 'CDF'][-1]
        self.assertEqual(
            Decimal(dernier_cdf['running_balance']),
            self.par_devise(rapport)['CDF']['closing_balance'],
        )
        self.assertEqual(dernier_cdf['running_balance'], '1070.00')

    def test_chaque_mouvement_porte_le_solde_de_sa_devise(self):
        soldes = [(m['currency'], m['running_balance'])
                  for m in self.jour()['movements']['results']]
        self.assertEqual(
            soldes, [('CDF', '1100.00'), ('USD', '20.00'), ('CDF', '1070.00')],
        )

    def test_la_pagination_ne_remet_pas_le_solde_a_zero(self):
        page = self.jour(page=3, page_size=1)['movements']
        self.assertEqual(page['count'], 3)
        self.assertEqual(page['results'][0]['running_balance'], '1070.00')

    def test_le_solde_stocke_reste_pour_les_anciens_terminaux(self):
        self.assertIn('balance_after', self.jour()['movements']['results'][0])


class PeriodesPivoteesTests(_CaisseDuGerant):
    """Chaque devise sur chaque période, son solde reporté (le document l'emploie)."""

    def setUp(self):
        super().setUp()
        self.mvt(_le(2026, 9, 30), 'in', '70', devise='USD')
        self.mvt(_le(2026, 10, 3), 'in', '500')
        self.mvt(_le(2026, 10, 5), 'out', '20', devise='USD')

    def periodes(self, *, par_mois):
        import datetime

        from apps.cashbook.soldes import periodes, soldes_avant
        from apps.cashbook.views import CashMovementViewSet

        base = CashMovement.objects.filter(organization=self.org, is_cancelled=False)
        if par_mois:
            fenetre = base.filter(movement_date__year=2026)
            seaux = CashMovementViewSet._movements_by_month(fenetre)
            borne = datetime.date(2026, 1, 1)
        else:
            fenetre = base.filter(movement_date__year=2026, movement_date__month=10)
            seaux = CashMovementViewSet._movements_by_day(fenetre)
            borne = datetime.date(2026, 10, 1)
        return periodes(seaux, ['CDF', 'USD'], soldes_avant(base, borne), par_mois=par_mois)

    def test_chaque_periode_porte_toutes_les_devises_et_reporte_le_solde(self):
        periodes = self.periodes(par_mois=False)
        self.assertEqual([p['key'] for p in periodes], ['2026-10-03', '2026-10-05'])
        trois, cinq = periodes
        self.assertEqual(set(trois['by_currency']), {'CDF', 'USD'})
        # Rien en USD le 3 : son solde est celui de l'ouverture.
        self.assertEqual(trois['by_currency']['USD']['total_in'], '0.00')
        self.assertEqual(trois['by_currency']['USD']['balance'], '70.00')
        self.assertEqual(cinq['by_currency']['USD']['balance'], '50.00')
        self.assertEqual(cinq['by_currency']['CDF']['balance'], '500.00')

    def test_l_annee_se_detaille_par_mois(self):
        periodes = self.periodes(par_mois=True)
        self.assertEqual([p['key'] for p in periodes], ['2026-09', '2026-10'])
        self.assertEqual(periodes[-1]['by_currency']['USD']['balance'], '50.00')


class FormeDesRapportsTests(_CaisseDuGerant):
    """
    Les quatre rapports gardent tous leurs champs d'avant (un terminal en
    service les lit), plus `currencies` et, pour une période, `periods` : les
    écrans neufs posent une colonne par devise. Rien d'autre.
    """

    COMMUNS = {'currency', 'currencies', 'opening_balance', 'closing_balance',
               'total_in', 'total_out', 'net', 'by_currency', 'by_type'}

    def setUp(self):
        super().setUp()
        self.mvt(_le(2026, 10, 3), 'in', '500')

    def test_chaque_rapport_garde_ses_champs(self):
        periode = self.COMMUNS | {'count', 'expense_by_category', 'periods'}
        cas = {
            'daily-report': ({'date': '2026-10-03'}, self.COMMUNS | {'date', 'movements'}),
            'monthly-report': ({'year': 2026, 'month': 10},
                               periode | {'year', 'month', 'by_day'}),
            'annual-report': ({'year': 2026}, periode | {'year', 'by_month'}),
            'custom-report': ({'date_from': '2026-10-01', 'date_to': '2026-10-09'},
                              periode | {'date_from', 'date_to', 'by_day'}),
        }
        for chemin, (params, champs) in cas.items():
            with self.subTest(chemin=chemin):
                self.assertEqual(set(self.get(chemin, **params)), champs)

    def test_le_detail_pivote_reporte_le_solde_de_chaque_devise(self):
        """
        Une devise qui ne bouge pas un jour garde son solde ce jour-là : la
        colonne de l'écran ne se vide pas entre deux mouvements.
        """
        self.mvt(_le(2026, 9, 20), 'in', '40', devise='USD')
        self.mvt(_le(2026, 10, 5), 'in', '10', devise='USD')
        r = self.get('monthly-report', year=2026, month=10)
        self.assertEqual(r['currencies'], ['CDF', 'USD'])
        trois, cinq = r['periods']
        self.assertEqual(trois['key'], '2026-10-03')
        self.assertEqual(trois['by_currency']['CDF']['total_in'], '500.00')
        self.assertEqual(trois['by_currency']['USD']['total_in'], '0.00')
        self.assertEqual(trois['by_currency']['USD']['balance'], '40.00')
        self.assertEqual(cinq['by_currency']['USD']['balance'], '50.00')
        self.assertEqual(cinq['by_currency']['CDF']['balance'], '500.00')


class DevisesTests(_CaisseDuGerant):
    def devises(self):
        bilan = self.get('bilan', scope='monthly', year=2026, month=10)
        rapport = self.get('monthly-report', year=2026, month=10)
        self.assertEqual(
            [l['currency'] for l in rapport['by_currency']], bilan['currencies'],
        )
        return bilan['currencies']

    def test_la_principale_en_tete(self):
        self.org.currency = 'USD'
        self.org.save(update_fields=['currency'])
        self.mvt(_le(2026, 10, 3), 'in', '500')
        self.mvt(_le(2026, 10, 3), 'in', '5', devise='USD')
        self.assertEqual(self.devises(), ['USD', 'CDF'])

    def test_une_devise_revenue_a_zero_et_immobile_n_a_pas_de_colonne(self):
        self.mvt(_le(2025, 1, 3), 'in', '9', devise='EUR')
        self.mvt(_le(2025, 1, 4), 'out', '9', devise='EUR')
        self.mvt(_le(2026, 10, 3), 'in', '500')
        self.assertEqual(self.devises(), ['CDF'])

    def test_un_rapport_vide_compte_dans_la_principale(self):
        self.assertEqual(self.devises(), ['CDF'])


class FenetreDeLEcranTests(_CaisseDuGerant):
    """L'écran refuse ce que le document refuse : une faute de frappe est un 400."""

    def refus(self, chemin, **params):
        r = self.client.get(f'{BASE}/{chemin}/', params)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.content[:200])
        return r.data

    def test_une_date_illisible_rend_400_sur_l_ecran_aussi(self):
        self.assertIn('date', self.refus('daily-report', date='2026-13-45'))
        self.assertIn('month', self.refus('monthly-report', year=2026, month=13))
        self.assertIn('year', self.refus('annual-report', year='deux'))

    def test_une_page_illisible_rend_400(self):
        self.assertIn('page', self.refus('daily-report', page='abc'))
        self.assertIn('page_size', self.refus('daily-report', page_size=0))

    def test_une_periode_a_l_envers_est_refusee(self):
        self.assertIn('date_to', self.refus(
            'custom-report', date_from='2026-10-05', date_to='2026-10-01',
        ))


class SoldeActuelTests(_CaisseDuGerant):
    def test_le_solde_du_livre_egale_la_cloture_du_jour(self):
        aujourdhui = timezone.localdate()
        self.mvt(timezone.now(), 'in', '1000', apres='1000')
        self.mvt(timezone.now(), 'in', '777', apres='1777', annule=True)
        self.mvt(timezone.now(), 'out', '100', apres='1677')
        solde = {l['currency']: l['balance'] for l in self.get('balance')['by_currency']}
        jour = self.par_devise(self.get('daily-report', date=aujourdhui.isoformat()))
        self.assertEqual(solde['CDF'], Decimal('900.00'))
        self.assertEqual(solde['CDF'], jour['CDF']['closing_balance'])


class DroitDuDocumentTests(_CaisseDuGerant):
    def test_le_telechargement_exige_le_droit_des_rapports(self):
        """Un magasinier voit le livre de caisse, pas ses rapports : ni à l'écran, ni en fichier."""
        magasinier = make_user('mag@vf.test', 'Mag', 'Asinier')
        membre = OrganizationMembership.objects.create(
            user=magasinier, organization=self.org,
            role=OrganizationMembership.Role.STOCK_KEEPER, is_active=True,
        )
        membre.assigned_warehouses.add(self.d['warehouse'])
        self.client.force_authenticate(user=magasinier)
        for chemin in ('export-report', 'daily-report'):
            with self.subTest(chemin=chemin):
                r = self.client.get(f'{BASE}/{chemin}/', {'export_format': 'csv'})
                self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)


class UnTriNeMultipliePasLesLignesTests(_CaisseDuGerant):
    """
    `_sommes` range chaque rangée d'agrégat par AFFECTATION. Un tri explicite
    (la fenêtre du jour trie par heure) entrerait dans le GROUP BY : une rangée
    par mouvement, la dernière écrasant les autres, donc un total faux. C'est
    ce que son `.order_by()` empêche, et aucun appelant ne lui passe aujourd'hui
    un jeu trié : ce test le fait exprès.
    """

    def setUp(self):
        super().setUp()
        self.mvt(_le(2026, 10, 3, 9), 'in', '100', type_='sale')
        self.mvt(_le(2026, 10, 3, 15), 'in', '250', type_='sale')
        self.mvt(_le(2026, 10, 3, 17), 'out', '40', type_='change')

    def jeu_trie(self):
        return CashMovement.objects.filter(organization=self.org).order_by('movement_date', 'id')

    def test_les_totaux_d_une_devise_somment_toutes_ses_heures(self):
        from apps.cashbook.soldes import totaux_par_devise

        totaux = totaux_par_devise(self.jeu_trie())
        self.assertEqual(totaux['CDF']['total_in'], Decimal('350'))
        self.assertEqual(totaux['CDF']['net'], Decimal('310'))
        self.assertEqual(totaux['CDF']['count'], 3)


class BornesDeJourneeTests(_CaisseDuGerant):
    """
    Les bornes de date s'écrivent en INSTANTS, à minuit chez le marchand.

    Deux mouvements encadrent minuit : 23 h 30 le 10 mars (22 h 30 UTC) et
    0 h 30 le 11 (23 h 30 UTC le 10). En UTC ils tombent le même jour ; chez le
    marchand, chacun appartient à sa journée.
    """

    def setUp(self):
        super().setUp()
        self.veille = self.mvt(_le(2026, 3, 10, 23, 30), 'in', '100')
        self.matin = self.mvt(_le(2026, 3, 11, 0, 30), 'in', '40')

    def test_la_journee_commence_a_minuit_chez_le_marchand(self):
        jour = self.get('daily-report', date='2026-03-11')
        cdf = self.par_devise(jour)['CDF']
        self.assertEqual(cdf['opening_balance'], Decimal('100.00'))
        self.assertEqual(cdf['total_in'], Decimal('40.00'))

    def test_le_dernier_instant_du_jour_reste_dans_sa_journee(self):
        veille = self.par_devise(self.get('daily-report', date='2026-03-10'))['CDF']
        self.assertEqual(veille['total_in'], Decimal('100.00'))
        perso = self.par_devise(self.get(
            'custom-report', date_from='2026-03-01', date_to='2026-03-10',
        ))['CDF']
        self.assertEqual(perso['total_in'], Decimal('100.00'))

    def test_les_filtres_de_la_liste_suivent_la_meme_frontiere(self):
        r = self.client.get(f'{BASE}/', {'date_from': '2026-03-11', 'date_to': '2026-03-11'})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        lignes = r.data['results'] if isinstance(r.data, dict) else r.data
        self.assertEqual([str(l['id']) for l in lignes], [str(self.matin.id)])

    def test_une_date_illisible_de_la_liste_rend_400(self):
        r = self.client.get(f'{BASE}/', {'date_from': 'hier'})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.content[:200])
        self.assertIn('date_from', r.data)

    def test_aucun_filtre_de_date_ne_convertit_la_colonne(self):
        """
        `__date`, `__year` et `__month` font calculer à PostgreSQL la date
        locale de CHAQUE ligne : l'index `(organization, movement_date)` ne
        sert plus. Le regroupement par jour (`TruncDate`, dans le SELECT) en a
        le droit ; le WHERE, jamais.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        appels = [
            ('daily-report', {'date': '2026-03-11'}),
            ('monthly-report', {'year': 2026, 'month': 3}),
            ('annual-report', {'year': 2026}),
            ('custom-report', {'date_from': '2026-03-01', 'date_to': '2026-03-31'}),
            ('balance', {}),
            ('summary', {'date_from': '2026-03-01', 'date_to': '2026-03-31'}),
            ('', {'date_from': '2026-03-01', 'date_to': '2026-03-31'}),
        ]
        for chemin, params in appels:
            with self.subTest(chemin or 'liste'), CaptureQueriesContext(connection) as ctx:
                url = f'{BASE}/{chemin}/' if chemin else f'{BASE}/'
                r = self.client.get(url, params)
                self.assertEqual(r.status_code, status.HTTP_200_OK, r.content[:200])
            fautives = []
            for q in ctx.captured_queries:
                sql = q['sql']
                if 'cash_movements' not in sql or ' WHERE ' not in sql:
                    continue
                where = sql.split(' WHERE ', 1)[1].split(' GROUP BY ')[0]
                if 'AT TIME ZONE' in where:
                    fautives.append(where[:200])
            self.assertEqual(fautives, [], chemin or 'liste')
