"""
Le bénéfice : brut et net séparés, et une dépense ne le touche que si c'est une charge.

┌──────────────────────────────────────────────────────────────────────────────┐
│ « QUAND ON FAIT UNE DÉPENSE, ÇA DÉDUIT LE BÉNÉFICE. »                        │
│                                                                              │
│ Signalé par les marchands. Quatre calculs coexistaient, et aucun n'était     │
│ juste partout : le rapport par entrepôt retirait toute dépense, brouillon    │
│ compris ; le net retirait l'achat de marchandises une seconde fois (son coût │
│ est déjà dans les ventes) et l'argent que le propriétaire prend pour lui ;   │
│ le tableau de bord calculait le brut en TTC sur les seules ventes réglées ;  │
│ aucun ne déduisait les retours. Ces tests tiennent la règle arrêtée.         │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ LE DEMANDEUR EST LE GÉRANT, un rôle BORNÉ : le propriétaire sort en amont de
la moitié du code de périmètre, et c'est là que les défauts se cachaient.

Chaque montant attendu est calculé à la main dans le test qui l'affirme : une
attente recopiée d'une sortie du code validerait le code, pas la règle.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.cashbook import natures
from apps.cashbook.models import CashMovement, Expense, ExpenseCategory
from apps.core.clock import horloge_de_l_acte
from apps.inventory.models import Warehouse
from apps.organizations.models import OrganizationMembership
from apps.products.models import Product
from apps.reports import benefice
from apps.sales.models import Register, Sale, SaleItem, SaleReturn, SaleReturnItem
from apps.sales.register_sessions import open_register_session
from apps.sales.tests._helpers import make_org_with_users

D = Decimal
STATS = '/api/v1/reports/statistics/'


class _Base(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.wh_a = self.d['warehouse']
        self.gerant = self.d['manager']
        self.adhesion = OrganizationMembership.objects.get(
            user=self.gerant, organization=self.org,
        )
        self.loyer = ExpenseCategory.objects.create(organization=self.org, name='Loyer')
        self.achat = ExpenseCategory.objects.create(
            organization=self.org, name='Achat de marchandises',
            nature=natures.ACHAT_MARCHANDISES,
        )
        self.retrait = ExpenseCategory.objects.create(
            organization=self.org, name='Retrait du propriétaire',
            nature=natures.RETRAIT_PROPRIETAIRE,
        )
        self.savon = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV-1',
            cost_price=D('10'), selling_price=D('50'), track_inventory=False,
        )
        self.huile = Product.objects.create(
            organization=self.org, name='Huile', slug='huile', sku='HUI-1',
            cost_price=D('20'), selling_price=D('100'), track_inventory=False,
        )
        self._rang = 0
        self.client.force_authenticate(user=self.gerant)

    # --- Fabriques ----------------------------------------------------------

    def _ref(self, prefixe):
        self._rang += 1
        return f'{prefixe}-{self._rang:04d}'

    def _vente(self, lignes, *, remise='0', statut='completed', wh='a', quand=None,
               devise='CDF', taux='1', taxe='0', vendeur=None):
        """`lignes` : [(produit, quantité, prix unitaire)]. Le reste se déduit."""
        entrepot = {'a': self.wh_a, 'b': getattr(self, 'wh_b', None), None: None}[wh]
        vente = Sale.objects.create(
            organization=self.org, warehouse=entrepot, reference=self._ref('VT'),
            status=statut, currency=devise, exchange_rate=D(taux),
            sold_by=vendeur or self.gerant,
        )
        items = [
            SaleItem.objects.create(
                organization=self.org, sale=vente, product=p, quantity=D(q),
                unit_price=D(pu), discount_percentage=D('0'), tax_rate=D(taxe),
            )
            for p, q, pu in lignes
        ]
        sous_total = sum((i.subtotal for i in items), D('0'))
        taxes = sum((i.tax_amount for i in items), D('0'))
        champs = {
            'subtotal': sous_total, 'discount_amount': D(remise), 'tax_amount': taxes,
            'total': sous_total - D(remise) + taxes,
        }
        if quand is not None:
            champs['sale_date'] = quand
        Sale.objects.filter(pk=vente.pk).update(**champs)
        vente.refresh_from_db()
        return vente, items

    def _payer(self, categorie, montant, *, wh='a', quand=None, devise='CDF', taux='1',
               annule=False, date_depense=None, session=None):
        """Une dépense PAYÉE : la dépense, et la sortie de caisse qui la porte."""
        entrepot = {'a': self.wh_a, 'b': getattr(self, 'wh_b', None), None: None}[wh]
        quand = quand or timezone.now()
        depense = Expense.objects.create(
            organization=self.org, category=categorie, warehouse=entrepot,
            created_by=self.gerant, reference=self._ref('DEP'), description='Dépense',
            amount=D(montant), currency=devise, exchange_rate=D(taux),
            expense_date=date_depense or timezone.localdate(quand), status='paid',
        )
        CashMovement.objects.create(
            organization=self.org, expense=depense, session=session,
            direction='out', movement_type='expense', amount=D(montant),
            currency=devise, exchange_rate=D(taux), reference=self._ref('MVT'),
            description='Paiement', movement_date=quand, created_by=self.gerant,
            is_cancelled=annule,
        )
        return depense

    def _sortie(self, montant, *, categorie=None, type_='other_out', session=None,
                vente=None, quand=None):
        return CashMovement.objects.create(
            organization=self.org, expense_category=categorie, session=session,
            sale=vente, direction='out', movement_type=type_, amount=D(montant),
            currency='CDF', exchange_rate=D('1'), reference=self._ref('MVT'),
            description='Sortie', movement_date=quand or timezone.now(),
            created_by=self.gerant,
        )

    def _retour(self, vente, lignes, *, statut='completed', quand=None):
        """`lignes` : [(ligne de vente, quantité rendue, remise en rayon)]."""
        retour = SaleReturn.objects.create(
            organization=self.org, reference=self._ref('RET'), original_sale=vente,
            status=statut, reason='Contrôle', created_by=self.gerant,
            approved_at=(quand or timezone.now()) if statut == 'completed' else None,
        )
        for item, q, remise_en_rayon in lignes:
            SaleReturnItem.objects.create(
                organization=self.org, sale_return=retour, original_item=item,
                quantity=D(q), unit_price=item.unit_price,
                total=D(q) * item.unit_price, restock=remise_en_rayon,
            )
        return retour

    # --- Lectures -----------------------------------------------------------

    def _get(self, chemin, qui=None, **params):
        if qui is not None:
            self.client.force_authenticate(user=qui)
        params.setdefault('period', 'last_30_days')
        r = self.client.get(
            f'{STATS}{chemin}/', params, HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        return r.data

    def _marges(self, qui=None, **params):
        return self._get('profit_margins', qui, **params)

    def _dec(self, valeur):
        return None if valeur is None else D(str(valeur))


class UneDepenseNeToucheQueLeNetTests(_Base):

    def setUp(self):
        super().setUp()
        # 2 savons à 50 : CA HT 100, coût 20, brut 80.
        self._vente([(self.savon, '2', '50')])

    def test_une_charge_payee_ne_touche_PAS_le_brut(self):
        self._payer(self.loyer, '30')
        m = self._marges()
        self.assertEqual(self._dec(m['gross_profit']), D('80.00'))
        self.assertEqual(self._dec(m['total_expenses']), D('30.00'))
        self.assertEqual(self._dec(m['net_profit']), D('50.00'))
        self.assertEqual(
            [(c['name'], self._dec(c['amount']), c['count']) for c in m['charges_by_category']],
            [('Loyer', D('30.00'), 1)],
        )

    def test_une_charge_compte_au_jour_du_PAIEMENT(self):
        """
        Saisie il y a quarante jours et payée aujourd'hui : elle compte. Saisie
        aujourd'hui et payée il y a quarante jours : elle ne compte pas. C'est
        le jour où l'argent sort qui fait la charge.
        """
        il_y_a_40 = timezone.now() - timedelta(days=40)
        self._payer(self.loyer, '30', date_depense=timezone.localdate(il_y_a_40))
        self._payer(self.loyer, '999', quand=il_y_a_40,
                    date_depense=timezone.localdate())
        m = self._marges()
        self.assertEqual(self._dec(m['total_expenses']), D('30.00'))

    def test_brouillon_rejetee_et_sortie_annulee_ne_comptent_pas(self):
        for statut in ('draft', 'pending', 'approved', 'rejected', 'cancelled'):
            Expense.objects.create(
                organization=self.org, category=self.loyer, warehouse=self.wh_a,
                created_by=self.gerant, reference=self._ref('DEP'), description=statut,
                amount=D('500'), currency='CDF', exchange_rate=D('1'),
                expense_date=timezone.localdate(), status=statut,
            )
        self._payer(self.loyer, '700', annule=True)
        m = self._marges()
        self.assertEqual(self._dec(m['total_expenses']), D('0.00'))
        self.assertEqual(self._dec(m['net_profit']), D('80.00'))

    def test_achat_de_marchandises_et_retrait_sont_HORS_benefice(self):
        """
        L'achat de la marchandise revendue : son coût est DÉJÀ dans le coût des
        articles vendus. Le retirer aussi le comptait deux fois.
        """
        self._payer(self.achat, '500')
        self._payer(self.retrait, '40')
        m = self._marges()
        self.assertEqual(self._dec(m['total_expenses']), D('0.00'))
        self.assertEqual(self._dec(m['net_profit']), D('80.00'))
        hors = {h['key']: (self._dec(h['amount']), h['count']) for h in m['hors_benefice']}
        self.assertEqual(hors[natures.ACHAT_MARCHANDISES], (D('500.00'), 1))
        self.assertEqual(hors[natures.RETRAIT_PROPRIETAIRE], (D('40.00'), 1))

    def test_une_nature_changee_reecrit_le_net(self):
        """La nature se lit au jour du rapport : un reclassement corrige le passé."""
        self._payer(self.loyer, '30')
        self.loyer.nature = natures.EQUIPEMENT
        self.loyer.save()
        self.assertEqual(self._dec(self._marges()['net_profit']), D('80.00'))

    def test_une_sortie_manuelle_categorisee_compte_et_une_depense_UNE_fois(self):
        """
        La sortie saisie au comptoir porte sa catégorie directement ; la dépense
        payée la porte par sa dépense. Les deux comptent, et la dépense une
        seule fois (la dépense ET sa sortie ne s'additionnent pas).
        """
        session = open_register_session(self.org, self.d['register'].id, self.gerant)
        self._sortie('15', categorie=self.loyer, session=session)
        self._payer(self.loyer, '30')
        m = self._marges()
        self.assertEqual(self._dec(m['total_expenses']), D('45.00'))
        self.assertEqual(m['charges_by_category'][0]['count'], 2)

    def test_une_sortie_SANS_categorie_n_est_pas_une_charge(self):
        session = open_register_session(self.org, self.d['register'].id, self.gerant)
        self._sortie('25', session=session)
        m = self._marges()
        self.assertEqual(self._dec(m['total_expenses']), D('0.00'))
        hors = {h['key']: self._dec(h['amount']) for h in m['hors_benefice']}
        self.assertEqual(hors[benefice.NON_CLASSEES], D('25.00'))

    def test_la_monnaie_rendue_n_est_jamais_une_charge(self):
        vente = Sale.objects.filter(organization=self.org).first()
        self._sortie('7', categorie=self.loyer, type_='change', vente=vente)
        self.assertEqual(self._dec(self._marges()['total_expenses']), D('0.00'))

    def test_une_charge_en_USD_est_convertie_au_taux_fige(self):
        self._payer(self.loyer, '10', devise='USD', taux='2800')
        self.assertEqual(self._dec(self._marges()['total_expenses']), D('28000.00'))

    def test_une_marge_au_dela_de_mille_pour_cent_ne_fait_pas_500(self):
        """Une journée creuse où l'on paie le loyer : la marge nette dépasse -1000 %."""
        self._payer(self.loyer, '50000')
        m = self._marges()
        self.assertEqual(self._dec(m['net_profit']), D('-49920.00'))
        self.assertEqual(self._dec(m['net_margin_percentage']), D('-49920.00'))


class LesVentesTests(_Base):

    def test_une_vente_a_credit_SANS_acompte_compte(self):
        self._vente([(self.savon, '2', '50')], statut='pending')
        self._vente([(self.huile, '1', '100')], statut='draft')
        self._vente([(self.huile, '1', '100')], statut='cancelled')
        m = self._marges()
        self.assertEqual(m['sales_count'], 1)
        self.assertEqual(self._dec(m['gross_profit']), D('80.00'))

    def test_une_ligne_annoncee_en_CDF_sur_une_facture_en_USD(self):
        """
        Facture en dollars (1 USD = 2 800 FC). L'huile est annoncée en francs
        (2 800 FC) ; le savon est une ligne ANCIENNE, sans devise de ligne
        (1 USD). Les deux valent 2 800 FC : chacune doit recevoir la moitié du
        CA, soit 2 800 FC.

        ⚠ Ignorer le taux de la ligne multiplierait les francs par 2 800 ; le
        prendre sans condition diviserait la ligne ancienne par 2 800.
        """
        vente = Sale.objects.create(
            organization=self.org, warehouse=self.wh_a, reference=self._ref('VT'),
            status='completed', currency='USD', exchange_rate=D('2800'),
            sold_by=self.gerant,
        )
        SaleItem.objects.create(
            organization=self.org, sale=vente, product=self.huile, quantity=D('1'),
            unit_price=D('2800'), discount_percentage=D('0'), tax_rate=D('0'),
            price_currency='CDF', price_exchange_rate=D('1'),
        )
        SaleItem.objects.create(
            organization=self.org, sale=vente, product=self.savon, quantity=D('1'),
            unit_price=D('1'), discount_percentage=D('0'), tax_rate=D('0'),
            price_currency='', price_exchange_rate=D('1'),
        )
        Sale.objects.filter(pk=vente.pk).update(subtotal=D('2'), total=D('2'))

        par_produit = {
            r['product_name']: self._dec(r['total_revenue'])
            for r in self._get('product_profits')['results']
        }
        self.assertEqual(par_produit, {'Huile': D('2800.00'), 'Savon': D('2800.00')})
        self.assertEqual(self._dec(self._marges()['gross_profit']), D('5570.00'))

    def test_les_articles_les_plus_vendus_prennent_le_taux_de_la_LIGNE(self):
        """
        `SaleItem.total` est libellé dans `price_currency`. « Ventes par
        article » et « par catégorie » le multipliaient par le taux de la
        VENTE : 2 800 FC annoncés sur une facture en dollars ressortaient à
        7 840 000 FC, quand le tableau de bord, lui, prenait déjà le bon taux.
        """
        vente = Sale.objects.create(
            organization=self.org, warehouse=self.wh_a, reference=self._ref('VT'),
            status='completed', currency='USD', exchange_rate=D('2800'),
            sold_by=self.gerant,
        )
        SaleItem.objects.create(
            organization=self.org, sale=vente, product=self.huile, quantity=D('1'),
            unit_price=D('2800'), discount_percentage=D('0'), tax_rate=D('0'),
            price_currency='CDF', price_exchange_rate=D('1'),
        )
        SaleItem.objects.create(
            organization=self.org, sale=vente, product=self.savon, quantity=D('1'),
            unit_price=D('1'), discount_percentage=D('0'), tax_rate=D('0'),
            price_currency='', price_exchange_rate=D('1'),
        )
        Sale.objects.filter(pk=vente.pk).update(subtotal=D('2'), total=D('2'))

        par_produit = {
            r['product_name']: self._dec(r['total_revenue'])
            for r in self._get('top_products')['results']
        }
        self.assertEqual(par_produit, {'Huile': D('2800.00'), 'Savon': D('2800.00')})

    def test_le_cout_retombe_sur_le_catalogue_et_se_compte(self):
        vente, items = self._vente([(self.savon, '1', '50')])
        SaleItem.objects.filter(pk=items[0].pk).update(cost_price=D('0'))
        self.huile.cost_price = D('0')
        self.huile.save()
        self._vente([(self.huile, '1', '100')])
        m = self._marges()
        # Savon : coût du catalogue (10). Huile : aucun coût, signalée.
        self.assertEqual(self._dec(m['total_cost']), D('10.00'))
        self.assertEqual(m['lines_without_cost'], 1)

    def test_le_demi_centime_s_arrondit_loin_de_zero(self):
        """
        1,25 × 0,5 = 0,625. PostgreSQL arrondit le demi loin de zéro (0,63) ;
        `quantize` par défaut l'arrondirait au pair (0,62). Le SQL et Python
        doivent dire la même chose, sinon la somme par produit ne retombe pas
        sur le brut.
        """
        vente = Sale.objects.create(
            organization=self.org, warehouse=self.wh_a, reference=self._ref('VT'),
            status='completed', currency='USD', exchange_rate=D('0.5'),
            sold_by=self.gerant, subtotal=D('1.25'), total=D('1.25'),
        )
        SaleItem.objects.create(
            organization=self.org, sale=vente, product=self.savon, quantity=D('1'),
            unit_price=D('1.25'), discount_percentage=D('0'), tax_rate=D('0'),
        )
        vente.refresh_from_db()
        sql = benefice.chiffres_des_ventes(Sale.objects.filter(pk=vente.pk))['ca_ht']
        self.assertEqual(sql, D('0.63'))
        self.assertEqual(benefice.ca_ht_de_vente(vente), D('0.63'))
        self.assertEqual(sum(p for _, p in benefice.recettes_ht_par_ligne(vente)), D('0.63'))


class LesRetoursTests(_Base):
    """
    La vente : 2 savons à 50 et 1 huile à 100, taxe de 16 %, remise globale de
    20. CA HT 180, réparti 90 / 90. Coût 2 × 10 + 20 = 40. Brut 140.
    """

    def setUp(self):
        super().setUp()
        self.vente, self.items = self._vente(
            [(self.savon, '2', '50'), (self.huile, '1', '100')], remise='20', taxe='16',
        )
        self.ligne_savon = self.items[0]

    def test_sans_retour(self):
        self.assertEqual(self._dec(self._marges()['gross_profit']), D('140.00'))

    def test_un_retour_retire_sa_part_HT_et_son_cout_remis_en_rayon(self):
        """
        Un savon rendu sur deux : 90 × 1/2 = 45 de CA, et ses 10 de coût
        reviennent. ⚠ `SaleReturnItem.total` vaut 50 (le prix affiché) : il
        ignore la remise globale et la taxe.
        """
        self._retour(self.vente, [(self.ligne_savon, '1', True)])
        m = self._marges()
        self.assertEqual(self._dec(m['returns_revenue']), D('45.00'))
        self.assertEqual(self._dec(m['returns_cost_restocked']), D('10.00'))
        self.assertEqual(m['returns_count'], 1)
        self.assertEqual(self._dec(m['total_revenue']), D('135.00'))
        self.assertEqual(self._dec(m['gross_profit']), D('105.00'))

    def test_un_article_casse_garde_son_cout(self):
        self._retour(self.vente, [(self.ligne_savon, '1', False)])
        m = self._marges()
        self.assertEqual(self._dec(m['returns_cost_restocked']), D('0.00'))
        self.assertEqual(self._dec(m['gross_profit']), D('95.00'))

    def test_un_retour_compte_au_jour_de_son_APPROBATION(self):
        """La vente a quarante jours, le retour est d'aujourd'hui : il compte."""
        Sale.objects.filter(pk=self.vente.pk).update(
            sale_date=timezone.now() - timedelta(days=40),
        )
        self._retour(self.vente, [(self.ligne_savon, '1', True)])
        m = self._marges()
        self.assertEqual(m['sales_count'], 0)
        self.assertEqual(self._dec(m['gross_profit']), D('-35.00'))

    def test_un_retour_en_brouillon_ne_compte_pas(self):
        self._retour(self.vente, [(self.ligne_savon, '1', True)], statut='draft')
        self.assertEqual(self._dec(self._marges()['gross_profit']), D('140.00'))

    def test_le_retour_d_une_vente_annulee_ensuite_ne_compte_pas(self):
        self._retour(self.vente, [(self.ligne_savon, '1', True)])
        Sale.objects.filter(pk=self.vente.pk).update(status='cancelled')
        m = self._marges()
        self.assertEqual(m['returns_count'], 0)
        self.assertEqual(self._dec(m['gross_profit']), D('0.00'))


class UnSeulBrutPartoutTests(_Base):

    def setUp(self):
        super().setUp()
        vente, items = self._vente(
            [(self.savon, '3', '50'), (self.huile, '2', '100')], remise='35', taxe='16',
        )
        self._vente([(self.huile, '1', '100')], statut='pending')
        self._retour(vente, [(items[0], '1', True), (items[1], '1', False)])
        self._payer(self.loyer, '60')

    def test_la_somme_par_produit_egale_le_brut(self):
        brut = self._dec(self._marges()['gross_profit'])
        lignes = self._get('product_profits', page_size=100)['results']
        self.assertEqual(sum((self._dec(l['profit']) for l in lignes), D('0')), brut)

    def test_le_total_par_conditionnement_egale_le_brut(self):
        brut = self._dec(self._marges()['gross_profit'])
        r = self._get('sales-by-packaging')
        self.assertEqual(self._dec(r['total_gross_profit']), brut)

    def test_le_tableau_de_bord_dit_le_meme_brut(self):
        brut = self._dec(self._marges()['gross_profit'])
        r = self.client.get(
            f'/api/v1/organizations/{self.org.id}/dashboard/', {'period': 'month'},
            HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(self._dec(r.data['cards']['gross_profit']['value']), brut)

    def test_le_rapport_par_entrepot_dit_le_meme_brut(self):
        brut = self._dec(self._marges()['gross_profit'])
        r = self._get('by-warehouse')
        self.assertEqual(self._dec(r['total']['gross_profit']), brut)


class FiltresEtNetTests(_Base):

    def setUp(self):
        super().setUp()
        self.wh_b = Warehouse.objects.create(
            organization=self.org, branch=self.d['branch'], name='Dépôt Bravo', code='WH-B',
        )
        self.adhesion.assigned_warehouses.set([self.wh_a, self.wh_b])
        caisse_b = Register.objects.create(
            organization=self.org, branch=self.d['branch'], warehouse=self.wh_b,
            name='Caisse B', code='CB',
        )
        self.session_b = open_register_session(self.org, caisse_b.id, self.gerant)
        self._vente([(self.savon, '2', '50')])

    def test_une_charge_tombe_dans_UN_seul_entrepot(self):
        """
        Une dépense de A payée au tiroir de B est une charge de A. Une charge
        d'établissement payée au tiroir de B est une charge de B. ⚠ Filtrer par
        un OU des trois chemins compterait la première dans les deux.
        """
        self._payer(self.loyer, '100', wh='a', session=self.session_b)
        self._payer(self.loyer, '40', wh=None, session=self.session_b)
        a = self._marges(warehouse=str(self.wh_a.id))
        b = self._marges(warehouse=str(self.wh_b.id))
        self.assertEqual(self._dec(a['total_expenses']), D('100.00'))
        self.assertEqual(self._dec(b['total_expenses']), D('40.00'))

    def test_le_net_n_est_pas_calcule_pour_un_vendeur_choisi(self):
        self._payer(self.loyer, '30')
        m = self._marges(user=str(self.gerant.id))
        self.assertEqual(self._dec(m['gross_profit']), D('80.00'))
        self.assertIsNone(m['net_profit'])
        self.assertIsNone(m['total_expenses'])
        self.assertEqual(m['net_profit_unavailable_reason'], benefice.NET_POUR_UN_VENDEUR)

    def test_le_net_n_est_pas_calcule_pour_qui_ne_voit_que_ses_ventes(self):
        caissier = self.d['cashier_a']
        adhesion = OrganizationMembership.objects.get(user=caissier, organization=self.org)
        adhesion.extra_permissions = ['reports.view']
        adhesion.save()
        self._vente([(self.huile, '1', '100')], vendeur=caissier)
        self._payer(self.loyer, '30')
        m = self._marges(qui=caissier)
        self.assertEqual(self._dec(m['gross_profit']), D('80.00'))
        self.assertIsNone(m['net_profit'])
        self.assertEqual(m['net_profit_unavailable_reason'], benefice.NET_SUR_SES_VENTES)


class UnLecteurBorneNeCompteQueSesEntrepotsTests(_Base):
    """
    Une dépense de A payée au tiroir de B : un gérant de B seul la voit (elle est
    sortie de son tiroir), mais c'est une charge de A. Elle entrait dans son
    bénéfice net et tombait sous « Sans entrepôt » dans son rapport par
    entrepôt, charges ET caisse.
    """

    def setUp(self):
        super().setUp()
        self.wh_b = Warehouse.objects.create(
            organization=self.org, branch=self.d['branch'], name='Dépôt Bravo', code='WH-B',
        )
        self.adhesion.assigned_warehouses.set([self.wh_a, self.wh_b])
        caisse_b = Register.objects.create(
            organization=self.org, branch=self.d['branch'], warehouse=self.wh_b,
            name='Caisse B', code='CB',
        )
        session_b = open_register_session(self.org, caisse_b.id, self.gerant)
        # Le gérant ne lit plus que B.
        self.adhesion.assigned_warehouses.set([self.wh_b])
        self._payer(self.loyer, '100', wh='a', session=session_b)   # charge de A
        self._payer(self.loyer, '30', wh='b', session=session_b)    # charge de B
        self._payer(self.loyer, '40', wh=None)                      # établissement

    def test_le_net_d_un_gerant_de_B_ne_porte_pas_la_charge_de_A(self):
        self.assertEqual(self._dec(self._marges()['total_expenses']), D('30.00'))

    def test_son_rapport_par_entrepot_n_a_pas_d_ecart(self):
        r = self._get('by-warehouse')
        self.assertEqual([l['warehouse_name'] for l in r['warehouses']], ['Dépôt Bravo'])
        ligne = r['warehouses'][0]
        self.assertEqual(self._dec(ligne['charges_total']), D('30.00'))
        self.assertEqual(self._dec(r['total']['charges_total']), D('30.00'))
        self.assertEqual(self._dec(ligne['cash_out']), D('30.00'))
        self.assertEqual(self._dec(r['total']['cash_out']), D('30.00'))

    def test_le_proprietaire_range_chaque_charge_chez_elle(self):
        r = self._get('by-warehouse', qui=self.d['owner'])
        par_nom = {l['warehouse_name']: l for l in r['warehouses']}
        self.assertEqual(self._dec(par_nom['Dépôt Bravo']['charges_total']), D('30.00'))
        self.assertEqual(self._dec(par_nom[self.wh_a.name]['charges_total']), D('100.00'))
        # L'écart du propriétaire ne porte que l'établissement : 170 - 130 = 40.
        self.assertEqual(self._dec(r['total']['charges_total']), D('170.00'))
        self.assertEqual(self._dec(r['total']['cash_out']), D('170.00'))


class UneMargeExtremeSeLitTests(_Base):
    """
    Un CA d'un centime et une charge d'un milliard : la marge nette vaut
    -10 000 000 099 900 %, quatorze chiffres avant la virgule. Le sérialiseur la
    portait sur douze et le rapport répondait 500.
    """

    def test_le_rapport_rend_la_marge_entiere(self):
        self._vente([(self.savon, '1', '0.01')])
        self._payer(self.loyer, '1000000000')
        m = self._marges()
        # Brut : 0,01 - 10 de coût = -9,99. Net : -9,99 - 1 000 000 000.
        self.assertEqual(self._dec(m['net_profit']), D('-1000000009.99'))
        self.assertEqual(
            self._dec(m['net_margin_percentage']), D('-10000000099900.00'),
        )


class BudgetDeRequetesTests(_Base):
    """Le coût ne croît pas avec le nombre de ventes, de lignes ni de retours."""

    def _peupler(self, n):
        for _ in range(n):
            vente, items = self._vente([(self.savon, '2', '50'), (self.huile, '1', '100')])
            self._retour(vente, [(items[0], '1', True)])
            self._payer(self.loyer, '5')

    def _compter(self, chemin):
        with CaptureQueriesContext(connection) as ctx:
            self._get(chemin)
        return len(ctx.captured_queries)

    def test_le_cout_est_constant(self):
        self._peupler(2)
        avant = {c: self._compter(c) for c in ('profit_margins', 'product_profits')}
        self._peupler(10)
        apres = {c: self._compter(c) for c in ('profit_margins', 'product_profits')}
        self.assertEqual(apres, avant)


class ApprobationDuRetourTests(_Base):
    """Un retour approuvé hors ligne puis poussé garde l'heure de l'ACTE."""

    def test_approved_at_suit_l_horloge_de_l_acte(self):
        from apps.sales.returns_quotations import approve_return

        vente, items = self._vente([(self.savon, '1', '50')])
        retour = self._retour(vente, [(items[0], '1', False)], statut='draft')
        acte = timezone.now() - timedelta(days=2)
        with horloge_de_l_acte(acte):
            approve_return(retour, self.gerant)
        retour.refresh_from_db()
        self.assertEqual(retour.approved_at, acte)
