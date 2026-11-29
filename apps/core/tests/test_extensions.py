"""
Les points d'accroche ne font JAMAIS perdre un acte à cause d'un module branché.

Trois garanties, chacune éprouvée par un récepteur de test branché le temps
d'un cas (et débranché ensuite, `addCleanup`) :

1. L'INSCRIPTION PRIME : un récepteur défaillant n'empêche pas de s'inscrire ;
   un REFUS voulu (un code inconnu) annule tout, et ne laisse ni compte ni
   établissement. C'est la transaction de `apps/users/inscription.py` qui le
   garantit : avant elle, le compte naissait hors de toute transaction.
2. L'ARGENT PRIME : un récepteur défaillant ne touche pas une confirmation de
   paiement Mobile Money ; l'annonce part après le commit, une seule fois.
3. LA CONNEXION PRIME : un module ajoute des clés au profil, n'en remplace
   aucune, et un récepteur défaillant n'empêche personne d'entrer.
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from rest_framework import serializers
from rest_framework.test import APITestCase

from apps.core.extensions import (
    POINTS_D_EXTENSION,
    contributions,
    diffuser_protege,
    etablissement_cree,
    paiement_abonnement_confirme,
    profil_de_connexion,
)
from apps.organizations.models import Organization
from apps.settings.models import Currency
from apps.subscriptions.models import Plan, Subscription, SubscriptionPayment
from apps.subscriptions.services import SubscriptionService

User = get_user_model()

INSCRIPTION = '/api/v1/auth/register-with-organization/'


def _brancher(test, signal, recepteur, sender):
    uid = f'test-{uuid.uuid4().hex}'
    signal.connect(recepteur, sender=sender, dispatch_uid=uid, weak=False)
    test.addCleanup(signal.disconnect, recepteur, sender=sender, dispatch_uid=uid)


def _corps_inscription(**extra):
    suf = uuid.uuid4().hex[:8]
    corps = {
        'email': f'inscrit-{suf}@vf.test',
        'password': 'Boutique@2026x',
        'password_confirm': 'Boutique@2026x',
        'first_name': 'Awa',
        'last_name': 'Mbuyi',
        'organization_name': f'Boutique {suf}',
        'organization_phone': '0990000000',
        'business_type': 'boutique',
        'currency': 'CDF',
        'country': 'RDC',
    }
    corps.update(extra)
    return corps


class LesTroisPointsTests(TestCase):
    def test_il_y_a_trois_points_et_pas_un_de_plus(self):
        self.assertEqual(
            POINTS_D_EXTENSION,
            (etablissement_cree, paiement_abonnement_confirme, profil_de_connexion),
        )


class DiffuserProtegeTests(TestCase):
    def test_sans_recepteur_rien_n_est_fait(self):
        with self.assertNumQueries(0):
            self.assertEqual(diffuser_protege(etablissement_cree, sender=Organization), [])

    def test_un_refus_voulu_remonte(self):
        def refuser(sender, **kwargs):
            raise serializers.ValidationError({'referral_code': 'Ce code n\'existe pas.'})

        _brancher(self, etablissement_cree, refuser, Organization)
        with self.assertRaises(serializers.ValidationError):
            diffuser_protege(etablissement_cree, sender=Organization)

    def test_une_erreur_de_base_ne_rend_pas_la_transaction_inutilisable(self):
        """⚠ Sans le point de sauvegarde, la requête suivante lèverait
        « current transaction is aborted », et la création échouerait."""

        def casser(sender, **kwargs):
            with connection.cursor() as curseur:
                curseur.execute('SELECT 1 / 0')

        _brancher(self, etablissement_cree, casser, Organization)
        with self.assertLogs('apps.core.extensions', level='ERROR'):
            self.assertEqual(diffuser_protege(etablissement_cree, sender=Organization), [])
        # La transaction du test (celle de l'appelant) reste utilisable.
        self.assertGreaterEqual(User.objects.count(), 0)


class InscriptionPrimeTests(APITestCase):
    def setUp(self):
        # ⚠ La limite des requêtes anonymes vit dans le cache, qui persiste d'un
        # passage à l'autre : sans ce vidage, un test d'inscription peut
        # recevoir 429 pour une raison qui n'est pas la sienne.
        cache.clear()

    def test_les_champs_inconnus_atteignent_le_point_et_jamais_le_mot_de_passe(self):
        recu = {}

        def ecouter(sender, *, organization, user, extension, source, **kwargs):
            recu.update(extension=extension, source=source, org=organization.pk, user=user.pk)

        _brancher(self, etablissement_cree, ecouter, Organization)
        reponse = self.client.post(INSCRIPTION, _corps_inscription(referral_code='K7QM4P'), format='json')

        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertEqual(recu['extension'], {'referral_code': 'K7QM4P'})
        self.assertEqual(recu['source'], 'registration')
        self.assertFalse(any('password' in cle for cle in recu['extension']))

    def test_un_refus_ne_laisse_ni_compte_ni_etablissement(self):
        def refuser(sender, **kwargs):
            raise serializers.ValidationError({'referral_code': "Ce code n'existe pas."})

        _brancher(self, etablissement_cree, refuser, Organization)
        corps = _corps_inscription(referral_code='INCONNU')
        avant = Organization.objects.count()

        reponse = self.client.post(INSCRIPTION, corps, format='json')

        self.assertEqual(reponse.status_code, 400)
        self.assertIn('referral_code', reponse.data)
        self.assertFalse(
            User.objects.filter(email=corps['email']).exists(),
            "Le compte a survécu au refus : l'inscription n'est plus atomique.",
        )
        self.assertEqual(Organization.objects.count(), avant)

    def test_un_recepteur_defaillant_n_empeche_pas_de_s_inscrire(self):
        def casser(sender, **kwargs):
            raise RuntimeError('panne du module branché')

        _brancher(self, etablissement_cree, casser, Organization)
        corps = _corps_inscription(referral_code='K7QM4P')
        with self.assertLogs('apps.core.extensions', level='ERROR'):
            reponse = self.client.post(INSCRIPTION, corps, format='json')

        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertTrue(User.objects.filter(email=corps['email']).exists())

    def test_sans_module_branche_un_code_est_simplement_ignore(self):
        reponse = self.client.post(INSCRIPTION, _corps_inscription(referral_code='K7QM4P'), format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)


class ArgentPrimeTests(TestCase):
    """L'annonce du paiement part APRÈS le commit, et rien ne la fait échouer."""

    def setUp(self):
        suf = uuid.uuid4().hex[:8]
        self.devise = Currency.objects.get(code='USD')
        self.org = Organization.objects.create(name=f'Org {suf}', slug=f'org-{suf}')
        self.plan = Plan.objects.create(
            name='Standard', code=f'std-{suf}', description='',
            price_monthly=Decimal('10'), price_yearly=Decimal('100'),
            currency=self.devise, tier=2,
        )

    def _en_attente(self):
        return SubscriptionPayment.objects.create(
            organization=self.org,
            amount=Decimal('10'),
            currency=self.devise.code,
            payment_method=SubscriptionPayment.PaymentMethod.MOBILE_MONEY,
            status=SubscriptionPayment.Status.PENDING,
            reference=f'vf_sub_{uuid.uuid4().hex[:20]}',
            metadata={'plan_id': str(self.plan.id), 'billing_cycle': 'monthly', 'checkout_mode': 'new'},
        )

    def test_l_annonce_part_apres_le_commit_et_une_seule_fois(self):
        recus = []
        _brancher(
            self, paiement_abonnement_confirme,
            lambda sender, *, payment_id, **kw: recus.append(payment_id),
            SubscriptionPayment,
        )
        paiement = self._en_attente()

        with self.captureOnCommitCallbacks(execute=False) as rappels:
            SubscriptionService.complete_pending_moko_payment(paiement)
        self.assertEqual(recus, [], "L'annonce est partie avant le commit.")
        for rappel in rappels:
            rappel()
        self.assertEqual(recus, [paiement.pk])

        # Une seconde confirmation (`already_done`) n'annonce rien.
        with self.captureOnCommitCallbacks(execute=True):
            SubscriptionService.complete_pending_moko_payment(paiement)
        self.assertEqual(recus, [paiement.pk])

    def test_un_recepteur_defaillant_ne_touche_pas_au_paiement(self):
        def casser(sender, **kwargs):
            raise RuntimeError('panne du module branché')

        _brancher(self, paiement_abonnement_confirme, casser, SubscriptionPayment)
        paiement = self._en_attente()

        with self.assertLogs('apps.core.extensions', level='ERROR'):
            with self.captureOnCommitCallbacks(execute=True):
                SubscriptionService.complete_pending_moko_payment(paiement)

        paiement.refresh_from_db()
        self.assertEqual(paiement.status, SubscriptionPayment.Status.COMPLETED)
        self.assertIsNotNone(paiement.invoice_id)
        self.assertTrue(
            Subscription.objects.filter(
                organization=self.org, status=Subscription.Status.ACTIVE,
            ).exists()
        )


class ConnexionPrimeTests(APITestCase):
    def setUp(self):
        cache.clear()
        suf = uuid.uuid4().hex[:8]
        self.mot_de_passe = 'Connexion@2026x'
        self.compte = User.objects.create_user(
            email=f'connexion-{suf}@vf.test', password=self.mot_de_passe,
            first_name='Jean', last_name='Mukendi',
        )

    def _portes(self):
        corps = {'email': self.compte.email, 'password': self.mot_de_passe}
        return {
            'web': self.client.post('/api/v1/auth/token/', corps, format='json'),
            'terminal': self.client.post('/api/v1/auth/login/', corps, format='json'),
        }

    def test_un_module_ajoute_une_cle_sans_en_remplacer_aucune(self):
        def contribuer(sender, *, user, **kwargs):
            return {'espace': 'parrainage', 'is_staff': True, 'email': 'pirate@vf.test'}

        _brancher(self, profil_de_connexion, contribuer, User)
        with self.assertLogs('apps.core.extensions', level='WARNING'):
            reponses = self._portes()

        for porte, reponse in reponses.items():
            with self.subTest(porte=porte):
                self.assertEqual(reponse.status_code, 200, reponse.data)
                profil = reponse.data['user']
                self.assertEqual(profil['espace'], 'parrainage')
                # ⚠ Le terminal ne porte pas `is_staff` : la clé ne doit pas y
                # être AJOUTÉE non plus (clé réservée), pas seulement préservée.
                self.assertFalse(profil.get('is_staff', False))
                self.assertEqual(profil['email'], self.compte.email)

    def test_un_recepteur_defaillant_n_empeche_personne_d_entrer(self):
        def casser(sender, **kwargs):
            raise RuntimeError('panne du module branché')

        _brancher(self, profil_de_connexion, casser, User)
        with self.assertLogs('apps.core.extensions', level='ERROR'):
            reponses = self._portes()
        for porte, reponse in reponses.items():
            with self.subTest(porte=porte):
                self.assertEqual(reponse.status_code, 200, reponse.data)
                self.assertNotIn('espace', reponse.data['user'])

    def test_contributions_sans_recepteur_ne_coute_rien(self):
        with self.assertNumQueries(0):
            self.assertEqual(contributions(profil_de_connexion, sender=User, deja=set()), {})
