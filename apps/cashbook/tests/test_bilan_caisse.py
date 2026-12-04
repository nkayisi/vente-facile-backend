"""
Le bilan de caisse : Actif, Passif et Synthèse, une colonne par devise et un
total converti en devise principale. Une liste à plat de motifs, et un seul
total : ni intertitre, ni sous-total (décision du 2026-12-03).

Le demandeur est le GÉRANT (rôle borné), sauf mention : un propriétaire sort en
amont du périmètre entrepôt, et la moitié du code ne serait pas exécutée.
"""
from datetime import datetime
from decimal import Decimal

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.cashbook.bilan import (
    APPORTS_DE_FONDS,
    AUTRES_ENTREES,
    AUTRES_SORTIES,
    ENCAISSE,
    ENTREES,
    MONNAIE,
    RECOUVREMENTS,
    SORTIES,
    TRIS,
    VENTES,
    classer,
    construire_bilan,
)
from apps.cashbook.models import CashMovement, Expense, ExpenseCategory, IncomeCategory
from apps.inventory.models import Warehouse
from apps.organizations.models import OrganizationMembership
from apps.sales.models import Register, RegisterSession
from apps.sales.tests._helpers import make_org_with_users, make_user
from apps.settings.models import Currency, OrganizationCurrency

BASE = '/api/v1/cash-movements'


def _le(annee, mois, jour, heure=10):
    return timezone.make_aware(datetime(annee, mois, jour, heure, 0))


class ClasserTests(SimpleTestCase):
    """La table de classement, une règle par test."""

    def test_une_entree_suit_sa_categorie_apport_de_fonds_compris(self):
        for type_ in ('other_in', 'fund_in'):
            with self.subTest(type_=type_):
                self.assertEqual(
                    classer('in', type_, categorie_entree='c1'), (ENTREES, 'entree:c1', None),
                )

    def test_un_apport_de_fonds_sans_categorie_a_sa_ligne(self):
        self.assertEqual(classer('in', 'fund_in'), (ENTREES, APPORTS_DE_FONDS, None))

    def test_ce_qui_vient_du_comptoir_a_sa_ligne(self):
        self.assertEqual(classer('in', 'sale'), (ENTREES, VENTES, ENCAISSE))
        self.assertEqual(classer('in', 'debt_collection'), (ENTREES, RECOUVREMENTS, None))

    def test_la_monnaie_rendue_se_deduit_des_ventes(self):
        self.assertEqual(classer('out', 'change'), (ENTREES, VENTES, MONNAIE))

    def test_toute_autre_entree_sans_categorie_va_dans_autres(self):
        for type_ in ('other_in', 'supplier_refund', 'adjustment', 'inconnu'):
            with self.subTest(type_=type_):
                self.assertEqual(classer('in', type_), (ENTREES, AUTRES_ENTREES, None))

    def test_une_sortie_suit_sa_categorie_de_depense(self):
        self.assertEqual(
            classer('out', 'expense', categorie_sortie='d1'), (SORTIES, 'sortie:d1', None),
        )
        self.assertEqual(
            classer('out', 'other_out', categorie_sortie='d1'), (SORTIES, 'sortie:d1', None),
        )
        self.assertEqual(classer('out', 'expense'), (SORTIES, 'depenses_non_classees', None))

    def test_les_sorties_sans_categorie_se_rangent_par_type(self):
        for type_ in ('purchase', 'sale_return', 'fund_out'):
            with self.subTest(type_=type_):
                self.assertEqual(classer('out', type_), (SORTIES, f'type:{type_}', None))
        self.assertEqual(classer('out', 'adjustment'), (SORTIES, 'type:adjustment_out', None))
        self.assertEqual(classer('out', 'inconnu'), (SORTIES, AUTRES_SORTIES, None))


class _MoisDuGerant(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.session = RegisterSession.objects.create(
            organization=self.org, register=self.d['register'],
            opened_by=self.d['manager'], status='closed',
            opening_balance=Decimal('0'),
        )
        self.divers = IncomeCategory.objects.create(organization=self.org, name='Divers')
        self.apport = IncomeCategory.objects.create(organization=self.org, name='Apport')
        self.loyer = ExpenseCategory.objects.create(organization=self.org, name='Loyer')
        self.transport = ExpenseCategory.objects.create(organization=self.org, name='Transport')
        depense = Expense.objects.create(
            organization=self.org, reference='DEP-1', category=self.loyer,
            description='Loyer octobre', amount=Decimal('300'),
            expense_date=_le(2026, 10, 2).date(), warehouse=self.d['warehouse'],
            created_by=self.d['manager'], status='paid',
        )

        self.mvt(_le(2026, 9, 20), 'in', '700', 'other_in', cat_entree=self.divers)
        self.mvt(_le(2026, 10, 3, 9), 'in', '5000', 'sale')
        self.mvt(_le(2026, 10, 3, 15), 'in', '20', 'sale', devise='USD')
        self.mvt(_le(2026, 10, 4), 'in', '1000', 'debt_collection')
        self.mvt(_le(2026, 10, 5), 'in', '200', 'other_in', cat_entree=self.divers)
        self.mvt(_le(2026, 10, 6), 'in', '3000', 'other_in', cat_entree=self.apport)
        self.mvt(_le(2026, 10, 6), 'in', '50', 'other_in', devise='USD', cat_entree=self.apport)
        self.mvt(_le(2026, 10, 7), 'in', '100', 'fund_in', devise='USD')
        self.mvt(_le(2026, 10, 8), 'out', '300', 'expense', expense=depense)
        self.mvt(_le(2026, 10, 9), 'out', '50', 'other_out', cat_sortie=self.loyer)
        self.mvt(_le(2026, 10, 9), 'out', '40', 'other_out', cat_sortie=self.transport)
        self.mvt(_le(2026, 10, 3, 9), 'out', '500', 'change')
        self.mvt(_le(2026, 10, 10), 'out', '10', 'other_out', devise='USD')
        # Annulé : ni ligne, ni total.
        self.mvt(_le(2026, 10, 11), 'in', '99999', 'sale', annule=True)

        self.client.force_authenticate(user=self.d['manager'])
        self.client.credentials(HTTP_X_ORGANIZATION_ID=str(self.org.id))

    def mvt(self, quand, sens, montant, type_, *, devise='CDF', cat_entree=None,
            cat_sortie=None, expense=None, session=None, annule=False):
        self._n = getattr(self, '_n', 0) + 1
        return CashMovement.objects.create(
            organization=self.org, reference=f'MC-B-{self._n:03d}',
            movement_type=type_, direction=sens, amount=Decimal(montant),
            currency=devise, movement_date=quand, created_by=self.d['manager'],
            session=session or self.session, income_category=cat_entree,
            expense_category=cat_sortie, expense=expense, is_cancelled=annule,
        )

    def get(self, chemin, **params):
        r = self.client.get(f'{BASE}/{chemin}/', params)
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.content[:300])
        return r.data

    def octobre(self):
        return self.get('bilan', scope='monthly', year=2026, month=10)

    @staticmethod
    def motifs(bilan, vue):
        """Les rangs d'une vue (`actif` ou `passif`), son total final exclu."""
        rangs = bilan['vues'][vue]
        assert rangs[-1]['key'].startswith('total:'), rangs[-1]
        return rangs[:-1]

    def lignes(self, bilan, vue):
        """Les motifs d'une vue (sans les sous-lignes), par libellé."""
        return {r['label']: r for r in self.motifs(bilan, vue) if r['style'] == 'line'}

    def montants(self, bilan, vue):
        return {libelle: r['amounts'] for libelle, r in self.lignes(bilan, vue).items()}

    def ordre(self, bilan, vue):
        return [r['label'] for r in self.motifs(bilan, vue) if r['style'] == 'line']

    def par_cle(self, bilan, vue='synthese'):
        return {r['key']: r for r in bilan['vues'][vue]}


class BilanTests(_MoisDuGerant):
    def test_actif_moins_passif_egale_le_net_du_rapport(self):
        """La monnaie est déplacée, jamais perdue : la Synthèse tombe sur le tiroir."""
        bilan = self.octobre()
        rapport = {
            l['currency']: l
            for l in self.get('monthly-report', year=2026, month=10)['by_currency']
        }
        monnaie = {'CDF': Decimal('500'), 'USD': Decimal('0')}
        for devise in bilan['currencies']:
            with self.subTest(devise=devise):
                actif = Decimal(bilan['total_in']['amounts'][devise])
                passif = Decimal(bilan['total_out']['amounts'][devise])
                self.assertEqual(actif - passif, rapport[devise]['net'])
                self.assertEqual(actif + monnaie[devise], rapport[devise]['total_in'])
                self.assertEqual(passif + monnaie[devise], rapport[devise]['total_out'])

    def test_les_ventes_sont_nettes_de_la_monnaie_rendue(self):
        bilan = self.octobre()
        rangs = self.motifs(bilan, 'actif')
        i = next(i for i, r in enumerate(rangs) if r['label'] == 'Ventes')
        ventes, encaisse, monnaie = rangs[i:i + 3]
        self.assertEqual(ventes['amounts'], {'CDF': '4500.00', 'USD': '20.00'})
        self.assertEqual((encaisse['label'], encaisse['style']), ('Encaissé', 'detail'))
        self.assertEqual(encaisse['amounts'], {'CDF': '5000.00', 'USD': '20.00'})
        self.assertEqual((monnaie['label'], monnaie['style']), ('Dont monnaie rendue', 'detail'))
        self.assertEqual(monnaie['amounts'], {'CDF': '-500.00', 'USD': '0.00'})
        # Plus aucune ligne de monnaie au Passif.
        self.assertNotIn('Monnaie rendue', self.lignes(bilan, 'passif'))

    def test_une_sortie_manuelle_et_une_depense_de_meme_categorie_font_une_ligne(self):
        sorties = self.ordre(self.octobre(), 'passif')
        self.assertEqual(sorties.count('Loyer'), 1)
        self.assertEqual(self.montants(self.octobre(), 'passif')['Loyer']['CDF'], '350.00')

    def test_un_apport_est_un_motif_comme_un_autre(self):
        actif = self.montants(self.octobre(), 'actif')
        self.assertEqual(actif['Apport'], {'CDF': '3000.00', 'USD': '50.00'})
        self.assertEqual(actif['Apports de fonds'], {'CDF': '0.00', 'USD': '100.00'})

    def test_les_autres_entrees_sans_categorie_vont_dans_autres(self):
        self.mvt(_le(2026, 10, 12), 'in', '70', 'supplier_refund')
        self.mvt(_le(2026, 10, 12), 'in', '30', 'adjustment')
        self.mvt(_le(2026, 10, 12), 'in', '5', 'other_in')
        actif = self.montants(self.octobre(), 'actif')
        self.assertEqual(actif['Autres entrées']['CDF'], '105.00')
        self.assertEqual(set(actif), {
            'Ventes', 'Recouvrements de créances', 'Divers', 'Apport', 'Apports de fonds',
            'Autres entrées',
        })

    def test_chaque_motif_porte_son_nombre_de_mouvements(self):
        bilan = self.octobre()
        actif = self.lignes(bilan, 'actif')
        # Deux encaissements (un par devise) ; la monnaie n'est pas une vente.
        self.assertEqual(actif['Ventes']['count'], 2)
        self.assertEqual(self.lignes(bilan, 'passif')['Loyer']['count'], 2)
        details = {r['label']: r for r in self.motifs(bilan, 'actif')}
        self.assertEqual(details['Dont monnaie rendue']['count'], 1)
        self.assertIsNone(self.par_cle(bilan)['opening']['count'])

    def test_l_ordre_est_alphabetique_par_defaut(self):
        self.mvt(_le(2026, 10, 12), 'in', '5', 'other_in')
        bilan = self.octobre()
        self.assertEqual(bilan['tri'], 'alpha')
        self.assertEqual(self.ordre(bilan, 'actif'), [
            'Apport', 'Apports de fonds', 'Divers', 'Recouvrements de créances', 'Ventes',
            'Autres entrées',
        ])
        self.assertEqual(self.ordre(bilan, 'passif'), ['Loyer', 'Transport', 'Autres sorties'])

    def test_chaque_tri_garde_autres_en_dernier(self):
        # « Autres entrées » est le plus gros poste : il reste quand même dernier.
        self.mvt(_le(2026, 10, 12), 'in', '999999', 'other_in')
        # Converti au taux 1 de la fixture : Ventes 4 520, Apport 3 050,
        # Recouvrements 1 000, Divers 200, Apports de fonds 100.
        attendus = {
            'montant_desc': ['Ventes', 'Apport', 'Recouvrements de créances', 'Divers',
                             'Apports de fonds'],
            'montant_asc': ['Apports de fonds', 'Divers', 'Recouvrements de créances',
                            'Apport', 'Ventes'],
            # Deux mouvements pour Apport et Ventes, un pour les autres ; à
            # égalité, l'ordre alphabétique.
            'nombre': ['Apport', 'Ventes', 'Apports de fonds', 'Divers',
                       'Recouvrements de créances'],
            'comptoir': ['Ventes', 'Recouvrements de créances', 'Apports de fonds', 'Apport',
                         'Divers'],
        }
        for tri, ordre in attendus.items():
            with self.subTest(tri=tri):
                bilan = self.get('bilan', scope='monthly', year=2026, month=10, tri=tri)
                self.assertEqual(bilan['tri'], tri)
                self.assertEqual(self.ordre(bilan, 'actif'), ordre + ['Autres entrées'])

    def test_les_sous_lignes_restent_sous_les_ventes_quel_que_soit_le_tri(self):
        for tri in TRIS:
            with self.subTest(tri=tri):
                rangs = self.motifs(
                    self.get('bilan', scope='monthly', year=2026, month=10, tri=tri), 'actif',
                )
                i = next(i for i, r in enumerate(rangs) if r['label'] == 'Ventes')
                self.assertEqual(
                    [r['label'] for r in rangs[i + 1:i + 3]],
                    ['Encaissé', 'Dont monnaie rendue'],
                )

    def test_la_synthese_porte_les_motifs_a_plat_puis_les_soldes(self):
        bilan = self.octobre()
        rangs = bilan['vues']['synthese']
        cles = [r['key'] for r in rangs]
        self.assertEqual(cles[0], 'opening')
        self.assertEqual(cles[-3:], ['net', 'conversion_gap', 'closing'])
        # Les motifs de l'Actif, son total, ceux du Passif, son total.
        i_actif, i_passif = cles.index('total:actif'), cles.index('total:passif')
        actif = [r['label'] for r in rangs[1:i_actif] if r['style'] == 'line']
        passif = [r['label'] for r in rangs[i_actif + 1:i_passif] if r['style'] == 'line']
        self.assertEqual(actif, self.ordre(bilan, 'actif'))
        self.assertEqual(passif, self.ordre(bilan, 'passif'))
        par_cle = self.par_cle(bilan)
        self.assertEqual(par_cle['opening']['label'], 'Report à nouveau au 01/10/2026')
        self.assertEqual(par_cle['opening']['amounts'], {'CDF': '700.00', 'USD': '0.00'})
        self.assertEqual(par_cle['total:actif']['label'], "Total de l'actif")
        self.assertEqual(par_cle['total:passif']['label'], 'Total du passif')
        self.assertEqual(par_cle['net']['label'], 'Solde du mois')
        self.assertEqual(par_cle['net']['amounts'], {'CDF': '8310.00', 'USD': '160.00'})
        self.assertEqual(par_cle['closing']['label'], 'Solde de fin de mois')
        # 700 + (4500 + 1000 + 200 + 3000) − (350 + 40)
        self.assertEqual(par_cle['closing']['amounts']['CDF'], '9010.00')

    def test_ni_intertitre_ni_sous_total(self):
        """
        Les rubriques « Les entrées », « Apport en capital », « Les sorties » et
        leurs sous-totaux sont retirées : une liste de motifs, puis UN total.
        """
        bilan = self.octobre()
        for vue in ('actif', 'passif', 'synthese'):
            with self.subTest(vue=vue):
                rangs = bilan['vues'][vue]
                self.assertNotIn('section', {r['style'] for r in rangs})
                libelles = {r['label'] for r in rangs}
                for interdit in ('Les entrées', 'Les sorties', 'Total des entrées',
                                 'Total des apports', 'Résultat hors apports'):
                    self.assertNotIn(interdit, libelles)
        for vue, cle, libelle in (('actif', 'total:actif', "Total de l'actif"),
                                  ('passif', 'total:passif', 'Total du passif')):
            with self.subTest(vue=vue):
                rangs = bilan['vues'][vue]
                totaux = [r for r in rangs if r['style'] in ('total', 'grand_total')]
                self.assertEqual([(r['key'], r['style']) for r in totaux],
                                 [(cle, 'grand_total')])
                self.assertEqual(rangs[-1]['label'], libelle)
                self.assertEqual(rangs[0]['style'], 'line')

    def test_le_bilan_et_le_rapport_disent_le_meme_solde(self):
        cas = {
            'monthly': ('monthly-report', {'year': 2026, 'month': 10}),
            'annual': ('annual-report', {'year': 2026}),
            'custom': ('custom-report', {'date_from': '2026-10-02', 'date_to': '2026-10-09'}),
        }
        for scope, (chemin, params) in cas.items():
            with self.subTest(scope=scope):
                bilan = self.get('bilan', scope=scope, **params)
                rapport = self.get(chemin, **params)
                self.assertEqual(
                    set(bilan['currencies']), {l['currency'] for l in rapport['by_currency']},
                )
                for l in rapport['by_currency']:
                    d = l['currency']
                    self.assertEqual(Decimal(bilan['opening']['amounts'][d]), l['opening_balance'])
                    self.assertEqual(Decimal(bilan['net']['amounts'][d]), l['net'])
                    self.assertEqual(Decimal(bilan['closing']['amounts'][d]), l['closing_balance'])

    def test_la_journee_est_refusee(self):
        r = self.client.get(f'{BASE}/bilan/', {'scope': 'daily', 'date': '2026-10-03'})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('scope', r.data)

    def test_un_motif_est_une_seule_ligne_meme_sur_un_jeu_trie(self):
        """
        Un jeu trié par heure fait entrer le tri dans le GROUP BY. Chaque rangée
        d'agrégat s'ADDITIONNE à sa ligne, si bien que le bilan reste juste
        (mesuré : retirer le `.order_by()` de `_agregats` laisse ce test vert,
        et c'est voulu).
        """
        import datetime

        self.mvt(_le(2026, 10, 3, 17), 'in', '250', 'sale')
        trie = CashMovement.objects.filter(
            organization=self.org, is_cancelled=False,
            movement_date__date=datetime.date(2026, 10, 3),
        ).order_by('movement_date', 'id')
        bilan = construire_bilan(
            trie, devises=['CDF', 'USD'], ouverture={}, principale='CDF', scope='custom',
            libelle='Le 3', debut=datetime.date(2026, 10, 3), fin=datetime.date(2026, 10, 3),
            taux={'CDF': Decimal('1'), 'USD': Decimal('1')},
        )
        ventes = [l for l in bilan['lines'][ENTREES] if l['key'] == VENTES]
        self.assertEqual(len(ventes), 1)
        self.assertEqual(ventes[0]['amounts']['CDF'], Decimal('4750'))
        self.assertEqual(ventes[0]['count'], 3)

    def test_le_perimetre_du_gerant_s_applique(self):
        depot = Warehouse.objects.create(
            organization=self.org, branch=self.d['branch'], name='Réserve', code='RES',
        )
        caisse = Register.objects.create(
            organization=self.org, branch=self.d['branch'], warehouse=depot,
            name='Caisse réserve', code='C2',
        )
        ailleurs = RegisterSession.objects.create(
            organization=self.org, register=caisse, opened_by=self.d['cashier_b'],
            status='closed', opening_balance=Decimal('0'),
        )
        self.mvt(_le(2026, 10, 3), 'in', '777777', 'sale', session=ailleurs)
        self.assertEqual(self.montants(self.octobre(), 'actif')['Ventes']['CDF'], '4500.00')

    def test_une_portee_ou_un_tri_inconnus_sont_refuses(self):
        for params, champ in (({'scope': 'hebdo'}, 'scope'),
                              ({'scope': 'monthly', 'tri': 'au_hasard'}, 'tri')):
            with self.subTest(champ=champ):
                r = self.client.get(f'{BASE}/bilan/', params)
                self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(champ, r.data)

    def test_sans_le_droit_des_rapports_le_bilan_est_refuse(self):
        magasinier = make_user('mag@vf.test', 'Mag', 'Asinier')
        membre = OrganizationMembership.objects.create(
            user=magasinier, organization=self.org,
            role=OrganizationMembership.Role.STOCK_KEEPER, is_active=True,
        )
        membre.assigned_warehouses.add(self.d['warehouse'])
        self.client.force_authenticate(user=magasinier)
        r = self.client.get(f'{BASE}/bilan/', {'scope': 'monthly'})
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)


class ConversionTests(_MoisDuGerant):
    """
    Les flux au taux FIGÉ de chaque mouvement, les soldes au taux DU JOUR.

    Le dollar valait 2 500 FC quand les mouvements ont été faits ; il en vaut
    2 800 aujourd'hui. Le tiroir détient 160 $ en fin de mois : 48 000 FC
    d'écart, que la ligne « Écart de conversion » porte.
    """

    def setUp(self):
        super().setUp()
        CashMovement.objects.filter(currency='USD').update(exchange_rate=Decimal('2500'))
        usd, _ = Currency.objects.get_or_create(
            code='USD', defaults={'name': 'Dollar', 'symbol': '$'},
        )
        OrganizationCurrency.objects.create(
            organization=self.org, currency=usd, exchange_rate=Decimal('2800'),
        )

    def test_chaque_ligne_est_convertie_au_taux_fige(self):
        bilan = self.octobre()
        self.assertTrue(bilan['show_converted'])
        self.assertEqual(bilan['converted_currency'], 'CDF')
        # 5000 − 500 + 20 × 2 500
        self.assertEqual(self.lignes(bilan, 'actif')['Ventes']['converted'], '54500.00')
        # 3000 + 50 × 2 500
        self.assertEqual(self.lignes(bilan, 'actif')['Apport']['converted'], '128000.00')
        # 10 × 2 500, au Passif en positif
        self.assertEqual(self.lignes(bilan, 'passif')['Autres sorties']['converted'], '25000.00')

    def test_les_soldes_sont_au_taux_du_jour_et_l_ecart_ferme_la_colonne(self):
        par_cle = self.par_cle(self.octobre())
        self.assertEqual(par_cle['opening']['converted'], '700.00')
        # 9 010 FC + 160 $ × 2 800
        self.assertEqual(par_cle['closing']['converted'], '457010.00')
        self.assertEqual(par_cle['conversion_gap']['converted'], '48000.00')
        self.assertEqual(par_cle['conversion_gap']['amounts'], {'CDF': None, 'USD': None})
        self.assertEqual(
            Decimal(par_cle['opening']['converted']) + Decimal(par_cle['net']['converted'])
            + Decimal(par_cle['conversion_gap']['converted']),
            Decimal(par_cle['closing']['converted']),
        )

    def test_sans_taux_enregistre_le_dernier_mouvement_fait_foi(self):
        OrganizationCurrency.objects.filter(organization=self.org).delete()
        par_cle = self.par_cle(self.octobre())
        # 9 010 FC + 160 $ × 2 500 (le taux du dernier mouvement en dollars)
        self.assertEqual(par_cle['closing']['converted'], '409010.00')

    def test_une_seule_devise_n_a_ni_colonne_convertie_ni_ecart(self):
        CashMovement.objects.filter(currency='USD').delete()
        bilan = self.octobre()
        self.assertEqual(bilan['currencies'], ['CDF'])
        self.assertFalse(bilan['show_converted'])
        self.assertNotIn('conversion_gap', self.par_cle(bilan))
