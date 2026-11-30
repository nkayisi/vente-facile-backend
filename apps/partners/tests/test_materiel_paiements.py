"""
Le règlement d'une vente de matériel par Mobile Money.

Moko n'est JAMAIS appelé : `initiate_payment_v2` et `get_payment_status_v2`
sont simulés là où le module les importe.

Ce que chaque groupe épingle :

- une seule tentative en attente par vente, et aucune sur une vente réglée ;
- le rappel ne croit pas son corps : il REDEMANDE l'état à Moko ;
- l'argent encaissé prime : un second paiement devient une anomalie, un échec
  rapporté plus tard comme encaissé est réparé ;
- une tentative sans réponse finit échouée, sans quoi elle bloquerait la vente.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import catalogue, paiements_materiel, services, stock, ventes_materiel
from apps.partners.journal import Role
from apps.partners.models import Anomaly, EquipmentPayment, EquipmentSale, PartnerEvent
from apps.partners.refus import Refus

from ._aide import AvecParrainage
from ._monde import Monde, jour

MODULE = 'apps.partners.paiements_materiel'
SECRET = 'secret-du-materiel'
RAPPEL = '/api/v1/partners/moko/rappel/'


def _accuse(reference):
    return 200, {'Status': 'Success', 'gateway_response': {'Transaction_id': 'TX-1'}, 'payment': {'reference': reference}}


def _etat(statut):
    return lambda reference, timeout=60: (200, {'payment': {'reference': reference, 'status': statut}})


class _Base(Monde, TestCase):
    def setUp(self):
        super().setUp()
        self.construire_le_monde()
        self.terminal = catalogue.creer_article(nom='Terminal NB55', genre='terminal', prix={'USD': '120'}, par=self.admin)
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        services.nouvelles_conditions_agent(self.agent, equipment_rate='50', par=self.partenaire.user, role=Role.PARTENAIRE)
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=4, par=self.admin)
        stock.transferer(self.terminal, partenaire=self.partenaire, agent=self.agent, unites=2,
                         sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)
        self.vente = ventes_materiel.declarer(
            agent=self.agent, lignes=[{'item': str(self.terminal.pk), 'units': 1}], devise='USD',
            nom='Pharmacie du Coin', telephone='0990000001', par=self.agent.user, role=Role.AGENT,
        )

    def refus(self, code, fn, *a, **kw):
        with self.assertRaises(Refus) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.payload['code'], code, e.exception.payload)
        return e.exception

    def initier(self, *, vente=None, par=None, role=Role.AGENT, **qui):
        qui = qui or {'agent': self.agent}
        with mock.patch(f'{MODULE}.initiate_payment_v2', side_effect=lambda **kw: _accuse(kw['reference'])):
            return paiements_materiel.initier(
                vente or self.vente, operateur='airtel', numero='0990 123 456', par=par or self.agent.user,
                role=role, **qui,
            )


class InitiationTests(_Base):
    def test_la_tentative_porte_le_total_et_le_prefixe(self):
        paiement, _ = self.initier()
        self.assertTrue(paiement.reference.startswith('vf_mat_'))
        self.assertEqual((paiement.amount, paiement.currency, paiement.status), (Decimal('120'), 'USD', 'pending'))
        self.assertEqual((paiement.customer_number, paiement.external_transaction_id), ('0990123456', 'TX-1'))

    def test_une_seule_tentative_en_attente_par_vente(self):
        self.initier()
        self.refus('paiement_en_cours', self.initier)

    def test_le_partenaire_regle_la_vente_de_son_agent(self):
        paiement, _ = self.initier(partenaire=self.partenaire, par=self.partenaire.user, role=Role.PARTENAIRE)
        self.assertEqual(paiement.initiated_by_role, Role.PARTENAIRE)

    def test_un_autre_agent_ne_la_regle_pas(self):
        self.refus('vente_etrangere', self.initier, agent=self.direct, par=self.direct.user)

    def test_une_vente_reglee_ne_se_paie_plus(self):
        ventes_materiel.encaisser(self.vente, par=self.admin)
        self.refus('vente_deja_reglee', self.initier)

    def test_un_refus_de_moko_marque_la_tentative_echouee(self):
        with mock.patch(f'{MODULE}.initiate_payment_v2', return_value=(200, {'Status': 'error', 'Comment': 'Solde insuffisant'})):
            self.refus('paiement_refuse', paiements_materiel.initier, self.vente, operateur='airtel',
                       numero='0990123456', par=self.agent.user, role=Role.AGENT, agent=self.agent)
        self.assertEqual(EquipmentPayment.objects.get(sale=self.vente).status, 'failed')
        # Le refus est dit à l'écran qui vient de payer : pas de notification en plus.
        self.assertFalse(PartnerEvent.objects.filter(kind=PartnerEvent.Kind.EQUIPMENT_PAYMENT_FAILED).exists())
        self.initier()  # la vente n'est pas bloquée : on réessaie

    def test_une_reponse_indeterminee_laisse_la_tentative_en_attente(self):
        with mock.patch(f'{MODULE}.initiate_payment_v2', side_effect=TimeoutError):
            paiement, message = paiements_materiel.initier(
                self.vente, operateur='airtel', numero='0990123456', par=self.agent.user, role=Role.AGENT,
                agent=self.agent,
            )
        self.assertEqual(paiement.status, 'pending')
        self.assertIn('confirmez-la', message)

    def test_un_numero_trop_court_est_refuse_avant_tout_appel(self):
        with mock.patch(f'{MODULE}.initiate_payment_v2') as appel:
            self.refus('numero_invalide', paiements_materiel.initier, self.vente, operateur='airtel', numero='0990',
                       par=self.agent.user, role=Role.AGENT, agent=self.agent)
        appel.assert_not_called()

    def test_encaisser_et_annuler_attendent_la_reponse(self):
        self.initier()
        self.refus('paiement_en_cours', ventes_materiel.encaisser, self.vente, par=self.admin)
        self.refus('paiement_en_cours', ventes_materiel.annuler, self.vente, motif='Client parti',
                   par=self.agent.user, role=Role.AGENT, agent=self.agent)


class ConfirmationTests(_Base):
    def test_moko_encaisse_la_vente_est_reglee_et_commissionnee(self):
        paiement, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Successful')):
            paiements_materiel.sonder(paiement)
        self.vente.refresh_from_db()
        self.assertEqual((self.vente.status, self.vente.channel), ('confirmed', 'mobile_money'))
        self.assertEqual(self.vente.commission_lines.count(), 2)
        paiement.refresh_from_db()
        self.assertEqual(paiement.status, 'completed')

    def test_un_echec_previent_le_vendeur(self):
        paiement, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Failed')):
            paiements_materiel.sonder(paiement)
        paiement.refresh_from_db()
        self.assertEqual(paiement.status, 'failed')
        self.assertTrue(PartnerEvent.objects.filter(
            recipient=self.agent.user, kind=PartnerEvent.Kind.EQUIPMENT_PAYMENT_FAILED,
        ).exists())

    def test_un_echec_annonce_encaisse_plus_tard_est_repare(self):
        paiement, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Failed')):
            paiements_materiel.sonder(paiement)
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Successful')):
            paiements_materiel.rapprocher(maintenant=timezone.now() + timedelta(hours=2))
        self.vente.refresh_from_db()
        self.assertEqual(self.vente.status, 'confirmed')

    def test_un_second_paiement_est_une_anomalie_pas_un_refus(self):
        """Réglée en espèces pendant que Moko prélevait : l'argent se rembourse."""
        paiement, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Failed')):
            paiements_materiel.sonder(paiement)
        ventes_materiel.encaisser(self.vente, par=self.admin)
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Successful')):
            paiements_materiel.rapprocher(maintenant=timezone.now() + timedelta(hours=2))
        paiement.refresh_from_db()
        self.assertEqual(paiement.status, 'completed')
        self.assertTrue(Anomaly.objects.filter(
            kind=Anomaly.Kind.EQUIPMENT_DOUBLE_PAYMENT, payload__sale_id=str(self.vente.pk),
        ).exists())
        self.assertEqual(self.vente.commission_lines.count(), 2, 'Une seule fois les commissions.')

    def test_un_paiement_encaisse_n_est_jamais_defait(self):
        paiement, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Successful')):
            paiements_materiel.sonder(paiement)
        paiement.refresh_from_db()
        paiements_materiel.appliquer(paiement, 'Failed')
        paiement.refresh_from_db()
        self.assertEqual(paiement.status, 'completed')

    def test_une_tentative_sans_reponse_finit_echouee_et_debloque_la_vente(self):
        paiement, _ = self.initier()
        EquipmentPayment.objects.filter(pk=paiement.pk).update(created_at=timezone.now() - timedelta(hours=1))
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Pending')):
            bilan = paiements_materiel.rapprocher()
        self.assertEqual(bilan['sans_reponse'], 1)
        paiement.refresh_from_db()
        self.assertEqual(paiement.status, 'failed')
        self.initier()

    def test_une_tentative_jamais_interrogee_passe_en_tete_du_lot(self):
        """PostgreSQL range les NULL en dernier : sans `nulls_first`, une tentative
        fraîche attendrait derrière tout un lot d'anciennes."""
        ancienne, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Failed')):
            paiements_materiel.sonder(ancienne)
        maintenant = timezone.now() + timedelta(days=2)
        EquipmentPayment.objects.filter(pk=ancienne.pk).update(last_reconciled_at=maintenant - timedelta(days=1))
        fraiche, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Pending')) as appel:
            paiements_materiel.rapprocher(limite=1, maintenant=maintenant)
        self.assertEqual(appel.call_args.args[0], fraiche.reference)

    def test_le_rapprochement_respecte_la_cadence(self):
        paiement, _ = self.initier()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Failed')):
            paiements_materiel.sonder(paiement)
        maintenant = timezone.now()
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Failed')) as appel:
            paiements_materiel.rapprocher(maintenant=maintenant)
            paiements_materiel.rapprocher(maintenant=maintenant + timedelta(minutes=5))
        self.assertEqual(appel.call_count, 1, "Un échec récent ne s'interroge qu'une fois par heure.")


@override_settings(MOKO_CALLBACK_SECRET=SECRET)
class RappelTests(AvecParrainage, _Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.client = APIClient()
        self.paiement, _ = self.initier()

    def rappel(self, statut='Successful', **payment):
        corps = {'payment': {'reference': self.paiement.reference, 'status': statut, **payment}}
        return self.client.post(RAPPEL, corps, format='json', HTTP_AUTHORIZATION=f'Bearer {SECRET}')

    def test_le_rappel_redemande_l_etat_et_ne_croit_pas_le_corps(self):
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Pending')) as etat:
            r = self.rappel('Successful')
        self.assertEqual(r.status_code, 200, r.data)
        etat.assert_called_once()
        self.vente.refresh_from_db()
        self.assertEqual(self.vente.status, 'awaiting_payment', 'Un corps forgé ne règle rien.')

    def test_le_rappel_confirme_quand_moko_le_dit(self):
        with mock.patch(f'{MODULE}.get_payment_status_v2', side_effect=_etat('Successful')):
            r = self.rappel('Successful', amount='120.00', currency='USD')
        self.assertEqual(r.status_code, 200)
        self.vente.refresh_from_db()
        self.assertEqual(self.vente.status, 'confirmed')

    def test_sans_jeton_le_rappel_est_refuse(self):
        r = self.client.post(RAPPEL, {'payment': {'reference': self.paiement.reference}}, format='json')
        self.assertEqual(r.status_code, 403)

    @override_settings(MOKO_CALLBACK_SECRET='', DEBUG=False)
    def test_sans_secret_configure_hors_debug_le_rappel_est_refuse(self):
        r = self.client.post(RAPPEL, {'payment': {'reference': self.paiement.reference}}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_un_montant_different_est_une_anomalie_et_un_refus(self):
        with mock.patch(f'{MODULE}.get_payment_status_v2') as etat:
            r = self.rappel('Successful', amount='12.00')
        self.assertEqual(r.status_code, 400)
        etat.assert_not_called()
        self.assertTrue(Anomaly.objects.filter(kind=Anomaly.Kind.EQUIPMENT_PAYMENT_MISMATCH).exists())

    def test_un_montant_nan_est_illisible_pas_une_erreur(self):
        """« NaN » se lit en Decimal, mais sa comparaison levait : 500, que Moko rejoue."""
        r = self.rappel(amount='NaN')
        self.assertEqual(r.status_code, 400, r.content)

    def test_une_devise_differente_est_refusee(self):
        r = self.rappel('Successful', currency='CDF')
        self.assertEqual(r.status_code, 400)

    def test_une_reference_d_abonnement_est_ignoree(self):
        r = self.client.post(RAPPEL, {'payment': {'reference': 'vf_sub_x', 'status': 'Successful'}}, format='json',
                             HTTP_AUTHORIZATION=f'Bearer {SECRET}')
        self.assertEqual((r.status_code, r.data['reason']), (200, 'unexpected reference'))

    def test_le_module_eteint_le_rappel_n_existe_pas(self):
        with override_settings(PARTNERS_ENABLED=False):
            r = self.rappel()
        self.assertEqual(r.status_code, 404)

    def test_le_rappel_d_abonnement_ignore_le_materiel(self):
        r = self.client.post('/api/v1/subscriptions/moko/callback/', {'payment': {
            'reference': self.paiement.reference, 'status': 'Successful',
        }}, format='json', HTTP_AUTHORIZATION=f'Bearer {SECRET}')
        self.assertEqual(r.data.get('reason'), 'unexpected reference')
        self.assertEqual(EquipmentSale.objects.get(pk=self.vente.pk).status, 'awaiting_payment')
