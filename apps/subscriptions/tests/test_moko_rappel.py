"""
Le rappel de Moko (`moko/callback/`), tel qu'il se comporte AUJOURD'HUI.

┌──────────────────────────────────────────────────────────────────────────────┐
│ TESTS DE CARACTÉRISATION : ILS DÉCRIVENT, ILS NE JUGENT PAS.                │
│                                                                              │
│ Aucun test n'éprouvait ce rappel : `initiate` et `status` l'étaient, lui     │
│ non. Or le contrôle du jeton, la lecture du corps et les garde-fous sur la   │
│ référence et le montant vont être PARTAGÉS avec le paiement du matériel du   │
│ parrainage. Ces tests fixent le comportement avant le déplacement : un       │
│ déplacement qui change une réponse fait tomber l'un d'eux.                   │
└──────────────────────────────────────────────────────────────────────────────┘
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.organizations.models import Organization
from apps.settings.models import Currency
from apps.subscriptions.models import Plan, Subscription, SubscriptionPayment

User = get_user_model()

RAPPEL = '/api/v1/subscriptions/moko/callback/'
SECRET = 'secret-de-rappel'


class _Base(APITestCase):
    def setUp(self):
        cache.clear()  # la limite de débit vit dans le cache, Redis en test
        suf = uuid.uuid4().hex[:8]
        self.devise = Currency.objects.filter(code='USD').first() or (
            Currency.objects.create(code='USD', name='US Dollar', symbol='$')
        )
        self.org = Organization.objects.create(name=f'Org {suf}', slug=f'org-{suf}')
        self.plan = Plan.objects.create(
            name='Standard', code=f'std-{suf}', description='',
            price_monthly=Decimal('10'), price_yearly=Decimal('100'),
            currency=self.devise, tier=2, is_active=True,
        )

    def paiement(self, **extra):
        valeurs = {
            'organization': self.org,
            'amount': Decimal('10'),
            'currency': 'USD',
            'payment_method': SubscriptionPayment.PaymentMethod.MOBILE_MONEY,
            'status': SubscriptionPayment.Status.PENDING,
            'reference': f'vf_sub_{uuid.uuid4().hex[:20]}',
            'metadata': {
                'plan_id': str(self.plan.id),
                'billing_cycle': Plan.BillingCycle.MONTHLY,
                'checkout_mode': 'new',
            },
        }
        valeurs.update(extra)
        return SubscriptionPayment.objects.create(**valeurs)

    def rappel(self, corps, *, url=RAPPEL, **entetes):
        return self.client.post(url, corps, format='json', **entetes)

    @staticmethod
    def corps(paiement, statut='Successful', **payment):
        contenu = {'reference': paiement.reference, 'status': statut}
        contenu.update(payment)
        return {'payment': contenu}


@override_settings(MOKO_CALLBACK_SECRET=SECRET)
class JetonTests(_Base):
    """Le jeton : en-tête Bearer, puis X-Webhook-Token, puis `?token=`."""

    def test_le_jeton_en_bearer_est_accepte(self):
        p = self.paiement()
        r = self.rappel(self.corps(p), HTTP_AUTHORIZATION=f'Bearer {SECRET}')
        self.assertEqual(r.status_code, 200, r.data)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.COMPLETED)

    def test_le_jeton_en_x_webhook_token_est_accepte(self):
        p = self.paiement()
        r = self.rappel(self.corps(p), HTTP_X_WEBHOOK_TOKEN=SECRET)
        self.assertEqual(r.status_code, 200, r.data)

    def test_le_jeton_en_parametre_d_adresse_est_accepte(self):
        p = self.paiement()
        r = self.rappel(self.corps(p), url=f'{RAPPEL}?token={SECRET}')
        self.assertEqual(r.status_code, 200, r.data)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.COMPLETED)

    def test_un_mauvais_jeton_rend_403_et_ne_touche_a_rien(self):
        p = self.paiement()
        r = self.rappel(self.corps(p), HTTP_AUTHORIZATION='Bearer autre-chose')
        self.assertEqual(r.status_code, 403)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.PENDING)

    def test_aucun_jeton_rend_403(self):
        p = self.paiement()
        r = self.rappel(self.corps(p))
        self.assertEqual(r.status_code, 403)

    def test_le_bearer_vide_retombe_sur_l_en_tete_suivant(self):
        p = self.paiement()
        r = self.rappel(self.corps(p), HTTP_AUTHORIZATION='Bearer ', HTTP_X_WEBHOOK_TOKEN=SECRET)
        self.assertEqual(r.status_code, 200, r.data)


@override_settings(MOKO_CALLBACK_SECRET='')
class SansSecretTests(_Base):
    def test_sans_secret_configure_le_rappel_passe_sans_jeton(self):
        p = self.paiement()
        r = self.rappel(self.corps(p))
        self.assertEqual(r.status_code, 200, r.data)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.COMPLETED)


@override_settings(MOKO_CALLBACK_SECRET='')
class CorpsTests(_Base):
    """Ce que le rappel fait du corps, une fois le jeton accepté."""

    def test_un_corps_qui_n_est_pas_un_objet_rend_400(self):
        r = self.client.post(RAPPEL, '[1, 2]', content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_sans_reference_le_rappel_est_ignore(self):
        r = self.rappel({'payment': {'status': 'Successful'}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['reason'], 'no reference')

    def test_une_reference_hors_convention_est_ignoree(self):
        p = self.paiement(reference='autre_ref_123')
        r = self.rappel(self.corps(p))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['reason'], 'unexpected reference')
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.PENDING)

    def test_une_reference_vf_mat_est_ignoree(self):
        """Le paiement du matériel du parrainage n'est pas un abonnement."""
        r = self.rappel({'payment': {'reference': 'vf_mat_0123456789abcdef0123', 'status': 'Successful'}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['reason'], 'unexpected reference')

    def test_une_reference_inconnue_rend_200(self):
        r = self.rappel({'payment': {'reference': 'vf_sub_inconnue', 'status': 'Successful'}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, {'status': 'ok'})

    def test_un_montant_different_rend_400_et_ne_touche_a_rien(self):
        p = self.paiement()
        r = self.rappel(self.corps(p, amount='9.50'))
        self.assertEqual(r.status_code, 400)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.PENDING)

    def test_un_montant_a_un_centime_pres_est_accepte(self):
        p = self.paiement()
        r = self.rappel(self.corps(p, amount='10.01'))
        self.assertEqual(r.status_code, 200, r.data)

    def test_un_montant_illisible_rend_400(self):
        p = self.paiement()
        r = self.rappel(self.corps(p, amount='dix'))
        self.assertEqual(r.status_code, 400)

    def test_un_montant_nan_rend_400_et_non_500(self):
        p = self.paiement()
        r = self.rappel(self.corps(p, amount='NaN'))
        self.assertEqual(r.status_code, 400)

    def test_le_format_ancien_est_lu(self):
        p = self.paiement()
        r = self.rappel({'Reference': p.reference, 'Trans_Status': 'Successful'})
        self.assertEqual(r.status_code, 200, r.data)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.COMPLETED)

    def test_un_echec_marque_le_paiement_echoue(self):
        p = self.paiement()
        r = self.rappel(self.corps(p, statut='Failed'))
        self.assertEqual(r.status_code, 200)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.FAILED)

    def test_sans_statut_le_paiement_reste_en_attente(self):
        p = self.paiement()
        r = self.rappel({'payment': {'reference': p.reference}})
        self.assertEqual(r.status_code, 200)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.PENDING)

    def test_un_paiement_deja_encaisse_n_est_pas_retraite(self):
        p = self.paiement()
        self.rappel(self.corps(p))
        self.assertEqual(Subscription.objects.filter(organization=self.org).count(), 1)
        r = self.rappel(self.corps(p))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Subscription.objects.filter(organization=self.org).count(), 1)

    def test_un_echec_que_moko_annonce_encaisse_est_repare(self):
        p = self.paiement(status=SubscriptionPayment.Status.FAILED)
        r = self.rappel(self.corps(p))
        self.assertEqual(r.status_code, 200, r.data)
        p.refresh_from_db()
        self.assertEqual(p.status, SubscriptionPayment.Status.COMPLETED)
