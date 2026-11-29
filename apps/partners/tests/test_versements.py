"""
Versements et relevés : on solde une dette nommée, jamais au-delà, et un mois
clos ne change jamais.
"""
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.partners import evaluation, services, versements
from apps.partners.evaluation import mois_de
from apps.partners.evenements import essais_qui_expirent
from apps.partners.journal import Role
from apps.partners.models import CommissionLine, MonthlyStatement, PartnerEvent, Payout
from apps.partners.refus import Refus
from apps.subscriptions.models import Subscription

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a


class _Base(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        self.construire_le_monde()
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        evaluation.evaluer_paiement(self.paiement(montant='100').pk)  # partenaire 20, agent 8

    def verser(self, **kw):
        kw.setdefault('devise', 'USD')
        kw.setdefault('paye_le', timezone.localdate())
        kw.setdefault('par', self.admin)
        kw.setdefault('role', Role.ADMIN)
        return versements.enregistrer_versement(**kw)

    def refus(self, code, **kw):
        with self.assertRaises(Refus) as ctx:
            self.verser(**kw)
        self.assertEqual(ctx.exception.payload['code'], code, ctx.exception.payload)
        return ctx.exception.payload


class VersementTests(_Base):
    def test_on_verse_jusqu_au_reste_du_et_pas_au_dela(self):
        self.verser(partenaire=self.partenaire, montant='12,50')
        corps = self.refus('versement_superieur_au_du', partenaire=self.partenaire, montant='8')
        self.assertEqual(corps['reste'], '7.50')
        self.verser(partenaire=self.partenaire, montant='7.50')
        self.assertEqual(
            versements.du_par(partenaire=self.partenaire, debiteur=None, devise='USD'), Decimal('0'),
        )

    def test_l_agent_d_un_partenaire_actif_est_paye_par_son_partenaire(self):
        self.refus('versement_du_partenaire', agent=self.agent, montant='8')
        versement = self.verser(agent=self.agent, montant='8', par=self.partenaire.user, role=Role.PARTENAIRE)
        self.assertEqual(versement.debtor_partner, self.partenaire)
        self.assertFalse(versement.on_behalf)
        self.assertTrue(PartnerEvent.objects.filter(recipient=self.agent.user, kind='payout_received').exists())

    def test_partenaire_ferme_l_administration_verse_pour_son_compte(self):
        services.fermer_partenaire(self.partenaire, motif='Contrat rompu', par=self.admin)
        versement = self.verser(agent=self.agent, montant='8')
        self.assertTrue(versement.on_behalf)
        self.assertEqual(versement.debtor_partner, self.partenaire)

    def test_un_partenaire_ne_verse_qu_a_ses_agents(self):
        self.refus(
            'versement_interdit', agent=self.direct, montant='1', par=self.partenaire.user, role=Role.PARTENAIRE,
        )

    def test_un_versement_dans_une_autre_devise_ne_solde_rien(self):
        self.refus('versement_superieur_au_du', partenaire=self.partenaire, montant='1000', devise='CDF')

    def test_un_montant_porte_les_decimales_de_sa_devise(self):
        evaluation.evaluer_paiement(self.paiement(montant='50000', devise='CDF').pk)
        self.refus('montant_illisible', partenaire=self.partenaire, montant='10.5', devise='CDF')
        self.refus('montant_illisible', partenaire=self.partenaire, montant='-3')

    def test_une_annulation_rend_le_du(self):
        versement = self.verser(partenaire=self.partenaire, montant='20')
        versements.annuler_versement(versement, motif='Saisi deux fois', par=self.admin, role=Role.ADMIN)
        self.assertEqual(
            versements.du_par(partenaire=self.partenaire, debiteur=None, devise='USD'), Decimal('20.00'),
        )


class ReleveTests(_Base):
    def test_un_mois_clos_ne_change_jamais(self):
        courant = mois_de(timezone.now())
        precedent = (courant - timedelta(days=1)).replace(day=1)
        CommissionLine.objects.update(month=precedent)
        versement = self.verser(partenaire=self.partenaire, montant='5')
        Payout.objects.filter(pk=versement.pk).update(month=precedent)

        self.assertGreater(versements.clore_le_mois(precedent), 0)
        releve = MonthlyStatement.objects.get(creditor_partner=self.partenaire, month=precedent)
        self.assertEqual(
            (releve.opening, releve.commissions, releve.payouts, releve.closing),
            (Decimal('0'), Decimal('20.00'), Decimal('5.00'), Decimal('15.00')),
        )
        self.assertEqual(versements.clore_le_mois(precedent), 0, 'La clôture doit être idempotente.')

        # L'annulation ce mois-ci d'un versement du mois clos tombe dans le mois courant.
        versements.annuler_versement(versement, motif='Erreur de saisie', par=self.admin, role=Role.ADMIN)
        releve.refresh_from_db()
        self.assertEqual(releve.closing, Decimal('15.00'))
        courant_chiffres = versements.chiffres_du_mois(partenaire=self.partenaire, devise='USD', mois=courant)
        self.assertEqual(courant_chiffres['payouts'], Decimal('-5.00'))

    def test_on_ne_clot_qu_un_mois_revolu(self):
        with self.assertRaises(ValueError):
            versements.clore_le_mois(mois_de(timezone.now()))


class EvenementsTests(_Base):
    def test_un_essai_qui_expire_est_signale_une_fois(self):
        Subscription.objects.create(
            organization=self.org, plan=self.plan, status=Subscription.Status.TRIAL,
            current_period_start=il_y_a(12), current_period_end=timezone.now() + timedelta(days=2),
            trial_end=timezone.now() + timedelta(days=2),
        )
        self.assertEqual(essais_qui_expirent(), 2)
        self.assertEqual(essais_qui_expirent(), 0)
        self.assertEqual(
            set(PartnerEvent.objects.filter(kind='trial_expiring').values_list('recipient_id', flat=True)),
            {self.agent.user_id, self.partenaire.user_id},
        )
