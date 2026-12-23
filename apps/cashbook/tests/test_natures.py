"""
La nature d'une catégorie de dépense : ce qui décide si elle réduit le bénéfice.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE PROPOSITION, JAMAIS UNE DÉCISION.                                        │
│                                                                              │
│ Le nom vient du marchand : « Achat » peut être celui de fournitures de       │
│ bureau. Classer d'office retirerait une vraie charge du bénéfice sans que    │
│ personne l'ait décidé. Le serveur PROPOSE, le propriétaire confirme ; et     │
│ seule une écriture explicite de la nature tranche la question (un renommage  │
│ la laisse posée).                                                            │
└──────────────────────────────────────────────────────────────────────────────┘

Rôle BORNÉ : le gérant, qui porte `cashbook.manage_categories`.
"""
import importlib
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.cashbook import natures
from apps.cashbook.models import CashMovement, ExpenseCategory
from apps.core.tests.migrations_harness import MigrationDataTestCase
from apps.sales.tests._helpers import make_org_with_users, make_user

CATEGORIES = '/api/v1/expense-categories/'
OPERATIONS = '/api/v1/sync/operations/'

#: (nom, nature proposée). « Fournitures » est la catégorie d'origine que tout
#: établissement reçoit : c'est une charge, jamais un achat de marchandises.
CAS = (
    ('Loyer', None),
    ('Électricité', None),
    ('Salaires', None),
    ('Fournitures', None),
    ('Achat de fournitures', None),
    ('', None),
    ('Achat de marchandises', natures.ACHAT_MARCHANDISES),
    ('ACHATS MARCHANDISES', natures.ACHAT_MARCHANDISES),
    ('Approvisionnement', natures.ACHAT_MARCHANDISES),
    ('Réassort grossiste', natures.ACHAT_MARCHANDISES),
    ('Achat de matériel', natures.EQUIPEMENT),
    ('Équipement', natures.EQUIPEMENT),
    ('Mobilier', natures.EQUIPEMENT),
    ('Retrait du propriétaire', natures.RETRAIT_PROPRIETAIRE),
    ('Prélèvement patron', natures.RETRAIT_PROPRIETAIRE),
)


class PropositionTests(APITestCase):

    def test_la_table_des_propositions(self):
        for nom, attendue in CAS:
            with self.subTest(nom=nom):
                self.assertEqual(natures.proposer_nature(nom), attendue)

    def test_la_migration_dit_la_meme_chose_que_le_module(self):
        """
        La migration RECOPIE l'heuristique (une migration ne doit pas changer de
        sens quand le module évolue). À ce jour, les deux disent la même chose.
        """
        migration = importlib.import_module('apps.cashbook.migrations.0013_nature_des_categories')
        self.assertEqual(migration._JAMAIS, natures._JAMAIS)
        self.assertEqual(migration._MOTS, natures._MOTS)
        self.assertEqual(migration._PAR_DEFAUT, natures.CATEGORIES_PAR_DEFAUT)
        for nom, _ in CAS:
            with self.subTest(nom=nom):
                self.assertEqual(migration.proposer(nom), natures.proposer_nature(nom))


class _Base(APITestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.categorie = ExpenseCategory.objects.create(
            organization=self.org, name='Achats', nature_proposee=natures.ACHAT_MARCHANDISES,
        )
        self.loyer = ExpenseCategory.objects.create(organization=self.org, name='Loyer')
        self.client.force_authenticate(user=self.d['manager'])

    def _entetes(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}


class LaNatureSeTrancheTests(_Base):

    def test_la_liste_expose_la_nature_et_la_proposition(self):
        r = self.client.get(CATEGORIES, **self._entetes())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        lignes = {l['name']: l for l in r.data['results']}
        self.assertEqual(lignes['Achats']['nature'], natures.CHARGE)
        self.assertEqual(lignes['Achats']['nature_display'], 'Charge')
        self.assertEqual(lignes['Achats']['nature_proposee'], natures.ACHAT_MARCHANDISES)

    def test_a_confirmer_ne_rend_que_les_propositions(self):
        r = self.client.get(CATEGORIES, {'a_confirmer': '1'}, **self._entetes())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual([l['name'] for l in r.data['results']], ['Achats'])

    def test_ecrire_la_nature_efface_la_proposition(self):
        r = self.client.patch(
            f'{CATEGORIES}{self.categorie.id}/', {'nature': natures.ACHAT_MARCHANDISES},
            format='json', **self._entetes(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.categorie.refresh_from_db()
        self.assertEqual(self.categorie.nature, natures.ACHAT_MARCHANDISES)
        self.assertIsNone(self.categorie.nature_proposee)

    def test_garder_charge_efface_AUSSI_la_proposition(self):
        """« Garder : Charge » est une réponse : la question ne se repose pas."""
        r = self.client.patch(
            f'{CATEGORIES}{self.categorie.id}/', {'nature': natures.CHARGE},
            format='json', **self._entetes(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.categorie.refresh_from_db()
        self.assertEqual(self.categorie.nature, natures.CHARGE)
        self.assertIsNone(self.categorie.nature_proposee)

    def test_un_renommage_garde_la_proposition(self):
        r = self.client.patch(
            f'{CATEGORIES}{self.categorie.id}/', {'name': 'Achats divers'},
            format='json', **self._entetes(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.categorie.refresh_from_db()
        self.assertEqual(self.categorie.nature_proposee, natures.ACHAT_MARCHANDISES)

    def test_une_nature_inconnue_est_refusee(self):
        r = self.client.patch(
            f'{CATEGORIES}{self.categorie.id}/', {'nature': 'investissement'},
            format='json', **self._entetes(),
        )
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_la_proposition_ne_s_ecrit_pas_par_l_api(self):
        r = self.client.patch(
            f'{CATEGORIES}{self.loyer.id}/', {'nature_proposee': natures.EQUIPEMENT},
            format='json', **self._entetes(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.loyer.refresh_from_db()
        self.assertIsNone(self.loyer.nature_proposee)


class LeJournalTrancheCommeLeBackOfficeTests(_Base):
    """Le terminal envoie `expense_category.update` : même règle que la vue."""

    def _journal(self, payload, op_id):
        r = self.client.post(
            OPERATIONS,
            {'operations': [{
                'operation_id': op_id, 'kind': 'expense_category.update', 'seq': 1,
                'depends_on': [], 'occurred_at': '2026-12-08T09:00:00Z',
                'payload': payload,
            }]},
            format='json', **self._entetes(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        verdict = r.data['results'][0]
        self.assertEqual(verdict['verdict'], 'applied', verdict.get('errors'))

    def test_la_nature_par_le_journal_efface_la_proposition(self):
        self._journal(
            {'id': str(self.categorie.id), 'nature': natures.ACHAT_MARCHANDISES},
            '33333333-3333-4333-8333-333333333331',
        )
        self.categorie.refresh_from_db()
        self.assertEqual(self.categorie.nature, natures.ACHAT_MARCHANDISES)
        self.assertIsNone(self.categorie.nature_proposee)

    def test_un_renommage_par_le_journal_garde_la_proposition(self):
        self._journal(
            {'id': str(self.categorie.id), 'name': 'Achats du mois'},
            '33333333-3333-4333-8333-333333333332',
        )
        self.categorie.refresh_from_db()
        self.assertEqual(self.categorie.name, 'Achats du mois')
        self.assertEqual(self.categorie.nature_proposee, natures.ACHAT_MARCHANDISES)


class LaSuppressionTests(_Base):

    def test_une_categorie_qui_porte_des_sorties_ne_se_supprime_pas(self):
        """
        `CashMovement.expense_category` est en `SET_NULL` : supprimer la
        catégorie ferait quitter ses sorties des charges, en silence, et le
        bénéfice net de tous les mois passés remonterait.
        """
        CashMovement.objects.create(
            organization=self.org, expense_category=self.loyer, direction='out',
            movement_type='other_out', amount=Decimal('10'), currency='CDF',
            exchange_rate=Decimal('1'), reference='MVT-NAT-1', description='Loyer',
            movement_date='2026-12-01T10:00:00Z',
        )
        r = self.client.delete(f'{CATEGORIES}{self.loyer.id}/', **self._entetes())
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['code'], 'categorie_employee')
        self.assertTrue(ExpenseCategory.objects.filter(pk=self.loyer.pk).exists())

    def test_une_categorie_vierge_se_supprime(self):
        r = self.client.delete(f'{CATEGORIES}{self.categorie.id}/', **self._entetes())
        self.assertEqual(r.status_code, status.HTTP_204_NO_CONTENT)


class LeNouvelEtablissementTests(APITestCase):

    def test_il_recoit_les_trois_categories_hors_benefice(self):
        from apps.core.services import OrganizationService

        proprietaire = make_user('nature@vf.test')
        org = OrganizationService.create_organization(proprietaire, 'Boutique Nature', 'boutique')
        par_nature = dict(
            ExpenseCategory.objects.filter(organization=org).exclude(nature=natures.CHARGE)
            .values_list('nature', 'name')
        )
        self.assertEqual(par_nature, {
            natures.ACHAT_MARCHANDISES: 'Achat de marchandises',
            natures.RETRAIT_PROPRIETAIRE: 'Retrait du propriétaire',
            natures.EQUIPEMENT: 'Équipement',
        })
        self.assertTrue(
            ExpenseCategory.objects.filter(organization=org, nature=natures.CHARGE).exists()
        )


class MigrationDesNaturesTests(MigrationDataTestCase):
    """`cashbook/0013` sur de vraies lignes."""

    migrate_from = ('cashbook', '0012_devise_jamais_vide')
    migrate_to = ('cashbook', '0013_nature_des_categories')
    # La migration qui retire la caisse (`sales.0029`) en dépend, de loin.
    defaire_les_dependants = True

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        ExpenseCategory = apps.get_model('cashbook', 'ExpenseCategory')

        self.vierge = Organization.objects.create(name='Vierge', slug='vierge')
        ExpenseCategory.objects.create(organization=self.vierge, name='Loyer')
        ExpenseCategory.objects.create(organization=self.vierge, name='Fournitures')

        # Déjà une catégorie au nom par défaut (casse différente), et une autre
        # dont le nom évoque un retrait : ni l'une ni l'autre ne se double.
        self.equipee = Organization.objects.create(name='Équipée', slug='equipee')
        ExpenseCategory.objects.create(organization=self.equipee, name='achat de marchandises')
        ExpenseCategory.objects.create(organization=self.equipee, name='Prélèvement patron')

    def test_tout_reste_une_charge(self):
        ExpenseCategory = self.apps_apres.get_model('cashbook', 'ExpenseCategory')
        anciennes = ExpenseCategory.objects.filter(
            name__in=['Loyer', 'Fournitures', 'achat de marchandises', 'Prélèvement patron'],
        )
        self.assertEqual(anciennes.count(), 4)
        self.assertEqual(set(anciennes.values_list('nature', flat=True)), {'charge'})

    def test_les_noms_evocateurs_recoivent_une_proposition(self):
        ExpenseCategory = self.apps_apres.get_model('cashbook', 'ExpenseCategory')
        propositions = dict(ExpenseCategory.objects.filter(
            organization_id=self.equipee.id, nature='charge',
        ).values_list('name', 'nature_proposee'))
        self.assertEqual(propositions, {
            'achat de marchandises': 'goods_purchase',
            'Prélèvement patron': 'owner_withdrawal',
        })
        self.assertIsNone(
            ExpenseCategory.objects.get(organization_id=self.vierge.id, name='Fournitures')
            .nature_proposee
        )

    def test_les_trois_categories_sont_creees_sans_doublon(self):
        ExpenseCategory = self.apps_apres.get_model('cashbook', 'ExpenseCategory')
        vierge = dict(ExpenseCategory.objects.filter(
            organization_id=self.vierge.id,
        ).exclude(nature='charge').values_list('nature', 'name'))
        self.assertEqual(vierge, {
            'goods_purchase': 'Achat de marchandises',
            'owner_withdrawal': 'Retrait du propriétaire',
            'equipment': 'Équipement',
        })
        equipee = set(ExpenseCategory.objects.filter(
            organization_id=self.equipee.id,
        ).values_list('name', flat=True))
        self.assertEqual(equipee, {
            'achat de marchandises', 'Prélèvement patron', 'Équipement',
        })
