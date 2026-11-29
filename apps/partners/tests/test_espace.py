"""
L'espace du réseau : chacun ne voit que ce qui est à lui, un agent ne voit
jamais un taux, et personne ne voit un montant de vente.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.organizations.models import OrganizationMembership
from apps.partners import evaluation, services
from apps.partners.models import Attribution, FieldAgent, PartnerEvent
from apps.subscriptions.models import Subscription

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a, jour

User = get_user_model()
BASE = '/api/v1/partners/espace'


def _vendeur(**extra):
    corps = {
        'email': 'vendeuse@vf.test', 'first_name': 'Mama', 'last_name': 'Ngalula', 'phone': '0991112233',
        'organization_name': 'Alimentation Ngalula', 'organization_phone': '0991112233',
        'business_type': 'boutique', 'currency': 'CDF', 'country': 'RDC', 'city': 'Kinshasa',
    }
    corps.update(extra)
    return corps


class _Base(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])

    def en(self, compte):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client

    @property
    def jean(self):
        return self.en(self.partenaire.user)

    @property
    def awa(self):
        return self.en(self.agent.user)


class AccesTests(_Base):
    def test_un_marchand_n_entre_pas(self):
        marchand = User.objects.create_user(email='marchand@vf.test', password='x', first_name='M', last_name='C')
        self.assertEqual(self.en(marchand).get(f'{BASE}/moi/').status_code, 403)

    def test_module_eteint_l_espace_n_existe_pas(self):
        with override_settings(PARTNERS_ENABLED=False):
            self.assertEqual(self.jean.get(f'{BASE}/moi/').status_code, 404)

    def test_un_agent_ne_gere_pas_d_agents(self):
        self.assertEqual(self.awa.get(f'{BASE}/agents/').status_code, 403)

    def test_moi_dit_le_role_et_jamais_un_taux_a_l_agent(self):
        moi = self.jean.get(f'{BASE}/moi/').data
        self.assertEqual((moi['role'], moi['contract']['rate']), ('partenaire', '20.00'))
        moi_agent = self.awa.get(f'{BASE}/moi/').data
        self.assertEqual(moi_agent['role'], 'agent')
        self.assertNotIn('contract', moi_agent)
        self.assertEqual(moi_agent['partner']['name'], str(self.partenaire))


class ArgentTests(_Base):
    def setUp(self):
        super().setUp()
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        evaluation.evaluer_paiement(self.paiement(montant='100').pk)

    def test_l_agent_voit_ses_commissions_sans_taux_ni_assiette(self):
        lignes = self.awa.get(f'{BASE}/commissions/').data['results']
        self.assertEqual([l['amount'] for l in lignes], ['8.00'])
        self.assertNotIn('rate', lignes[0])
        self.assertNotIn('basis', lignes[0])
        self.assertNotIn('payment_amount', lignes[0])

    def test_le_partenaire_voit_ce_qu_il_gagne_et_ce_qu_il_doit(self):
        gagne = self.jean.get(f'{BASE}/commissions/').data['results']
        du = self.jean.get(f'{BASE}/commissions/', {'sens': 'du'}).data['results']
        self.assertEqual(([l['amount'] for l in gagne], [l['amount'] for l in du]), (['20.00'], ['8.00']))
        soldes = self.jean.get(f'{BASE}/soldes/').data
        self.assertEqual(soldes['mine'][0]['due'], '20.00')
        self.assertEqual(soldes['owed_to_agents'][0]['balances'][0]['due'], '8.00')

    def test_l_etablissement_se_lit_sans_montant_de_vente(self):
        rangee = self.awa.get(f'{BASE}/etablissements/').data[0]
        self.assertEqual(set(rangee['organization']), {'id', 'name', 'city', 'phone', 'created_at'})
        self.assertEqual(set(rangee['usage']), {'active_days_30', 'last_sale'})
        self.assertEqual(rangee['earned'], [{'currency': 'USD', 'amount': '8.00'}])
        self.assertNotIn('agent', rangee)
        self.assertEqual(self.jean.get(f'{BASE}/etablissements/').data[0]['agent']['id'], str(self.agent.pk))

    def test_le_partenaire_verse_a_son_agent_meme_apres_son_contrat(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=jour(-400), contract_end=jour(-1), par=self.admin,
        )
        corps = {'agent': str(self.agent.pk), 'amount': '8', 'currency': 'USD', 'paid_on': str(jour())}
        reponse = self.jean.post(f'{BASE}/versements/', corps, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertTrue(PartnerEvent.objects.filter(recipient=self.agent.user, kind='payout_received').exists())

    def test_le_partenaire_trie_ses_versements_par_sens(self):
        self.jean.post(
            f'{BASE}/versements/',
            {'agent': str(self.agent.pk), 'amount': '3', 'currency': 'USD', 'paid_on': str(jour())},
            format='json',
        )
        tous = self.jean.get(f'{BASE}/versements/').data['count']
        verses = self.jean.get(f'{BASE}/versements/', {'sens': 'verses'}).data['results']
        recus = self.jean.get(f'{BASE}/versements/', {'sens': 'recus'}).data['count']
        self.assertEqual((tous, len(verses), recus), (1, 1, 0))
        self.assertEqual(verses[0]['creditor']['id'], str(self.agent.pk))


class AgentsTests(_Base):
    def test_le_partenaire_cree_regle_et_desactive_son_agent(self):
        reponse = self.jean.post(f'{BASE}/agents/', {
            'email': 'nouvel.agent@vf.test', 'first_name': 'Ben', 'last_name': 'Tshala',
            'share': '30', 'code': 'BEN2026',
        }, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertTrue(reponse.data['temporary_password'])
        agent = FieldAgent.objects.get(pk=reponse.data['id'])
        self.assertEqual(agent.partner, self.partenaire)
        self.assertEqual(reponse.data['code']['code'], 'BEN2026')

        self.assertEqual(self.jean.post(f'{BASE}/agents/{agent.pk}/part/', {'share': '35'}, format='json').data['share'], '35.00')
        desactive = self.jean.post(f'{BASE}/agents/{agent.pk}/desactiver/', {'reason': 'Ne travaille plus'}, format='json')
        self.assertFalse(desactive.data['is_active'])

    def test_un_partenaire_ne_touche_pas_l_agent_d_un_autre(self):
        autre, _ = services.creer_partenaire(
            par=self.admin, email='autre@vf.test', first_name='Al', last_name='Tre', rate='10',
            contract_start=jour(-1), contract_end=jour(100),
        )
        autre.user.must_change_password = False
        autre.user.save(update_fields=['must_change_password', 'updated_at'])
        self.assertEqual(self.en(autre.user).get(f'{BASE}/agents/{self.agent.pk}/').status_code, 404)


class InscriptionTests(_Base):
    def test_l_agent_inscrit_un_vendeur_rattache_a_son_code_et_ne_garde_aucun_acces(self):
        reponse = self.awa.post(f'{BASE}/inscriptions/', _vendeur(), format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertTrue(reponse.data['attached'])
        vendeuse = User.objects.get(email='vendeuse@vf.test')
        self.assertTrue(vendeuse.must_change_password)
        self.assertTrue(vendeuse.check_password(reponse.data['temporary_password']))
        attribution = Attribution.objects.get(organization_id=reponse.data['organization']['id'])
        self.assertEqual(
            (attribution.agent, attribution.partner, attribution.source),
            (self.agent, self.partenaire, Attribution.Source.AGENT_REGISTRATION),
        )
        self.assertFalse(OrganizationMembership.objects.filter(user=self.agent.user).exists())

    def test_un_seul_telephone_ni_ville_ni_devise_par_defaut(self):
        """Les champs de la page publique : le seul téléphone est celui du
        vendeur (il sert aussi à la boutique), la ville se règle dans les
        paramètres, la devise se choisit."""
        for champ, message in (
            ('currency', "Choisissez la devise de l'établissement."),
            ('phone', 'Le numéro de téléphone est obligatoire.'),
        ):
            corps = _vendeur()
            del corps[champ]
            reponse = self.awa.post(f'{BASE}/inscriptions/', corps, format='json')
            self.assertEqual(reponse.status_code, 400)
            self.assertEqual(str(reponse.data[champ][0]), message)
        self.assertFalse(User.objects.filter(email='vendeuse@vf.test').exists())

        reponse = self.awa.post(f'{BASE}/inscriptions/', _vendeur(organization_phone='0800000000'), format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        vendeuse = User.objects.get(email='vendeuse@vf.test')
        organisation = vendeuse.memberships.get().organization
        self.assertEqual(vendeuse.phone, '0991112233')
        # `organization_phone` n'est plus lu : la boutique prend le numéro du vendeur.
        self.assertEqual((organisation.phone, organisation.city), ('0991112233', ''))

    def test_parrainages_fermes_aucune_inscription_ne_part(self):
        services.modifier_reglages(new_referrals_open=False, par=self.admin)
        reponse = self.awa.post(f'{BASE}/inscriptions/', _vendeur(), format='json')
        self.assertEqual((reponse.status_code, reponse.data['code']), (403, 'saisie_fermee'))
        self.assertFalse(User.objects.filter(email='vendeuse@vf.test').exists())

    def test_apres_le_contrat_l_espace_est_en_lecture_seule(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=jour(-400), contract_end=jour(-1), par=self.admin,
        )
        reponse = self.awa.post(f'{BASE}/inscriptions/', _vendeur(), format='json')
        self.assertEqual((reponse.status_code, reponse.data['code']), (403, 'contrat_termine'))
        self.assertTrue(self.awa.get(f'{BASE}/moi/').data['read_only'])
        self.assertEqual(self.awa.get(f'{BASE}/etablissements/').status_code, 200)


class CodeEtEvenementsTests(_Base):
    def test_disponibilite_et_changement_de_son_code(self):
        self.assertFalse(self.awa.get(f'{BASE}/codes/disponibilite/', {'code': 'ab'}).data['disponible'])
        self.assertTrue(self.awa.get(f'{BASE}/codes/disponibilite/', {'code': 'AWA-NORD'}).data['disponible'])
        reponse = self.awa.post(f'{BASE}/code/', {'code': 'AWA-NORD'}, format='json')
        self.assertEqual(reponse.data['code']['code'], 'AWANORD')
        self.assertFalse(self.jean.get(f'{BASE}/codes/disponibilite/', {'code': 'awanord'}).data['disponible'])

    def test_les_evenements_se_lisent_et_se_marquent_lus(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        Subscription.objects.create(
            organization=self.org, plan=self.plan, status=Subscription.Status.TRIAL,
            current_period_start=il_y_a(10), current_period_end=il_y_a(-2), trial_end=il_y_a(-2),
        )
        from apps.partners.evenements import essais_qui_expirent

        essais_qui_expirent()
        self.assertEqual(self.awa.get(f'{BASE}/moi/').data['unread_events'], 1)
        self.assertEqual(self.awa.post(f'{BASE}/evenements/lire/', {}, format='json').data['read'], 1)
        self.assertEqual(self.awa.get(f'{BASE}/moi/').data['unread_events'], 0)
