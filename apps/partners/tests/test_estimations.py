"""
L'estimation des gains à venir : la vraie règle rejouée sur un paiement
hypothétique, rien d'écrit, et rien que l'agent ne doive pas voir.
"""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from apps.partners import estimations, services
from apps.partners.journal import Role
from apps.partners.models import Attribution, CommissionLine, PaymentEvaluation
from apps.subscriptions.models import Plan, Subscription
from apps.subscriptions.services import montant_du_cycle

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a, jour


class _Estimation(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()

    def boutique(self, *, agent=None, partenaire='defaut', cycle='monthly', dans=10, statut='active', arret=False):
        org = self.etablissement(f'E {uuid.uuid4().hex[:4]}')
        Attribution.objects.create(
            organization=org, partner=self.partenaire if partenaire == 'defaut' else partenaire, agent=agent,
            source=Attribution.Source.REGISTRATION, valid_from=il_y_a(60),
        )
        maintenant = timezone.now()
        Subscription.objects.create(
            organization=org, plan=self.plan, status=statut, billing_cycle=cycle, currency='USD',
            current_period_start=maintenant - timedelta(days=20), current_period_end=maintenant + timedelta(days=dans),
            cancel_at_period_end=arret,
        )
        return org

    def du_partenaire(self):
        return estimations.pour_le_partenaire(self.partenaire, Attribution.objects.filter(partner=self.partenaire))


class PrixDuCycleTests(TestCase):
    def test_un_trimestre_vaut_trois_mois_pas_un(self):
        plan = Plan(price_monthly=Decimal('10'), price_yearly=Decimal('100'))
        self.assertEqual(montant_du_cycle(plan, 'monthly'), Decimal('10'))
        self.assertEqual(montant_du_cycle(plan, 'quarterly'), Decimal('30'))
        self.assertEqual(montant_du_cycle(plan, 'yearly'), Decimal('100'))


class EstimationTests(_Estimation):
    def test_un_renouvellement_trimestriel_rapporte_sur_trois_mois(self):
        self.boutique(cycle='quarterly')
        e = self.du_partenaire()
        self.assertTrue(e['is_estimate'])
        self.assertEqual(e['renewals'], 1)
        self.assertEqual(e['earned'], [{'currency': 'USD', 'amount': '6.00'}])

    def test_la_part_de_l_agent_est_due_par_le_partenaire(self):
        self.boutique(agent=self.agent)
        e = self.du_partenaire()
        self.assertEqual(e['earned'], [{'currency': 'USD', 'amount': '2.00'}])
        self.assertEqual(e['owed_to_agents'], [{'currency': 'USD', 'amount': '0.80'}])
        a = estimations.pour_l_agent(self.agent, Attribution.objects.filter(agent=self.agent))
        self.assertEqual(a['earned'], [{'currency': 'USD', 'amount': '0.80'}])
        self.assertEqual(set(a), {'is_estimate', 'horizon_days', 'renewals', 'earned'})

    def test_un_contrat_qui_finit_avant_le_renouvellement_ne_rapporte_rien(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=jour(-400), contract_end=jour(5), par=self.admin,
        )
        self.boutique(dans=10)
        e = self.du_partenaire()
        self.assertEqual((e['renewals'], e['earned']), (1, []))

    def test_un_partenaire_ferme_ne_rapporte_rien(self):
        self.boutique()
        services.fermer_partenaire(self.partenaire, motif='Contrôle', par=self.admin)
        self.assertEqual(self.du_partenaire()['earned'], [])

    def test_un_agent_desactive_laisse_toute_la_commission_au_partenaire(self):
        self.boutique(agent=self.agent)
        services.desactiver_agent(self.agent, motif='Contrôle', par=self.partenaire.user, role=Role.PARTENAIRE)
        e = self.du_partenaire()
        self.assertEqual((e['earned'], e['owed_to_agents']), ([{'currency': 'USD', 'amount': '2.00'}], []))

    def test_seuls_les_abonnements_actifs_qui_renouvellent_dans_trente_jours(self):
        self.boutique(statut='trial')
        self.boutique(arret=True)
        self.boutique(dans=45)
        self.boutique(dans=-1)
        self.assertEqual(self.du_partenaire()['renewals'], 0)

    def test_rien_n_est_ecrit(self):
        self.boutique(agent=self.agent)
        self.du_partenaire()
        estimations.pour_l_admin(Attribution.objects.all())
        self.assertEqual((CommissionLine.objects.count(), PaymentEvaluation.objects.count()), (0, 0))

    def test_l_administration_voit_l_encaisse_et_les_commissions(self):
        self.boutique(agent=self.agent, cycle='yearly')
        e = estimations.pour_l_admin(Attribution.objects.all())
        self.assertEqual(e['collected'], [{'currency': 'USD', 'amount': '100.00'}])
        # 20 au partenaire, 8 à l'agent (que le partenaire doit) : deux lignes, chacune comptée.
        self.assertEqual(e['commissions'], [{'currency': 'USD', 'amount': '28.00'}])

    def test_le_prix_se_lit_dans_la_devise_du_plan(self):
        # La boutique tient sa caisse en francs ; son abonnement se paie dans la devise du plan.
        org = self.boutique()
        Subscription.objects.filter(organization=org).update(currency='CDF')
        self.assertEqual(self.du_partenaire()['earned'], [{'currency': 'USD', 'amount': '2.00'}])
