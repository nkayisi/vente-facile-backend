"""
Éteint, le module n'existe pas pour le reste de la plateforme.

Ce que la mise en production exige, lot après lot : avec `PARTNERS_ENABLED`
faux, aucun récepteur n'écoute, l'inscription accepte un code sans rien en
faire, et seule `partners/etat/` répond.
"""
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.checks import run_checks
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIRequestFactory, APITestCase
from rest_framework.views import APIView

from apps.core.extensions import (
    etablissement_cree,
    paiement_abonnement_confirme,
    profil_de_connexion,
)
from apps.organizations.models import Organization
from apps.partners.branchement import brancher, debrancher
from apps.partners.permissions import ModuleActif
from apps.subscriptions.models import SubscriptionPayment

from ._aide import AvecParrainage

User = get_user_model()

POINTS = (
    (etablissement_cree, Organization),
    (paiement_abonnement_confirme, SubscriptionPayment),
    (profil_de_connexion, User),
)


class _VueGardee(APIView):
    permission_classes = [ModuleActif]
    authentication_classes = []

    def get(self, request):
        from rest_framework.response import Response

        return Response({'ok': True})


class EteintTests(APITestCase):
    def setUp(self):
        cache.clear()

    def test_aucun_recepteur_n_ecoute(self):
        for signal, expediteur in POINTS:
            with self.subTest(signal=signal):
                self.assertFalse(signal.has_listeners(expediteur))

    def test_etat_repond_eteint(self):
        reponse = self.client.get('/api/v1/partners/etat/')
        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse.json(), {'actif': False, 'saisie_ouverte': False})

    def test_une_vue_gardee_repond_404(self):
        vue = _VueGardee.as_view()
        reponse = vue(APIRequestFactory().get('/'))
        self.assertEqual(reponse.status_code, 404)
        self.assertEqual(reponse.data['detail'].code, 'module_inactif')

    def test_s_inscrire_avec_un_code_marche_et_n_en_fait_rien(self):
        suf = uuid.uuid4().hex[:8]
        reponse = self.client.post('/api/v1/auth/register-with-organization/', {
            'email': f'eteint-{suf}@vf.test',
            'password': 'Boutique@2026x', 'password_confirm': 'Boutique@2026x',
            'first_name': 'Awa', 'last_name': 'Mbuyi',
            'organization_name': f'Boutique {suf}', 'organization_phone': '0990000000',
            'business_type': 'boutique', 'currency': 'CDF', 'country': 'RDC',
            'referral_code': 'K7QM4P',
        }, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertNotIn('espace', reponse.data['user'])


class AllumeTests(AvecParrainage, TestCase):
    def test_les_trois_points_sont_branches(self):
        for signal, expediteur in POINTS:
            with self.subTest(signal=signal):
                self.assertTrue(signal.has_listeners(expediteur))

    def test_etat_repond_allume(self):
        reponse = self.client.get('/api/v1/partners/etat/')
        self.assertEqual(reponse.json()['actif'], True)


class DebrancherEstLExactInverseTests(TestCase):
    def test_brancher_deux_fois_puis_debrancher_ne_laisse_rien(self):
        with override_settings(PARTNERS_ENABLED=True):
            brancher()
            brancher()
            debrancher()
        for signal, expediteur in POINTS:
            with self.subTest(signal=signal):
                self.assertFalse(signal.has_listeners(expediteur))


class SecretDuRappelTests(SimpleTestCase):
    def _erreurs(self):
        return [m.id for m in run_checks() if m.id == 'partners.E001']

    @override_settings(PARTNERS_ENABLED=True, DEBUG=False, MOKO_CALLBACK_SECRET='')
    def test_allume_sans_secret_hors_debug_est_une_erreur(self):
        self.assertEqual(self._erreurs(), ['partners.E001'])

    @override_settings(PARTNERS_ENABLED=True, DEBUG=False, MOKO_CALLBACK_SECRET='s3cret')
    def test_avec_le_secret_rien_a_dire(self):
        self.assertEqual(self._erreurs(), [])

    @override_settings(PARTNERS_ENABLED=False, DEBUG=False, MOKO_CALLBACK_SECRET='')
    def test_eteint_rien_a_dire(self):
        self.assertEqual(self._erreurs(), [])
