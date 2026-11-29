"""
Les demandes de versement : on demande ce qui est dû, jamais plus ; celui qui doit
règle (par un versement) ou refuse (en disant pourquoi).
"""
import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import evaluation, services
from apps.partners.models import CommissionLine, PartnerEvent, Payout, PayoutRequest
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, jour

User = get_user_model()
ESPACE = '/api/v1/partners/espace/demandes-versement/'
ADMIN = '/api/v1/partners/admin/demandes-versement/'


class _Demandes(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        # 100 USD : le partenaire gagne 20 (dus par la plateforme), l'agent 8 (dus par le partenaire).
        evaluation.evaluer_paiement(self.paiement(montant='100').pk)
        racine = User.objects.create_user(email=f'r-{uuid.uuid4().hex[:5]}@dv.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        self.super_admin = User.objects.create_user(email=f'sa-{uuid.uuid4().hex[:5]}@dv.test', password='x')
        PlatformAdminService.grant(self.super_admin, PlatformRole.SUPER_ADMIN, granted_by=racine)
        self.support = User.objects.create_user(email=f'su-{uuid.uuid4().hex[:5]}@dv.test', password='x')
        PlatformAdminService.grant(self.support, PlatformRole.SUPPORT, granted_by=racine)

    def en(self, compte):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client

    def demander(self, compte, **corps):
        corps.setdefault('currency', 'USD')
        return self.en(compte).post(ESPACE, corps, format='json')

    def regler_espace(self, pid, **corps):
        corps.setdefault('paid_on', timezone.localdate().isoformat())
        return self.en(self.partenaire.user).post(f'{ESPACE}{pid}/regler/', corps, format='json')

    def regler_admin(self, pid, compte=None, **corps):
        corps.setdefault('paid_on', timezone.localdate().isoformat())
        return self.en(compte or self.super_admin).post(f'{ADMIN}{pid}/regler/', corps, format='json')


class DemanderTests(_Demandes):
    def test_sans_montant_on_demande_tout_le_du(self):
        r = self.demander(self.agent.user)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['amount'], r.data['currency'], r.data['due_now']), ('8.00', 'USD', '8.00'))
        self.assertEqual(r.data['debtor']['id'], str(self.partenaire.pk))
        # Le partenaire, qui doit, est prévenu.
        self.assertTrue(
            PartnerEvent.objects.filter(recipient=self.partenaire.user, kind='payout_requested').exists(),
        )

    def test_on_ne_demande_pas_au_dela_du_du(self):
        r = self.demander(self.agent.user, amount='9')
        self.assertEqual((r.status_code, r.data['code'], r.data['reste']), (400, 'demande_superieure_au_du', '8.00'))

    def test_rien_a_demander_dans_une_devise_sans_du(self):
        r = self.demander(self.agent.user, currency='CDF')
        self.assertEqual((r.status_code, r.data['code']), (400, 'rien_a_demander'))

    def test_une_seule_demande_en_attente_par_devise(self):
        self.assertEqual(self.demander(self.agent.user, amount='3').status_code, 201)
        r = self.demander(self.agent.user, amount='2')
        self.assertEqual((r.status_code, r.data['code']), (400, 'demande_en_attente'))

    def test_annuler_rouvre_la_demande(self):
        pid = self.demander(self.agent.user, amount='3').data['id']
        r = self.en(self.agent.user).post(f'{ESPACE}{pid}/annuler/', {}, format='json')
        self.assertEqual((r.status_code, r.data['status']), (200, 'cancelled'))
        self.assertEqual(self.demander(self.agent.user, amount='2').status_code, 201)

    def test_on_n_annule_pas_la_demande_d_un_autre(self):
        pid = self.demander(self.agent.user).data['id']
        self.assertEqual(self.en(self.direct.user).post(f'{ESPACE}{pid}/annuler/', {}, format='json').status_code, 404)

    def test_l_agent_filtre_ses_demandes_par_etat(self):
        pid = self.demander(self.agent.user, amount='3').data['id']
        self.en(self.agent.user).post(f'{ESPACE}{pid}/annuler/', {}, format='json')
        self.demander(self.agent.user, amount='2')
        r = self.en(self.agent.user).get(ESPACE, {'statut': 'pending'})
        self.assertEqual([d['amount'] for d in r.data['results']], ['2.00'])

    def test_une_demande_ne_change_aucun_solde(self):
        self.demander(self.agent.user)
        self.assertEqual(Payout.objects.count(), 0)


class ReglerParLePartenaireTests(_Demandes):
    def test_le_partenaire_regle_la_demande_de_son_agent(self):
        pid = self.demander(self.agent.user).data['id']
        file = self.en(self.partenaire.user).get(ESPACE, {'sens': 'a_regler'}).data
        self.assertEqual([d['id'] for d in file['results']], [pid])
        r = self.regler_espace(pid, method='mobile_money')
        self.assertEqual((r.status_code, r.data['status']), (200, 'settled'), r.data)
        versement = Payout.objects.get(pk=r.data['payout'])
        self.assertEqual((versement.amount, versement.creditor_agent_id), (Decimal('8.00'), self.agent.pk))
        self.assertEqual(r.data['due_now'], '0.00')

    def test_on_regle_au_plus_le_montant_demande(self):
        pid = self.demander(self.agent.user, amount='3').data['id']
        r = self.regler_espace(pid, amount='4')
        self.assertEqual((r.status_code, r.data['code']), (400, 'reglement_superieur_a_la_demande'))
        r = self.regler_espace(pid, amount='2')
        self.assertEqual((r.status_code, r.data['status']), (200, 'settled'))
        self.assertEqual(Payout.objects.get(pk=r.data['payout']).amount, Decimal('2.00'))

    def test_une_demande_reglee_ne_se_regle_pas_deux_fois(self):
        pid = self.demander(self.agent.user, amount='3').data['id']
        self.regler_espace(pid)
        r = self.regler_espace(pid)
        self.assertEqual((r.status_code, r.data['code']), (400, 'demande_close'))
        self.assertEqual(Payout.objects.count(), 1)

    def test_un_du_qui_a_fondu_laisse_la_demande_en_attente(self):
        pid = self.demander(self.agent.user).data['id']
        # Une contrepassation de 5 USD tombe entre la demande et son règlement.
        ligne = CommissionLine.objects.get(creditor_agent=self.agent)
        CommissionLine.objects.create(
            evaluation=ligne.evaluation, debtor_partner=self.partenaire, creditor_agent=self.agent,
            payment_amount=ligne.payment_amount, basis=ligne.basis, rate=ligne.rate, amount=Decimal('-5'),
            currency='USD', decimals=2, month=ligne.month, kind=CommissionLine.Kind.REVERSAL, reverses=ligne,
        )
        r = self.regler_espace(pid)
        self.assertEqual((r.status_code, r.data['code'], r.data['reste']), (400, 'versement_superieur_au_du', '3.00'))
        demande = PayoutRequest.objects.get(pk=pid)
        self.assertEqual((demande.status, demande.payout_id), ('pending', None))
        self.assertEqual(Payout.objects.count(), 0)
        # Le reste dû du jour est montré à côté de la demande.
        self.assertEqual(self.en(self.partenaire.user).get(ESPACE, {'sens': 'a_regler'}).data['results'][0]['due_now'], '3.00')
        self.assertEqual(self.regler_espace(pid, amount='3').data['status'], 'settled')

    def test_refuser_dit_pourquoi_et_previent(self):
        pid = self.demander(self.agent.user).data['id']
        r = self.en(self.partenaire.user).post(f'{ESPACE}{pid}/refuser/', {'reason': ''}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'motif_requis'))
        r = self.en(self.partenaire.user).post(f'{ESPACE}{pid}/refuser/', {'reason': 'Déjà payé en espèces'}, format='json')
        self.assertEqual((r.status_code, r.data['status'], r.data['decision_reason']), (200, 'refused', 'Déjà payé en espèces'))
        evenement = PartnerEvent.objects.get(recipient=self.agent.user, kind='payout_refused')
        self.assertEqual(evenement.payload['reason'], 'Déjà payé en espèces')

    def test_l_agent_ne_regle_ni_ne_refuse(self):
        pid = self.demander(self.agent.user).data['id']
        client = self.en(self.agent.user)
        self.assertEqual(client.post(f'{ESPACE}{pid}/regler/', {'paid_on': timezone.localdate().isoformat()}, format='json').status_code, 403)
        self.assertEqual(client.post(f'{ESPACE}{pid}/refuser/', {'reason': 'Non merci'}, format='json').status_code, 403)

    def test_un_partenaire_ne_regle_pas_l_agent_d_un_autre(self):
        autre, _ = services.creer_partenaire(
            par=self.admin, email=f'autre-{uuid.uuid4().hex[:5]}@vf.test', first_name='Autre', last_name='P',
            rate='10', contract_start=jour(-10), contract_end=jour(300),
        )
        autre.user.must_change_password = False
        autre.user.save(update_fields=['must_change_password', 'updated_at'])
        pid = self.demander(self.agent.user).data['id']
        r = self.en(autre.user).post(f'{ESPACE}{pid}/regler/', {'paid_on': timezone.localdate().isoformat()}, format='json')
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.en(autre.user).get(ESPACE, {'sens': 'a_regler'}).data['count'], 0)

    def test_le_service_refuse_aussi_un_partenaire_etranger(self):
        # La vue répond déjà 404 ; le service, appelé d'ailleurs, refuse lui aussi.
        from apps.partners import demandes
        from apps.partners.journal import Role
        from apps.partners.refus import Refus

        autre, _ = services.creer_partenaire(
            par=self.admin, email=f'autre-{uuid.uuid4().hex[:5]}@vf.test', first_name='Autre', last_name='P',
            rate='10', contract_start=jour(-10), contract_end=jour(300),
        )
        demande = PayoutRequest.objects.get(pk=self.demander(self.agent.user).data['id'])
        with self.assertRaises(Refus) as ctx:
            demandes.regler(demande, par=autre.user, role=Role.PARTENAIRE, paye_le=timezone.localdate())
        self.assertEqual(ctx.exception.payload['code'], 'demande_interdite')

    def test_apres_la_fin_du_contrat_ce_qui_est_du_se_demande_et_se_regle(self):
        self.partenaire.terms.update(contract_end=jour(-1))
        pid = self.demander(self.agent.user)
        self.assertEqual(pid.status_code, 201, pid.data)
        self.assertEqual(self.regler_espace(pid.data['id']).data['status'], 'settled')


class AdministrationTests(_Demandes):
    def test_la_file_de_l_admin_ne_montre_que_ce_qu_elle_regle(self):
        a_lui = self.demander(self.partenaire.user).data['id']
        au_partenaire = self.demander(self.agent.user).data['id']
        file = self.en(self.support).get(ADMIN, {'statut': 'pending'}).data
        self.assertEqual([d['id'] for d in file['results']], [a_lui])
        tout = self.en(self.support).get(ADMIN, {'tout': '1'}).data
        self.assertEqual({d['id'] for d in tout['results']}, {a_lui, au_partenaire})

    def test_l_admin_regle_la_demande_d_un_partenaire(self):
        pid = self.demander(self.partenaire.user, amount='12.50').data['id']
        r = self.regler_admin(pid)
        self.assertEqual((r.status_code, r.data['status'], r.data['due_now']), (200, 'settled', '7.50'), r.data)

    def test_le_support_lit_mais_ne_regle_pas(self):
        pid = self.demander(self.partenaire.user).data['id']
        self.assertEqual(self.regler_admin(pid, compte=self.support).status_code, 403)

    def test_l_admin_ne_regle_pas_a_la_place_d_un_partenaire_actif(self):
        pid = self.demander(self.agent.user).data['id']
        r = self.regler_admin(pid)
        self.assertEqual((r.status_code, r.data['code']), (400, 'demande_du_partenaire'))

    def test_partenaire_ferme_l_admin_regle_pour_son_compte(self):
        pid = self.demander(self.agent.user).data['id']
        services.fermer_partenaire(self.partenaire, motif='Contrat rompu', par=self.admin)
        self.assertEqual([d['id'] for d in self.en(self.super_admin).get(ADMIN).data['results']], [pid])
        r = self.regler_admin(pid)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(Payout.objects.get(pk=r.data['payout']).on_behalf)

    def test_statut_inconnu_refuse(self):
        r = self.en(self.support).get(ADMIN, {'statut': 'paye'})
        self.assertEqual((r.status_code, r.data['code']), (400, 'statut_inconnu'))


class BudgetTests(_Demandes):
    def _requetes(self, compte, chemin, params=None):
        client = self.en(compte)
        client.get(chemin, params or {})
        with CaptureQueriesContext(connection) as capture:
            r = client.get(chemin, params or {})
        self.assertEqual(r.status_code, 200, getattr(r, 'data', None))
        return len(capture)

    def _demandes(self, n):
        for _ in range(n):
            suf = uuid.uuid4().hex[:6]
            p, _ = services.creer_partenaire(
                par=self.admin, email=f'p-{suf}@dv.test', first_name='P', last_name=suf,
                rate='10', contract_start=jour(-10), contract_end=jour(300),
            )
            PayoutRequest.objects.create(creditor_partner=p, amount=Decimal('1'), currency='USD')

    def test_la_file_ne_coute_pas_une_requete_par_demande(self):
        self._demandes(2)
        peu = self._requetes(self.support, ADMIN)
        self._demandes(10)
        beaucoup = self._requetes(self.support, ADMIN)
        self.assertEqual(peu, beaucoup)
