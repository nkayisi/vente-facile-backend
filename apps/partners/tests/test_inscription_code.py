"""
Le code de parrainage, de la saisie au rattachement.

Ce que la mise en service doit garantir : un code accepté rattache
l'établissement et se fige ; un code refusé annule toute l'inscription (ni
compte, ni établissement) ; un défaut imprévu laisse s'inscrire ; un compte du
réseau ne tient pas de boutique ; la connexion aiguille vers l'espace.
"""
import uuid
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APITestCase

from apps.organizations.models import Organization
from apps.partners import services
from apps.partners.journal import Role
from apps.partners.limites import VerificationDeCode
from apps.partners.models import (
    Anomaly,
    Attribution,
    PartnerEvent,
    PartnersSettings,
    ReferralCode,
)

from ._aide import AvecParrainage

User = get_user_model()
INSCRIPTION = '/api/v1/auth/register-with-organization/'


def _corps(**extra):
    suf = uuid.uuid4().hex[:8]
    corps = {
        'email': f'vendeur-{suf}@vf.test',
        'password': 'Boutique@2026x', 'password_confirm': 'Boutique@2026x',
        'first_name': 'Awa', 'last_name': 'Mbuyi',
        'organization_name': f'Boutique {suf}', 'organization_phone': '0990000000',
        'business_type': 'boutique', 'currency': 'CDF', 'country': 'RDC',
    }
    corps.update(extra)
    return corps


class _Reseau(AvecParrainage, APITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.admin = User.objects.create_user(email='admin@pa.test', password='x', first_name='Ad', last_name='Min')
        self.partenaire, self.mot_partenaire = services.creer_partenaire(
            par=self.admin, email='jean@vf.test', first_name='Jean', last_name='Mukendi',
            rate='20', contract_start=date(2026, 1, 1), contract_end=date(2026, 12, 31), code='JEAN2026',
        )
        self.agent, self.mot_agent = services.creer_agent(
            partenaire=self.partenaire, par=self.partenaire.user, role=Role.PARTENAIRE,
            email='awa@vf.test', first_name='Awa', last_name='Kalala', rate='40', code='AWA2026',
        )
        self.direct, _ = services.creer_agent(
            partenaire=None, par=self.admin, role=Role.ADMIN, email='direct@vf.test',
            first_name='Paul', last_name='Ilunga', rate='5',
            contract_start=date(2026, 1, 1), contract_end=date(2026, 12, 31), code='PAUL2026',
        )

    def inscrire(self, **extra):
        return self.client.post(INSCRIPTION, _corps(**extra), format='json')


class RattachementTests(_Reseau):
    def test_le_code_d_un_agent_rattache_l_agent_et_son_partenaire(self):
        reponse = self.inscrire(referral_code='awa-2026')
        self.assertEqual(reponse.status_code, 201, reponse.data)

        attribution = Attribution.objects.get(organization_id=reponse.data['organization']['id'])
        self.assertEqual((attribution.agent, attribution.partner), (self.agent, self.partenaire))
        self.assertEqual(attribution.source, Attribution.Source.REGISTRATION)
        self.assertIsNotNone(ReferralCode.objects.get(code='AWA2026').first_used_at)
        # L'agent ET son partenaire sont prévenus, dans leur espace.
        destinataires = set(
            PartnerEvent.objects.filter(kind='shop_registered').values_list('recipient__email', flat=True)
        )
        self.assertEqual(destinataires, {'awa@vf.test', 'jean@vf.test'})

    def test_le_code_du_partenaire_ne_rattache_que_lui(self):
        reponse = self.inscrire(referral_code='JEAN2026')
        attribution = Attribution.objects.get(organization_id=reponse.data['organization']['id'])
        self.assertEqual((attribution.partner, attribution.agent), (self.partenaire, None))

    def test_le_code_d_un_agent_direct(self):
        reponse = self.inscrire(referral_code='PAUL2026')
        attribution = Attribution.objects.get(organization_id=reponse.data['organization']['id'])
        self.assertEqual((attribution.partner, attribution.agent), (None, self.direct))

    def test_un_code_qui_a_servi_garde_sa_premiere_date(self):
        self.inscrire(referral_code='AWA2026')
        premiere = ReferralCode.objects.get(code='AWA2026').first_used_at
        self.inscrire(referral_code='AWA2026')
        self.assertEqual(ReferralCode.objects.get(code='AWA2026').first_used_at, premiere)
        self.assertEqual(Attribution.objects.filter(agent=self.agent).count(), 2)

    def test_sans_code_aucun_rattachement(self):
        reponse = self.inscrire()
        self.assertEqual(reponse.status_code, 201)
        self.assertFalse(Attribution.objects.exists())

    def test_un_contrat_echu_n_empeche_pas_le_rattachement(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=date(2025, 1, 1),
            contract_end=date(2025, 12, 31), par=self.admin,
        )
        reponse = self.inscrire(referral_code='JEAN2026')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertTrue(Attribution.objects.filter(partner=self.partenaire).exists())


class RefusTests(_Reseau):
    def _refuse(self, code, motif_attendu):
        corps = _corps(referral_code=code)
        avant = Organization.objects.count()
        reponse = self.client.post(INSCRIPTION, corps, format='json')
        self.assertEqual(reponse.status_code, 400, reponse.data)
        self.assertIn('referral_code', reponse.data)
        self.assertIn(motif_attendu, str(reponse.data['referral_code']))
        self.assertFalse(User.objects.filter(email=corps['email']).exists(), 'Un compte a survécu au refus.')
        self.assertEqual(Organization.objects.count(), avant)

    def test_un_code_inconnu(self):
        self._refuse('ZZZZ99', "n'existe pas")

    def test_un_agent_desactive(self):
        services.desactiver_agent(self.agent, motif='Il est parti', par=self.partenaire.user, role=Role.PARTENAIRE)
        self._refuse('AWA2026', "n'est plus accepté")

    def test_un_partenaire_ferme_refuse_aussi_les_codes_de_ses_agents(self):
        services.fermer_partenaire(self.partenaire, motif='Fraude constatée', par=self.admin)
        self._refuse('JEAN2026', "n'est plus accepté")
        self._refuse('AWA2026', "n'est plus accepté")

    def test_un_code_remplace_avant_usage(self):
        services.poser_code(agent=self.agent, saisie='AWANOUVEAU', par=self.admin, role=Role.ADMIN)
        self._refuse('AWA2026', "n'est plus accepté")


class SaisieFermeeTests(_Reseau):
    def test_saisie_fermee_le_code_est_ignore_sans_bloquer(self):
        services.modifier_reglages(new_referrals_open=False, par=self.admin)
        reponse = self.inscrire(referral_code='ZZZZ99')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertFalse(Attribution.objects.exists())


class DefautImprevuTests(_Reseau):
    def test_un_defaut_laisse_s_inscrire_et_laisse_une_anomalie(self):
        with patch('apps.partners.attributions._ecrire', side_effect=RuntimeError('panne')):
            with self.assertLogs('apps.partners.attributions', level='ERROR'):
                reponse = self.inscrire(referral_code='AWA2026')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertFalse(Attribution.objects.exists())
        anomalie = Anomaly.objects.get()
        self.assertEqual(anomalie.kind, Anomaly.Kind.ATTRIBUTION_FAILED)
        self.assertEqual(anomalie.payload['code'], 'AWA2026')


class CompteDuReseauTests(_Reseau):
    def test_un_compte_du_reseau_ne_cree_pas_d_etablissement(self):
        # Le mot de passe provisoire déjà changé : sinon le serveur refuserait
        # tout (403 `password_change_required`), pour une autre raison.
        compte = self.agent.user
        compte.must_change_password = False
        compte.save(update_fields=['must_change_password', 'updated_at'])
        self.client.force_authenticate(user=compte)
        reponse = self.client.post('/api/v1/organizations/', {
            'name': 'Boutique de l agent', 'business_type': 'boutique', 'phone': '0990000000',
            'currency': 'CDF',
        }, format='json')
        self.assertEqual(reponse.status_code, 400, reponse.data)
        self.assertFalse(Organization.objects.filter(name='Boutique de l agent').exists())


class VerificationTests(_Reseau):
    URL = '/api/v1/partners/codes/{}/verifier/'

    def test_un_code_accepte_montre_le_prenom_et_l_initiale(self):
        reponse = self.client.get(self.URL.format('awa 2026'))
        self.assertEqual(reponse.json(), {'valide': True, 'titulaire': 'Awa K.'})

    def test_un_code_inconnu_est_une_reponse_et_non_une_erreur(self):
        reponse = self.client.get(self.URL.format('ZZZZ99'))
        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse.json()['motif'], 'code_inconnu')

    def test_la_verification_dit_la_saisie_fermee(self):
        services.modifier_reglages(new_referrals_open=False, par=self.admin)
        self.assertEqual(self.client.get(self.URL.format('AWA2026')).json()['motif'], 'saisie_fermee')

    def test_la_verification_est_limitee(self):
        with patch.object(VerificationDeCode, 'rate', '3/min'):
            statuts = [self.client.get(self.URL.format('ZZZZ99')).status_code for _ in range(4)]
        self.assertEqual(statuts, [200, 200, 200, 429])


class ConnexionTests(_Reseau):
    def test_partenaire_et_agent_sont_aiguilles_par_les_deux_portes(self):
        for email, mot, role in (
            ('jean@vf.test', self.mot_partenaire, 'partenaire'),
            ('awa@vf.test', self.mot_agent, 'agent'),
        ):
            for porte in ('/api/v1/auth/token/', '/api/v1/auth/login/'):
                with self.subTest(email=email, porte=porte):
                    cache.clear()
                    reponse = self.client.post(porte, {'email': email, 'password': mot}, format='json')
                    self.assertEqual(reponse.status_code, 200, reponse.data)
                    self.assertEqual(reponse.data['user']['espace'], 'parrainage')
                    self.assertEqual(reponse.data['user']['espace_role'], role)

    def test_un_marchand_n_a_pas_d_espace(self):
        corps = _corps()
        self.client.post(INSCRIPTION, corps, format='json')
        reponse = self.client.post('/api/v1/auth/token/', {'email': corps['email'], 'password': corps['password']}, format='json')
        self.assertNotIn('espace', reponse.data['user'])

    def test_reglages_crees_a_la_premiere_lecture(self):
        self.assertTrue(PartnersSettings.courants().new_referrals_open)
