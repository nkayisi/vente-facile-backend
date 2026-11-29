"""
Les objectifs mensuels : qui les fixe, sur quel mois, et un réalisé compté
avec les règles du tableau de bord.
"""
import uuid
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import evaluation, objectifs, services
from apps.partners.journal import Role
from apps.partners.models import Attribution, JournalEntry, MonthlyObjective
from apps.partners.refus import Refus
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a

User = get_user_model()
ESPACE = '/api/v1/partners/espace/objectifs/'
ADMIN = '/api/v1/partners/admin/objectifs/'


class _Objectifs(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])
        racine = User.objects.create_user(email=f'racine-{uuid.uuid4().hex[:5]}@ob.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        self.gerant = User.objects.create_user(email=f'gerant-{uuid.uuid4().hex[:5]}@ob.test', password='x')
        PlatformAdminService.grant(self.gerant, PlatformRole.SUPER_ADMIN, granted_by=racine)
        self.mois = objectifs.mois_courant()

    def en(self, compte):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client

    def fixer(self, compte, chemin, **corps):
        corps.setdefault('month', self.mois.isoformat()[:7])
        return self.en(compte).post(chemin, corps, format='json')

    def boutique(self, *, source=Attribution.Source.REGISTRATION, valid_from=None, paye=False):
        org = self.etablissement(f'O {uuid.uuid4().hex[:4]}')
        Attribution.objects.create(
            organization=org, partner=self.partenaire, agent=self.agent, source=source,
            valid_from=valid_from or timezone.now(),
        )
        if paye:
            evaluation.evaluer_paiement(self.paiement(montant='10', org=org).pk)
        return org


class FixerTests(_Objectifs):
    def test_le_partenaire_fixe_celui_de_son_agent_et_le_remplace(self):
        r = self.fixer(self.partenaire.user, ESPACE, agent=str(self.agent.pk), shops_registered=5, shops_paying=2)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['target'], {'shops_registered': 5, 'shops_paying': 2})
        r = self.fixer(self.partenaire.user, ESPACE, agent=str(self.agent.pk), shops_registered=8, shops_paying=3)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(MonthlyObjective.objects.filter(agent=self.agent).count(), 1)
        self.assertEqual(MonthlyObjective.objects.get(agent=self.agent).shops_registered, 8)
        self.assertEqual(JournalEntry.objects.filter(action='objective_set').count(), 2)

    def test_un_mois_passe_est_fige(self):
        passe = (self.mois - timedelta(days=1)).replace(day=1)
        r = self.fixer(self.partenaire.user, ESPACE, agent=str(self.agent.pk), shops_registered=5, month=passe.isoformat()[:7])
        self.assertEqual((r.status_code, r.data['code']), (400, 'mois_passe'))

    def test_l_agent_ne_fixe_rien(self):
        r = self.fixer(self.agent.user, ESPACE, agent=str(self.agent.pk), shops_registered=5)
        self.assertEqual(r.status_code, 403)

    def test_l_agent_d_un_autre_partenaire_est_introuvable(self):
        r = self.fixer(self.partenaire.user, ESPACE, agent=str(self.direct.pk), shops_registered=5)
        self.assertEqual((r.status_code, r.data['code']), (404, 'introuvable'))

    def test_l_administration_ne_fixe_pas_l_objectif_de_l_agent_d_un_partenaire(self):
        r = self.fixer(self.gerant, ADMIN, agent=str(self.agent.pk), shops_registered=5)
        self.assertEqual((r.status_code, r.data['code']), (403, 'objectif_du_partenaire'))

    def test_l_administration_fixe_un_partenaire_et_un_agent_direct(self):
        for corps in ({'partner': str(self.partenaire.pk)}, {'agent': str(self.direct.pk)}):
            r = self.fixer(self.gerant, ADMIN, shops_registered=4, shops_paying=1, **corps)
            self.assertEqual(r.status_code, 201, r.data)

    def test_un_partenaire_ferme_n_a_plus_d_objectif_a_tenir(self):
        services.fermer_partenaire(self.partenaire, motif='Contrôle', par=self.admin)
        with self.assertRaises(Refus) as ctx:
            objectifs.fixer_objectif(
                partenaire=self.partenaire, mois=self.mois, inscrites=3, payantes=1, par=self.admin, role=Role.ADMIN,
            )
        self.assertEqual(ctx.exception.payload['code'], 'partenaire_ferme')

    def test_une_cible_illisible(self):
        r = self.fixer(self.partenaire.user, ESPACE, agent=str(self.agent.pk), shops_registered='beaucoup')
        self.assertEqual((r.status_code, r.data['code']), (400, 'objectif_illisible'))


class RealiseTests(_Objectifs):
    def poser(self, **cibles):
        objectifs.fixer_objectif(
            agent=self.agent, mois=self.mois, inscrites=cibles.get('inscrites', 3), payantes=cibles.get('payantes', 1),
            par=self.partenaire.user, role=Role.PARTENAIRE,
        )

    def test_le_realise_suit_la_regle_de_credit(self):
        self.poser()
        self.boutique(paye=True)
        self.boutique()
        # Une boutique déjà inscrite et rattachée par l'administration n'est pas une inscription.
        self.boutique(source=Attribution.Source.ADMIN_ATTACH)
        p = objectifs.progression(agent=self.agent)
        self.assertEqual(p['done'], {'shops_registered': 2, 'shops_paying': 1})
        # Une boutique d'un agent compte aussi pour son partenaire.
        faits = objectifs.realises(partenaires=[self.partenaire.pk], premier=self.mois, dernier=self.mois)
        self.assertEqual(faits[('partner', str(self.partenaire.pk), self.mois)], (2, 1))

    def test_une_inscription_d_un_autre_mois_ne_compte_pas(self):
        self.poser()
        self.boutique(valid_from=il_y_a(70))
        self.assertEqual(objectifs.progression(agent=self.agent)['done']['shops_registered'], 0)

    def test_deux_cibles_a_zero_ne_sont_pas_un_objectif(self):
        self.poser(inscrites=0, payantes=0)
        self.assertIsNone(objectifs.progression(agent=self.agent))

    def test_les_tableaux_de_bord_portent_l_objectif(self):
        self.poser()
        self.boutique()
        r = self.en(self.agent.user).get('/api/v1/partners/espace/tableau-de-bord/')
        self.assertEqual(r.data['objective']['done']['shops_registered'], 1)
        r = self.en(self.partenaire.user).get('/api/v1/partners/espace/tableau-de-bord/')
        rangee = next(a for a in r.data['team'] if a['id'] == str(self.agent.pk))
        self.assertEqual(rangee['objective']['target']['shops_registered'], 3)


class LectureTests(_Objectifs):
    def test_chacun_lit_les_siens(self):
        MonthlyObjective.objects.create(agent=self.agent, month=self.mois, shops_registered=2, set_by_role='partenaire')
        MonthlyObjective.objects.create(agent=self.direct, month=self.mois, shops_registered=9, set_by_role='admin')
        MonthlyObjective.objects.create(partner=self.partenaire, month=self.mois, shops_registered=7, set_by_role='admin')
        ids = lambda r: {x['subject']['id'] for x in r.data['results']}  # noqa: E731
        self.assertEqual(ids(self.en(self.agent.user).get(ESPACE)), {str(self.agent.pk)})
        self.assertEqual(
            ids(self.en(self.partenaire.user).get(ESPACE)), {str(self.agent.pk), str(self.partenaire.pk)},
        )
        self.assertEqual(ids(self.en(self.gerant).get(ADMIN, {'agent': str(self.direct.pk)})), {str(self.direct.pk)})

    def test_un_mois_d_un_objectif_est_le_premier(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            MonthlyObjective.objects.create(agent=self.agent, month=date(2026, 12, 5), set_by_role='admin')
