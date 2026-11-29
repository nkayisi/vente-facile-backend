"""
Le relevé d'un mois clos, téléchargé depuis l'espace : la synthèse est celle de
la photo, le détail tombe dessus, et l'agent n'y lit ni taux ni assiette.
"""
import csv
import io
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import documents, evaluation, services, versements
from apps.partners.evaluation import mois_de
from apps.partners.journal import Role
from apps.partners.models import CommissionLine, MonthlyStatement, Payout

from ._aide import AvecParrainage
from ._monde import Monde, jour

EXPORT = '/api/v1/partners/espace/releves/export/'


class _Releve(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])
        self.rattacher(agent=self.agent, partenaire=self.partenaire)
        evaluation.evaluer_paiement(self.paiement(montant='100').pk)  # partenaire 20, agent 8
        self.courant = mois_de(timezone.now())
        self.precedent = (self.courant - timedelta(days=1)).replace(day=1)
        CommissionLine.objects.update(month=self.precedent)
        self.versement = versements.enregistrer_versement(
            partenaire=self.partenaire, montant='5', devise='USD', paye_le=timezone.localdate(),
            par=self.admin, role=Role.ADMIN,
        )
        Payout.objects.filter(pk=self.versement.pk).update(month=self.precedent)
        versements.clore_le_mois(self.precedent)

    def lire(self, compte, **params):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client.get(EXPORT, params)

    def csv(self, compte, **params):
        r = self.lire(compte, month=f'{self.precedent:%Y-%m}', export_format='csv', **params)
        self.assertEqual(r.status_code, 200, getattr(r, 'data', r.content[:300]))
        return list(csv.reader(io.StringIO(r.content.decode('utf-8-sig')), delimiter=';'))

    def entete(self, rangees):
        return next(r for r in rangees if r and r[0] == 'Date')


class ContenuTests(_Releve):
    def test_le_partenaire_lit_sa_synthese_et_son_detail(self):
        rangees = self.csv(self.partenaire.user)
        texte = '\n'.join(';'.join(r) for r in rangees)
        self.assertIn('Reste dû en fin de mois (USD)', texte)
        self.assertEqual(self.entete(rangees), ['Date', 'Mouvement', 'Boutique ou référence', 'Devise', 'Payé', 'Taux', 'Montant'])
        mouvements = [r[1] for r in rangees if len(r) > 1]
        self.assertIn('Commission', mouvements)
        self.assertIn('Versement reçu', mouvements)

    def test_l_agent_n_y_lit_ni_taux_ni_assiette(self):
        rangees = self.csv(self.agent.user)
        self.assertEqual(self.entete(rangees), ['Date', 'Mouvement', 'Boutique ou référence', 'Devise', 'Montant'])
        texte = '\n'.join(';'.join(r) for r in rangees)
        # Ni le montant payé par la boutique (l'assiette), ni un taux, ni la part du partenaire.
        for interdit in ('Taux', 'Assiette', '100,00', '100.00', '40 %', '20,00'):
            self.assertNotIn(interdit, texte)
        self.assertIn('Reste dû en fin de mois (USD)', texte)

    def test_un_pdf(self):
        r = self.lire(self.partenaire.user, month=f'{self.precedent:%Y-%m}', export_format='pdf')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r['Content-Type'], 'application/pdf')
        self.assertTrue(r.content.startswith(b'%PDF'))


class DetailEgalSyntheseTests(_Releve):
    def test_le_detail_de_chaque_devise_vaut_la_variation_du_mois(self):
        # Un versement d'un mois antérieur annulé DANS le mois relevé entre aussi au détail.
        avant = (self.precedent - timedelta(days=1)).replace(day=1)
        ancien = versements.enregistrer_versement(
            partenaire=self.partenaire, montant='3', devise='USD', paye_le=timezone.localdate(),
            par=self.admin, role=Role.ADMIN,
        )
        _debut, fin = versements._bornes(self.precedent)
        Payout.objects.filter(pk=ancien.pk).update(month=avant, cancelled_at=fin - timedelta(hours=2))
        MonthlyStatement.objects.all().delete()
        versements.clore_le_mois(avant)
        versements.clore_le_mois(self.precedent)
        releve = MonthlyStatement.objects.get(creditor_partner=self.partenaire, month=self.precedent)
        lignes, saisis, annules = versements.mouvements_du_mois(
            partenaire=self.partenaire, devises=['USD'], mois=self.precedent,
        )
        spec = documents.releve(
            titulaire='Jean', mois=self.precedent, releves=[releve], lignes=lignes, versements=saisis,
            annules=annules, voit_l_assiette=True,
        )
        total = sum((r['amount'] for r in spec.rows), Decimal('0'))
        self.assertEqual(total, releve.closing - releve.opening)
        self.assertIn('Versement annulé', [r['mouvement'] for r in spec.rows])


class RefusTests(_Releve):
    def code(self, r):
        return r.data.get('code')

    def test_sans_mois(self):
        r = self.lire(self.partenaire.user, export_format='csv')
        self.assertEqual((r.status_code, self.code(r)), (400, 'mois_requis'))

    def test_le_mois_en_cours_n_a_pas_de_releve(self):
        r = self.lire(self.partenaire.user, month=f'{self.courant:%Y-%m}', export_format='csv')
        self.assertEqual((r.status_code, self.code(r)), (400, 'mois_non_clos'))

    def test_le_releve_d_un_autre_est_introuvable(self):
        # L'agent direct n'a rien gagné : celui du partenaire ne lui est pas servi.
        r = self.lire(self.direct.user, month=f'{self.precedent:%Y-%m}', export_format='csv')
        self.assertEqual((r.status_code, self.code(r)), (404, 'introuvable'))

    def test_lisible_apres_la_fin_du_contrat(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='20', contract_start=jour(-400), contract_end=jour(-1), par=self.admin,
        )
        r = self.lire(self.partenaire.user, month=f'{self.precedent:%Y-%m}', export_format='csv')
        self.assertEqual(r.status_code, 200)
