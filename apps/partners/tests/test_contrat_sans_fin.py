"""
Un contrat à DURÉE INDÉTERMINÉE : un partenaire ou un agent direct sans date de fin.

Ce qui doit tenir : il se crée et se modifie par l'administration ; il n'est
jamais « échu », donc l'espace du partenaire ET de ses agents n'est jamais en
lecture seule ; chaque paiement y rapporte ; la liste de l'administration le
range parmi les contrats en cours, et le tri le tient pour le plus lointain.

Rôles BORNÉS : le super-administrateur écrit, le partenaire et son agent lisent
leur propre espace.
"""
from datetime import date

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from apps.partners import evaluation, services
from apps.partners.journal import Role
from apps.partners.models import CommissionLine, JournalEntry, PartnerTerms

from ._aide import AvecParrainage
from ._monde import Monde, jour
from .test_admin_comptes import BASE, _Base, _corps_partenaire

ESPACE = '/api/v1/partners/espace'


class CreationSansFinTests(_Base):
    def test_un_partenaire_se_cree_sans_date_de_fin(self):
        donnees = self.creer_partenaire(contract_end=None).data
        self.assertIsNone(donnees['contract_end'])
        self.assertFalse(donnees['contract_ended'])
        conditions = PartnerTerms.objects.get(partner_id=donnees['id'])
        self.assertIsNone(conditions.contract_end)
        # Le journal garde une fin absente, pas une date inventée.
        creation = JournalEntry.objects.filter(action='partner_create').latest('created_at')
        self.assertIsNone(creation.after['contract_end'])

    def test_une_fin_vide_se_lit_comme_sans_fin(self):
        """⚠ Un formulaire envoie « » pour un champ vide : DRF le refuserait sinon."""
        donnees = self.creer_partenaire(contract_end='').data
        self.assertIsNone(donnees['contract_end'])

    def test_la_fiche_et_la_liste_se_lisent_sans_fin(self):
        donnees = self.creer_partenaire(contract_end=None).data
        fiche = self.en(self.support).get(f"{BASE}/partenaires/{donnees['id']}/")
        self.assertEqual(fiche.status_code, 200)
        self.assertEqual((fiche.data['contract_end'], fiche.data['contract_ended']), (None, False))
        self.assertEqual(self.en(self.support).get(f'{BASE}/partenaires/').status_code, 200)

    def test_le_debut_reste_obligatoire(self):
        corps = _corps_partenaire(contract_end=None)
        corps.pop('contract_start')
        reponse = self.en(self.super_admin).post(f'{BASE}/partenaires/', corps, format='json')
        self.assertEqual(reponse.status_code, 400)
        self.assertIn('contract_start', reponse.data)

    def test_les_conditions_passent_sans_fin_puis_retrouvent_une_fin(self):
        donnees = self.creer_partenaire().data
        url = f"{BASE}/partenaires/{donnees['id']}/conditions/"
        ouvert = self.en(self.super_admin).post(url, {
            'rate': '20', 'contract_start': '2026-01-01', 'contract_end': None, 'reason': 'Contrat ouvert',
        }, format='json')
        self.assertEqual(ouvert.status_code, 200, ouvert.data)
        self.assertIsNone(ouvert.data['contract_end'])
        date_posee = self.en(self.super_admin).post(url, {
            'rate': '20', 'contract_start': '2026-01-01', 'contract_end': '2028-12-31',
        }, format='json')
        self.assertEqual(date_posee.data['contract_end'], '2028-12-31')
        self.assertEqual(PartnerTerms.objects.filter(partner_id=donnees['id']).count(), 3)

    def test_un_agent_direct_se_cree_sans_date_de_fin(self):
        reponse = self.en(self.super_admin).post(f'{BASE}/agents/', {
            'email': 'direct@vf.test', 'first_name': 'Di', 'last_name': 'Rect', 'rate': '5',
            'contract_start': '2026-01-01', 'contract_end': '',
        }, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertIsNone(reponse.data['terms'][0]['contract_end'])


class ListeTests(_Base):
    def setUp(self):
        super().setUp()
        self.ouvert = self.creer_partenaire(email='ouvert@vf.test', contract_end=None).data['id']
        self.bientot = self.creer_partenaire(
            email='bientot@vf.test', contract_start='2025-01-01',
            contract_end=jour(10).isoformat(),
        ).data['id']
        self.echu = self.creer_partenaire(
            email='echu@vf.test', contract_start='2025-01-01', contract_end='2025-06-30',
        ).data['id']

    def ids(self, **params):
        reponse = self.en(self.support).get(f'{BASE}/partenaires/', params)
        self.assertEqual(reponse.status_code, 200)
        return [p['id'] for p in reponse.data['results']]

    def test_un_contrat_sans_fin_est_en_cours(self):
        self.assertCountEqual(self.ids(contrat='actif'), [self.ouvert, self.bientot])

    def test_le_filtre_sans_fin(self):
        self.assertEqual(self.ids(contrat='sans_fin'), [self.ouvert])

    def test_ni_echu_ni_bientot_fini(self):
        self.assertEqual(self.ids(contrat='echu'), [self.echu])
        self.assertEqual(self.ids(contrat='bientot'), [self.bientot])

    def test_le_tri_le_tient_pour_le_plus_lointain(self):
        self.assertEqual(self.ids(tri='fin_contrat'), [self.echu, self.bientot, self.ouvert])
        self.assertEqual(self.ids(tri='-fin_contrat'), [self.ouvert, self.bientot, self.echu])


class EspaceSansFinTests(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=jour(-400), contract_end=None, par=self.admin,
        )

    def en(self, compte):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client

    def test_ni_le_partenaire_ni_son_agent_ne_sont_en_lecture_seule(self):
        for compte in (self.partenaire.user, self.agent.user):
            with self.subTest(compte=compte.email):
                moi = self.en(compte).get(f'{ESPACE}/moi/')
                self.assertEqual(moi.status_code, 200)
                self.assertFalse(moi.data['read_only'])
        self.assertIsNone(self.en(self.partenaire.user).get(f'{ESPACE}/moi/').data['contract']['end'])

    def test_l_agent_ecrit_dans_son_espace(self):
        reponse = self.en(self.agent.user).post(f'{ESPACE}/prospects/', {'shop_name': 'Boutique Ouverte'}, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)

    def test_le_contrat_sans_fin_n_est_jamais_echu(self):
        self.assertFalse(services.contrat_termine(self.partenaire, jour=date(2099, 12, 31)))

    def test_un_paiement_y_rapporte_une_commission(self):
        self.rattacher(partenaire=self.partenaire)
        paiement = self.paiement(montant='100')
        evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(
            list(CommissionLine.objects.filter(evaluation__payment=paiement).values_list('amount', flat=True)),
            [20],
        )

    def test_la_carte_des_contrats_qui_finissent_ne_le_cite_pas(self):
        from apps.partners.pilotage import contrats_qui_finissent

        self.assertNotIn(str(self.partenaire.pk), [c['id'] for c in contrats_qui_finissent(jour(0), jours=10_000)])

    def test_un_agent_direct_sans_fin_n_est_pas_en_lecture_seule(self):
        services.nouvelles_conditions_agent(
            self.direct, rate='5', contract_start=jour(-400), contract_end=None, par=self.admin, role=Role.ADMIN,
        )
        self.assertFalse(self.en(self.direct.user).get(f'{ESPACE}/moi/').data['read_only'])
