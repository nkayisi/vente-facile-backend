"""
L'administration de l'argent par l'API : rattachement rétroactif avec aperçu,
correction, soldes par devise, versements, et rôles BORNÉS (support en lecture).
"""
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import evaluation
from apps.partners.evaluation import mois_de
from apps.partners.models import Attribution, CommissionLine, MonthlyStatement, PaymentEvaluation
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a

BASE = '/api/v1/partners/admin'


class _Base(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        self.admin.is_superuser = True
        self.admin.save(update_fields=['is_superuser', 'updated_at'])
        self.super_admin = self.etablissement_compte('super')
        PlatformAdminService.grant(self.super_admin, PlatformRole.SUPER_ADMIN, granted_by=self.admin)
        self.support = self.etablissement_compte('support')
        PlatformAdminService.grant(self.support, PlatformRole.SUPPORT, granted_by=self.admin)

    def etablissement_compte(self, nom):
        from django.contrib.auth import get_user_model

        return get_user_model().objects.create_user(
            email=f'{nom}-{self.org.pk.hex[:6]}@pa.test', password='x', first_name=nom, last_name='Admin',
        )

    def en(self, compte):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client


class RattachementRetroactifTests(_Base):
    def test_l_apercu_n_ecrit_rien_puis_le_rattachement_evalue_le_passe(self):
        ancien = self.paiement(montant='100', paye_le=il_y_a(40))
        recent = self.paiement(montant='50', paye_le=il_y_a(2))
        corps = {
            'organization': str(self.org.pk), 'partner': str(self.partenaire.pk),
            'since': il_y_a(60).isoformat(), 'reason': 'Inscrit au marché de Matete, oublié',
        }
        apercu = self.en(self.super_admin).post(f'{BASE}/rattachements/apercu/', corps, format='json')
        self.assertEqual(apercu.status_code, 200, apercu.data)
        self.assertEqual(
            sorted(p['amount'] for p in apercu.data['payments']), ['100.00', '50.00'],
        )
        self.assertFalse(Attribution.objects.exists())
        self.assertFalse(PaymentEvaluation.objects.exists())

        reponse = self.en(self.super_admin).post(f'{BASE}/rattachements/', corps, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertEqual(reponse.data['partner']['id'], str(self.partenaire.pk))
        self.assertEqual(PaymentEvaluation.objects.filter(payment__in=[ancien, recent]).count(), 2)
        self.assertTrue(all(l.month == mois_de(timezone.now()) for l in CommissionLine.objects.all()))

    def test_le_motif_est_obligatoire_et_le_support_ne_rattache_pas(self):
        corps = {'organization': str(self.org.pk), 'partner': str(self.partenaire.pk), 'since': il_y_a(1).isoformat()}
        self.assertEqual(self.en(self.super_admin).post(f'{BASE}/rattachements/', corps, format='json').status_code, 400)
        corps['reason'] = 'Oubli à la saisie'
        self.assertEqual(self.en(self.support).post(f'{BASE}/rattachements/', corps, format='json').status_code, 403)
        self.assertEqual(self.en(self.support).get(f'{BASE}/rattachements/').status_code, 200)

    def test_un_etablissement_deja_rattache_se_corrige_il_ne_se_rattache_pas(self):
        self.rattacher(partenaire=self.partenaire)
        corps = {
            'organization': str(self.org.pk), 'agent': str(self.direct.pk),
            'since': il_y_a(1).isoformat(), 'reason': 'Erreur de code',
        }
        reponse = self.en(self.super_admin).post(f'{BASE}/rattachements/', corps, format='json')
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'deja_rattache'))

    def test_la_liste_des_libres_ecarte_les_rattaches(self):
        self.rattacher(partenaire=self.partenaire)
        libre = self.etablissement('Boutique libre')
        reponse = self.en(self.support).get(f'{BASE}/etablissements-libres/')
        noms = [o['name'] for o in reponse.data['results']]
        self.assertIn(libre.name, noms)
        self.assertNotIn(self.org.name, noms)

    def test_l_acheteur_d_un_appareil_se_choisit_aussi_parmi_les_rattaches(self):
        # Le vendeur touche, pas le titulaire : l'acheteur peut être la boutique de n'importe qui.
        self.rattacher(partenaire=self.partenaire)
        reponse = self.en(self.support).get(f'{BASE}/etablissements-libres/', {'inclure_rattaches': 'true'})
        self.assertIn(self.org.name, [o['name'] for o in reponse.data['results']])

    def test_la_fiche_dit_l_usage_sans_aucun_montant_de_vente(self):
        self.rattacher(partenaire=self.partenaire)
        reponse = self.en(self.support).get(f'{BASE}/rattachements/')
        rangee = reponse.data['results'][0]
        self.assertEqual(set(rangee['usage']), {'active_days_30', 'last_sale'})
        self.assertEqual(rangee['usage']['active_days_30'], 0)


class CorrectionTests(_Base):
    def test_corriger_contrepasse_dans_le_mois_courant_et_reevalue(self):
        attribution = self.rattacher(partenaire=self.partenaire)
        # ⚠ PAYÉ MAINTENANT, pas « il y a trois jours » : les trois premiers
        #   jours d'un mois, ce paiement tombait au mois PRÉCÉDENT et sortait
        #   en rattrapage (`catch_up`), et le test échouait sans rien de cassé.
        paiement = self.paiement(montant='100', paye_le=timezone.now())
        evaluation.evaluer_paiement(paiement.pk)
        precedent = mois_de(il_y_a(40))
        MonthlyStatement.objects.create(
            creditor_partner=self.partenaire, currency='USD', month=precedent, opening=0, commissions=0,
            catch_up=0, reversals=0, payouts=0, closing=0, closed_at=timezone.now(),
        )
        reponse = self.en(self.super_admin).post(
            f'{BASE}/rattachements/{attribution.pk}/corriger/',
            {'agent': str(self.direct.pk), 'reason': 'Le vendeur avait le code de Paul'}, format='json',
        )
        self.assertEqual(reponse.status_code, 200, reponse.data)
        self.assertEqual(reponse.data['agent']['id'], str(self.direct.pk))
        self.assertEqual(
            sorted(CommissionLine.objects.values_list('kind', 'amount')),
            sorted([('normal', Decimal('20.00')), ('reversal', Decimal('-20.00')), ('normal', Decimal('5.00'))]),
        )
        self.assertTrue(all(l.month == mois_de(timezone.now()) for l in CommissionLine.objects.filter(kind='reversal')))
        self.assertEqual(MonthlyStatement.objects.get(month=precedent).closing, 0)


class SoldesEtVersementsTests(_Base):
    def test_les_soldes_sont_par_devise_et_jamais_sommes(self):
        self.rattacher(partenaire=self.partenaire)
        evaluation.evaluer_paiement(self.paiement(montant='100').pk)
        evaluation.evaluer_paiement(self.paiement(montant='50000', devise='CDF').pk)
        reponse = self.en(self.support).get(f'{BASE}/soldes/', {'partner': str(self.partenaire.pk)})
        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(
            {b['currency']: b['due'] for b in reponse.data[0]['balances']},
            {'CDF': '10000.00', 'USD': '20.00'},
        )

    def test_le_versement_au_dela_du_du_est_refuse_et_le_support_ne_verse_pas(self):
        self.rattacher(partenaire=self.partenaire)
        evaluation.evaluer_paiement(self.paiement(montant='100').pk)
        corps = {'partner': str(self.partenaire.pk), 'amount': '25', 'currency': 'USD', 'paid_on': str(timezone.localdate())}
        self.assertEqual(self.en(self.support).post(f'{BASE}/versements/', corps, format='json').status_code, 403)
        refus = self.en(self.super_admin).post(f'{BASE}/versements/', corps, format='json')
        self.assertEqual((refus.status_code, refus.data['code']), (400, 'versement_superieur_au_du'))
        corps['amount'] = '20'
        self.assertEqual(self.en(self.super_admin).post(f'{BASE}/versements/', corps, format='json').status_code, 201)

    def test_les_exports_sont_reserves_au_super_administrateur(self):
        self.assertEqual(self.en(self.support).get(f'{BASE}/commissions/export/?export_format=csv').status_code, 403)
        reponse = self.en(self.super_admin).get(f'{BASE}/commissions/export/?export_format=csv')
        self.assertEqual(reponse.status_code, 200)
