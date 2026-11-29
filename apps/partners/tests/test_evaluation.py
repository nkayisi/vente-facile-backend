"""
Des paiements confirmés aux commissions : la chaîne d'évaluation.

Ce que la mise en service doit garantir : seul un paiement de l'opérateur
compte ; un paiement s'évalue UNE fois ; le taux est celui en vigueur à l'heure
du paiement ; l'arrondi suit la devise ; un défaut n'arrête pas le balayage, et
L'ARGENT ENCAISSÉ PRIME : rien du module ne fait échouer une confirmation.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.partners import evaluation, services, tasks
from apps.partners.evaluation import mois_de
from apps.partners.journal import Role
from apps.partners.models import Anomaly, CommissionLine, PaymentEvaluation, PartnerEvent
from apps.subscriptions.models import Subscription, SubscriptionPayment
from apps.subscriptions.services import SubscriptionService

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a, jour


class _Base(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        self.construire_le_monde()

    def lignes(self, paiement):
        return list(
            CommissionLine.objects.filter(evaluation__payment=paiement)
            .order_by('debtor_partner_id')
            .values_list('debtor_partner_id', 'creditor_partner_id', 'creditor_agent_id', 'amount', 'kind')
        )


class CandidatsTests(_Base):
    def test_seul_un_paiement_de_l_operateur_compte(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        cas = {
            'saisi_a_la_main': {'reference': 'VIREMENT-42'},
            'sans_facture': {'invoice': None},
            'sans_plan': {'metadata': {}},
            'saisi_comme_virement': {'payment_method': SubscriptionPayment.PaymentMethod.BANK_TRANSFER},
            'saisi_en_manuel': {'payment_method': SubscriptionPayment.PaymentMethod.MANUAL},
            'en_attente': {'status': SubscriptionPayment.Status.PENDING},
            'sans_date': {'paid_at': None},
        }
        for nom, autres in cas.items():
            with self.subTest(cas=nom):
                paiement = self.paiement(**autres) if 'paid_at' not in autres else self.paiement()
                if 'paid_at' in autres:
                    SubscriptionPayment.objects.filter(pk=paiement.pk).update(paid_at=None)
                self.assertIsNone(evaluation.evaluer_paiement(paiement.pk))
                self.assertFalse(PaymentEvaluation.objects.filter(payment=paiement).exists())

    def test_un_etablissement_sans_rattachement_ne_rapporte_rien(self):
        paiement = self.paiement()
        self.assertIsNone(evaluation.evaluer_paiement(paiement.pk))
        self.assertEqual(list(evaluation.candidats()), [])

    def test_un_paiement_d_avant_le_rattachement_ne_compte_pas(self):
        self.rattacher(partenaire=self.partenaire, depuis=il_y_a(5))
        paiement = self.paiement(paye_le=il_y_a(10))
        self.assertIsNone(evaluation.evaluer_paiement(paiement.pk))


class CommissionsTests(_Base):
    def test_l_agent_d_un_partenaire_touche_une_part_de_sa_commission(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        paiement = self.paiement(montant='100')
        evaluation.evaluer_paiement(paiement.pk)
        mois = mois_de(timezone.now())
        self.assertCountEqual(
            CommissionLine.objects.filter(evaluation__payment=paiement).values_list(
                'debtor_partner_id', 'creditor_partner_id', 'creditor_agent_id', 'amount', 'month', 'kind',
            ),
            [
                (None, self.partenaire.pk, None, Decimal('20.00'), mois, 'normal'),
                (self.partenaire.pk, None, self.agent.pk, Decimal('8.00'), mois, 'normal'),
            ],
        )

    def test_le_code_du_partenaire_lui_laisse_tout(self):
        self.rattacher(partenaire=self.partenaire)
        paiement = self.paiement(montant='100')
        evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(
            [(l[1], l[3]) for l in self.lignes(paiement)], [(self.partenaire.pk, Decimal('20.00'))],
        )

    def test_un_agent_direct_touche_un_pourcentage_du_paiement(self):
        self.rattacher(agent=self.direct)
        paiement = self.paiement(montant='100')
        evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(
            [(l[0], l[2], l[3]) for l in self.lignes(paiement)], [(None, self.direct.pk, Decimal('5.00'))],
        )

    def test_l_arrondi_suit_la_devise_et_la_part_se_prend_sur_le_montant_arrondi(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        paiement = self.paiement(montant='12345', devise='CDF')
        evaluation.evaluer_paiement(paiement.pk)
        montants = sorted(l[3] for l in self.lignes(paiement))
        # 20 % de 12 345 = 2 469 ; 40 % de 2 469 = 987,6, arrondi à 988 (CDF : 0 décimale).
        self.assertEqual(montants, [Decimal('988'), Decimal('2469')])

    def test_un_changement_de_taux_ne_vaut_que_pour_les_paiements_suivants(self):
        self.rattacher(partenaire=self.partenaire)
        premier = self.paiement(montant='100', paye_le=il_y_a(2))
        evaluation.evaluer_paiement(premier.pk)
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='30', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        second = self.paiement(montant='100')
        evaluation.evaluer_paiement(second.pk)
        self.assertEqual(self.lignes(premier)[0][3], Decimal('20.00'))
        self.assertEqual(self.lignes(second)[0][3], Decimal('30.00'))

    def test_hors_contrat_le_rattachement_est_note_sans_commission(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=jour(-400), contract_end=jour(-1), par=self.admin,
        )
        self.rattacher(partenaire=self.partenaire)
        paiement = self.paiement()
        resultat = evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(resultat.outcome, PaymentEvaluation.Outcome.OUTSIDE_CONTRACT)
        self.assertEqual(self.lignes(paiement), [])

    def test_un_partenaire_ferme_ne_touche_rien_et_son_agent_non_plus(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        services.fermer_partenaire(self.partenaire, motif='Fraude constatée', par=self.admin)
        paiement = self.paiement()
        resultat = evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(resultat.outcome, PaymentEvaluation.Outcome.PARTNER_INACTIVE)
        self.assertEqual(self.lignes(paiement), [])

    def test_un_agent_desactive_laisse_tout_a_son_partenaire(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        services.desactiver_agent(self.agent, motif='Il est parti', par=self.partenaire.user, role=Role.PARTENAIRE)
        paiement = self.paiement(montant='100')
        evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(
            [(l[1], l[2], l[3]) for l in self.lignes(paiement)], [(self.partenaire.pk, None, Decimal('20.00'))],
        )

    def test_un_paiement_d_un_mois_revolu_est_un_rattrapage_dans_le_mois_courant(self):
        self.rattacher(partenaire=self.partenaire)
        paiement = self.paiement(paye_le=il_y_a(45))
        evaluation.evaluer_paiement(paiement.pk)
        ligne = CommissionLine.objects.get(evaluation__payment=paiement)
        self.assertEqual(ligne.month, mois_de(timezone.now()))
        attendu = 'catch_up' if mois_de(paiement.paid_at) < mois_de(timezone.now()) else 'normal'
        self.assertEqual(ligne.kind, attendu)

    def test_le_premier_paiement_previent_le_reseau_une_seule_fois(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        for _ in range(2):
            evaluation.evaluer_paiement(self.paiement().pk)
        self.assertEqual(
            sorted(PartnerEvent.objects.filter(kind='first_payment').values_list('recipient_id', flat=True)),
            sorted([self.agent.user_id, self.partenaire.user_id]),
        )


class UneSeuleFoisTests(_Base):
    def test_un_paiement_s_evalue_une_fois(self):
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        paiement = self.paiement()
        premiere = evaluation.evaluer_paiement(paiement.pk)
        self.assertEqual(evaluation.evaluer_paiement(paiement.pk), premiere)
        self.assertEqual(PaymentEvaluation.objects.count(), 1)
        self.assertEqual(CommissionLine.objects.count(), 2)
        self.assertEqual(evaluation.balayer()['evalues'], 0)

    def test_le_balayage_retrouve_ce_que_l_annonce_a_perdu(self):
        self.rattacher(partenaire=self.partenaire)
        paiements = [self.paiement() for _ in range(3)]
        self.assertEqual(evaluation.balayer()['evalues'], 3)
        self.assertEqual(
            PaymentEvaluation.objects.filter(payment__in=paiements).count(), 3,
        )

    def test_une_ligne_fautive_ne_condamne_pas_les_autres(self):
        self.rattacher(partenaire=self.partenaire)
        mauvais = self.paiement()
        bon = self.paiement()
        vrai = evaluation.evaluer_paiement

        def capricieux(payment_id, **kw):
            if payment_id == mauvais.pk:
                raise RuntimeError('panne')
            return vrai(payment_id, **kw)

        with patch('apps.partners.evaluation.evaluer_paiement', side_effect=capricieux):
            with self.assertLogs('apps.partners.evaluation', level='ERROR'):
                bilan = evaluation.balayer()
        self.assertEqual((bilan['evalues'], bilan['echecs']), (1, 1))
        self.assertTrue(PaymentEvaluation.objects.filter(payment=bon).exists())
        anomalie = Anomaly.objects.get()
        self.assertEqual(anomalie.kind, Anomaly.Kind.EVALUATION_FAILED)
        self.assertEqual(anomalie.payload['payment_id'], str(mauvais.pk))

    def test_un_paiement_evalue_qui_n_est_plus_encaisse_est_signale(self):
        self.rattacher(partenaire=self.partenaire)
        paiement = self.paiement()
        evaluation.evaluer_paiement(paiement.pk)
        SubscriptionPayment.objects.filter(pk=paiement.pk).update(status=SubscriptionPayment.Status.REFUNDED)
        evaluation.balayer()
        evaluation.balayer()
        self.assertEqual(Anomaly.objects.filter(kind=Anomaly.Kind.PAYMENT_NO_LONGER_COMPLETED).count(), 1)
        # Rien n'est contrepassé d'office : un humain doit regarder.
        self.assertFalse(CommissionLine.objects.filter(kind='reversal').exists())


class ArgentPrimeTests(_Base):
    """La confirmation d'un paiement ne dépend de rien du module."""

    def _attente(self):
        return SubscriptionPayment.objects.create(
            organization=self.org, amount=Decimal('10'), currency='USD',
            payment_method=SubscriptionPayment.PaymentMethod.MOBILE_MONEY,
            status=SubscriptionPayment.Status.PENDING,
            reference=f'vf_sub_{self.org.pk.hex[:20]}',
            metadata={'plan_id': str(self.plan.id), 'billing_cycle': 'monthly', 'checkout_mode': 'new'},
        )

    def test_un_courtier_en_panne_ne_touche_pas_l_activation_et_le_balayage_rattrape(self):
        self.rattacher(partenaire=self.partenaire)
        paiement = self._attente()
        with patch('apps.partners.tasks.evaluer_paiement.delay', side_effect=RuntimeError('courtier')):
            with self.captureOnCommitCallbacks(execute=True):
                SubscriptionService.complete_pending_moko_payment(paiement)
        paiement.refresh_from_db()
        self.assertEqual(paiement.status, SubscriptionPayment.Status.COMPLETED)
        self.assertIsNotNone(paiement.invoice_id)
        self.assertTrue(Subscription.objects.filter(organization=self.org, status='active').exists())
        self.assertFalse(PaymentEvaluation.objects.exists())

        self.assertEqual(evaluation.balayer()['evalues'], 1)
        self.assertEqual(CommissionLine.objects.get().amount, Decimal('2.00'))

    def test_l_annonce_part_apres_le_commit(self):
        self.rattacher(partenaire=self.partenaire)
        paiement = self._attente()
        with patch('apps.partners.tasks.evaluer_paiement.delay') as annonce:
            with self.captureOnCommitCallbacks(execute=False) as rappels:
                SubscriptionService.complete_pending_moko_payment(paiement)
            annonce.assert_not_called()
            for rappel in rappels:
                rappel()
        annonce.assert_called_once_with(str(paiement.pk))


class ModuleEteintTests(Monde, TestCase):
    def test_les_taches_rendent_la_main_sans_une_requete(self):
        with override_settings(PARTNERS_ENABLED=False):
            for tache in (tasks.balayer_paiements, tasks.clore_les_mois, tasks.evenements_du_jour):
                with self.subTest(tache=tache.name), CaptureQueriesContext(connection) as requetes:
                    self.assertIsNone(tache.run())
                self.assertEqual(len(requetes), 0)
            with CaptureQueriesContext(connection) as requetes:
                self.assertIsNone(tasks.evaluer_paiement.run('00000000-0000-0000-0000-000000000000'))
            self.assertEqual(len(requetes), 0)
