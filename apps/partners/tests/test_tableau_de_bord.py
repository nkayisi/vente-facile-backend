"""
Les tableaux de bord du parrainage : ce qu'ils comptent, pour qui, et ce qu'ils
ne montrent jamais.

⚠ Les comptes sont faits en rôle BORNÉ quand c'est possible (le support, pas le
super-administrateur) : c'est le rôle qui lit le plus souvent ces écrans.
"""
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import evaluation
from apps.partners.attributions import corriger_par_l_admin
from apps.partners.models import Attribution
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a

User = get_user_model()

ADMIN = '/api/v1/partners/admin/tableau-de-bord/'
ESPACE = '/api/v1/partners/espace/tableau-de-bord/'
INTERDITES = {'rate', 'basis', 'share', 'collected', 'payment_amount', 'owed_to_agents', 'paid_to_agents', 'due_to_agents', 'team'}


def _cles(objet):
    """Toutes les clés d'une réponse, à toute profondeur."""
    if isinstance(objet, dict):
        for k, v in objet.items():
            yield k
            yield from _cles(v)
    elif isinstance(objet, list):
        for x in objet:
            yield from _cles(x)


class _Tableau(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        racine = User.objects.create_user(email=f'racine-{uuid.uuid4().hex[:6]}@tb.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        self.support = User.objects.create_user(email=f'sup-{uuid.uuid4().hex[:6]}@tb.test', password='x')
        PlatformAdminService.grant(self.support, PlatformRole.SUPPORT, granted_by=racine)
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])

    def lire(self, compte, chemin, **params):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client.get(chemin, params)

    def boutique_payante(self, *, partenaire=None, agent=None, montant='100', devise='USD', jours=2, source=None):
        org = self.etablissement(f'Boutique {uuid.uuid4().hex[:4]}')
        rattachement = Attribution.objects.create(
            organization=org, partner=partenaire, agent=agent,
            source=source or Attribution.Source.REGISTRATION, valid_from=il_y_a(jours + 1),
        )
        paiement = self.paiement(montant=montant, devise=devise, paye_le=il_y_a(jours), org=org)
        evaluation.evaluer_paiement(paiement.pk)
        return org, rattachement


class AdminTests(_Tableau):
    def test_le_support_lit_le_tableau_global(self):
        self.boutique_payante(partenaire=self.partenaire)
        r = self.lire(self.support, ADMIN)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['scope'], {'type': 'global'})
        self.assertEqual(r.data['kpis']['shops_registered']['value'], 1)
        self.assertEqual(r.data['kpis']['shops_paying']['value'], 1)
        self.assertEqual(len(r.data['series']['buckets']), 30)
        self.assertIn('leaderboard', r.data)
        self.assertIn('attention', r.data)

    def test_un_compte_ordinaire_est_refuse(self):
        quelquun = User.objects.create_user(email=f'x-{uuid.uuid4().hex[:6]}@tb.test', password='x')
        self.assertEqual(self.lire(quelquun, ADMIN).status_code, 403)

    def test_deux_devises_ne_s_additionnent_jamais(self):
        self.boutique_payante(partenaire=self.partenaire, montant='100', devise='USD')
        self.boutique_payante(partenaire=self.partenaire, montant='280000', devise='CDF')
        r = self.lire(self.support, ADMIN)
        commissions = {x['currency']: x['value'] for x in r.data['money']['commissions']}
        self.assertEqual(set(commissions), {'USD', 'CDF'})
        self.assertEqual(commissions['USD'], '20.00')
        self.assertEqual(commissions['CDF'], '56000.00')
        self.assertEqual(set(r.data['series']['commissions']), {'USD', 'CDF'})
        encaisse = {x['currency']: x['value'] for x in r.data['money']['collected']}
        self.assertEqual(encaisse, {'USD': '100.00', 'CDF': '280000.00'})

    def test_un_rattachement_par_l_administration_n_est_pas_une_inscription(self):
        self.boutique_payante(partenaire=self.partenaire, source=Attribution.Source.ADMIN_ATTACH)
        r = self.lire(self.support, ADMIN)
        self.assertEqual(r.data['kpis']['shops_registered']['value'], 0)
        self.assertEqual(r.data['kpis']['shops_paying']['value'], 1)

    def test_une_correction_des_le_premier_jour_reprend_le_credit(self):
        _, rattachement = self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        corriger_par_l_admin(rattachement, agent=self.direct, motif='mauvais code saisi', par=self.support)
        pour_l_ancien = self.lire(self.support, ADMIN, agent=str(self.agent.pk))
        pour_le_nouveau = self.lire(self.support, ADMIN, agent=str(self.direct.pk))
        self.assertEqual(pour_l_ancien.data['kpis']['shops_registered']['value'], 0)
        self.assertEqual(pour_le_nouveau.data['kpis']['shops_registered']['value'], 1)
        # Et la boutique ne compte qu'une fois au global.
        self.assertEqual(self.lire(self.support, ADMIN).data['kpis']['shops_registered']['value'], 1)

    def test_borne_a_un_partenaire(self):
        self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        self.boutique_payante(agent=self.direct)
        r = self.lire(self.support, ADMIN, partner=str(self.partenaire.pk))
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['scope']['type'], 'partner')
        self.assertEqual(r.data['kpis']['shops_registered']['value'], 1)
        self.assertIn('team', r.data)
        self.assertEqual([a['name'] for a in r.data['team']], [str(self.agent)])
        self.assertNotIn('leaderboard', r.data)

    def test_les_refus_de_parametres(self):
        self.assertEqual(self.lire(self.support, ADMIN, periode='7j').status_code, 400)
        self.assertEqual(
            self.lire(self.support, ADMIN, partner=str(self.partenaire.pk), agent=str(self.agent.pk)).status_code, 400,
        )
        self.assertEqual(self.lire(self.support, ADMIN, partner=str(uuid.uuid4())).status_code, 404)
        self.assertEqual(self.lire(self.support, ADMIN, partner='pas-un-uuid').status_code, 400)

    def test_la_periode_precedente_est_comparee(self):
        self.boutique_payante(partenaire=self.partenaire, jours=40)
        self.boutique_payante(partenaire=self.partenaire, jours=2)
        self.boutique_payante(partenaire=self.partenaire, jours=3)
        r = self.lire(self.support, ADMIN, periode='30j')
        payantes = r.data['kpis']['shops_paying']
        self.assertEqual((payantes['value'], payantes['previous'], payantes['variation']), (2, 1, 100.0))
        r12 = self.lire(self.support, ADMIN, periode='12m')
        self.assertEqual(len(r12.data['series']['buckets']), 12)
        self.assertEqual(r12.data['kpis']['shops_paying']['value'], 3)

    def test_le_classement_nomme_le_partenaire(self):
        self.boutique_payante(partenaire=self.partenaire)
        r = self.lire(self.support, ADMIN)
        self.assertEqual(r.data['leaderboard']['partners'][0]['name'], str(self.partenaire))
        self.assertEqual(r.data['leaderboard']['partners'][0]['shops_paying'], 1)


class EspaceTests(_Tableau):
    def test_le_partenaire_lit_son_accueil(self):
        self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        r = self.lire(self.partenaire.user, ESPACE)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['kpis']['shops_paying']['value'], 1)
        earned = {x['currency']: x['value'] for x in r.data['money']['earned']}
        self.assertEqual(earned, {'USD': '20.00'})
        doit = {x['currency']: x['value'] for x in r.data['money']['owed_to_agents']}
        self.assertEqual(doit, {'USD': '8.00'})
        self.assertEqual(r.data['team'][0]['shops_paying'], 1)
        self.assertIn('contract', r.data)
        self.assertNotIn('collected', r.data['money'])

    def test_l_agent_ne_voit_ni_taux_ni_assiette_ni_encaisse(self):
        self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        r = self.lire(self.agent.user, ESPACE)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(set(r.data), {
            'period', 'kpis', 'money', 'equipment', 'series', 'funnel', 'relances', 'estimate', 'objective', 'prospects',
        })
        self.assertEqual(set(r.data['money']), {'earned', 'earned_by_origin', 'received', 'due_to_me'})
        self.assertEqual(set(r.data['equipment']), {
            'sales_settled', 'sales_settled_count', 'awaiting_payment', 'awaiting_over_7_days', 'units_held',
            'stock_value',
        })
        self.assertEqual({x['currency']: x['value'] for x in r.data['money']['earned']}, {'USD': '8.00'})
        fuites = INTERDITES & set(_cles(r.data))
        self.assertEqual(fuites, set(), fuites)

    def test_l_agent_ne_voit_que_ses_boutiques(self):
        self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        self.boutique_payante(partenaire=self.partenaire)
        r = self.lire(self.agent.user, ESPACE)
        self.assertEqual(r.data['kpis']['shops_registered']['value'], 1)

    def test_une_periode_inconnue_est_refusee(self):
        self.assertEqual(self.lire(self.partenaire.user, ESPACE, periode='1an').status_code, 400)


EVENEMENTS = '/api/v1/partners/espace/evenements/'


class NouvellesSansAssietteTests(_Tableau):
    """Le montant d'un paiement est l'assiette d'une commission : l'agent ne le lit jamais."""

    def _premier_paiement(self, compte):
        r = self.lire(compte, EVENEMENTS)
        self.assertEqual(r.status_code, 200, r.data)
        return next(e for e in r.data['results'] if e['kind'] == 'first_payment')

    def test_l_agent_n_apprend_pas_le_montant_du_paiement(self):
        self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        charge = self._premier_paiement(self.agent.user)['payload']
        self.assertIn('organization', charge)
        self.assertNotIn('amount', charge)
        self.assertNotIn('currency', charge)
        # Et il n'est même pas ÉCRIT pour lui : la lecture n'est qu'un filet.
        from apps.partners.models import PartnerEvent

        ecrite = PartnerEvent.objects.get(recipient=self.agent.user, kind=PartnerEvent.Kind.FIRST_PAYMENT)
        self.assertNotIn('amount', ecrite.payload)

    def test_le_partenaire_le_lit(self):
        self.boutique_payante(partenaire=self.partenaire, agent=self.agent)
        self.assertEqual(self._premier_paiement(self.partenaire.user)['payload']['amount'], '100.00')

    def test_une_nouvelle_ecrite_avant_le_correctif_est_amputee_a_la_lecture(self):
        from apps.partners.models import PartnerEvent

        PartnerEvent.objects.create(
            recipient=self.agent.user, kind=PartnerEvent.Kind.FIRST_PAYMENT, dedup_key='ancienne',
            payload={'organization': 'Ancienne', 'amount': '5.00', 'currency': 'USD'},
        )
        self.assertNotIn('amount', self._premier_paiement(self.agent.user)['payload'])


class ModuleEteintTests(Monde, TestCase):
    def test_eteint_le_tableau_n_existe_pas(self):
        cache.clear()
        racine = User.objects.create_user(email='racine-off@tb.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        client = APIClient()
        client.force_authenticate(user=racine)
        self.assertEqual(client.get(ADMIN).status_code, 404)


class JourDuMarchandTests(_Tableau):
    def test_un_paiement_de_23h30_a_kinshasa_tombe_dans_son_jour(self):
        """Le seau d'un paiement se lit à l'heure de Kinshasa, jamais en UTC."""
        org = self.etablissement('Boutique tardive')
        Attribution.objects.create(
            organization=org, partner=self.partenaire, source=Attribution.Source.REGISTRATION, valid_from=il_y_a(5),
        )
        local = timezone.localtime().replace(hour=23, minute=30, second=0, microsecond=0) - timedelta(days=1)
        paiement = self.paiement(montant='10', paye_le=local, org=org)
        evaluation.evaluer_paiement(paiement.pk)
        r = self.lire(self.support, ADMIN)
        hier = (timezone.localdate() - timedelta(days=1)).isoformat()
        rang = r.data['series']['buckets'].index(hier)
        self.assertEqual(r.data['series']['shops_paying'][rang], 1)
