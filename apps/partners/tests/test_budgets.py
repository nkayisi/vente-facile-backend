"""
Le coût des listes et des tableaux de bord ne grandit pas avec le nombre de lignes.

On mesure l'INVARIANT (même nombre de requêtes pour 2 lignes et pour 12), jamais
un nombre absolu qu'on relâcherait au premier champ ajouté. Avant le préchargement,
chaque partenaire interrogeait son code et ses conditions, chaque agent aussi.
"""
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.partners import services
from apps.partners.journal import Role
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, jour

User = get_user_model()


class _Budget(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        racine = User.objects.create_user(email='racine@bu.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        self.admin_plateforme = User.objects.create_user(email='admin@bu.test', password='x', first_name='Ad', last_name='Min')
        PlatformAdminService.grant(self.admin_plateforme, PlatformRole.SUPPORT, granted_by=racine)
        self.partenaire.user.must_change_password = False
        self.partenaire.user.save(update_fields=['must_change_password', 'updated_at'])

    def requetes(self, compte, chemin, params=None):
        client = APIClient()
        client.force_authenticate(user=compte)
        # Un premier appel paie ce qui se met en cache (profil d'administration,
        # réglages du module) : on mesure le second, celui qui ne dépend que des lignes.
        client.get(chemin, params or {})
        with CaptureQueriesContext(connection) as capture:
            reponse = client.get(chemin, params or {})
        self.assertEqual(reponse.status_code, 200, getattr(reponse, 'data', None))
        return len(capture)

    def partenaires(self, n):
        for _ in range(n):
            suf = uuid.uuid4().hex[:6]
            services.creer_partenaire(
                par=self.admin, email=f'p-{suf}@bu.test', first_name='P', last_name=suf,
                rate='10', contract_start=jour(-10), contract_end=jour(300),
            )

    def agents(self, n, partenaire=None):
        for _ in range(n):
            suf = uuid.uuid4().hex[:6]
            if partenaire is None:
                services.creer_agent(
                    partenaire=None, par=self.admin, role=Role.ADMIN, email=f'a-{suf}@bu.test',
                    first_name='A', last_name=suf, rate='5', contract_start=jour(-10), contract_end=jour(300),
                )
            else:
                services.creer_agent(
                    partenaire=partenaire, par=partenaire.user, role=Role.PARTENAIRE,
                    email=f'a-{suf}@bu.test', first_name='A', last_name=suf, rate='30',
                )


class ListesTests(_Budget):
    def test_la_liste_des_partenaires_ne_coute_pas_une_requete_par_ligne(self):
        self.partenaires(1)
        peu = self.requetes(self.admin_plateforme, '/api/v1/partners/admin/partenaires/')
        self.partenaires(10)
        beaucoup = self.requetes(self.admin_plateforme, '/api/v1/partners/admin/partenaires/')
        self.assertEqual(peu, beaucoup)

    def test_la_liste_des_agents_ne_coute_pas_une_requete_par_ligne(self):
        self.agents(1)
        peu = self.requetes(self.admin_plateforme, '/api/v1/partners/admin/agents/')
        self.agents(10)
        beaucoup = self.requetes(self.admin_plateforme, '/api/v1/partners/admin/agents/')
        self.assertEqual(peu, beaucoup)

    def test_les_agents_de_l_espace_ne_coutent_pas_une_requete_par_ligne(self):
        self.agents(1, partenaire=self.partenaire)
        peu = self.requetes(self.partenaire.user, '/api/v1/partners/espace/agents/')
        self.agents(10, partenaire=self.partenaire)
        beaucoup = self.requetes(self.partenaire.user, '/api/v1/partners/espace/agents/')
        self.assertEqual(peu, beaucoup)


class TableauxDeBordTests(_Budget):
    """Le coût d'un tableau de bord ne dépend pas du nombre de boutiques."""

    def boutiques(self, n):
        from apps.partners import evaluation
        from apps.partners.models import Attribution

        from ._monde import il_y_a

        for _ in range(n):
            org = self.etablissement(f'B {uuid.uuid4().hex[:4]}')
            Attribution.objects.create(
                organization=org, partner=self.partenaire, agent=self.agent,
                source=Attribution.Source.REGISTRATION, valid_from=il_y_a(10),
            )
            evaluation.evaluer_paiement(self.paiement(montant='50', paye_le=il_y_a(3), org=org).pk)

    def comparer(self, compte, chemin, params=None):
        self.boutiques(2)
        peu = self.requetes(compte, chemin, params)
        self.boutiques(10)
        beaucoup = self.requetes(compte, chemin, params)
        self.assertEqual(peu, beaucoup, f'{chemin} : {peu} requêtes pour 2 boutiques, {beaucoup} pour 12')

    def test_le_tableau_global(self):
        self.comparer(self.admin_plateforme, '/api/v1/partners/admin/tableau-de-bord/', {'periode': '12m'})

    def test_le_tableau_borne_a_un_partenaire(self):
        self.comparer(self.admin_plateforme, '/api/v1/partners/admin/tableau-de-bord/', {'partner': str(self.partenaire.pk)})

    def test_l_accueil_du_partenaire(self):
        self.comparer(self.partenaire.user, '/api/v1/partners/espace/tableau-de-bord/')

    def test_l_accueil_de_l_agent(self):
        self.agent.user.must_change_password = False
        self.agent.user.save(update_fields=['must_change_password', 'updated_at'])
        self.comparer(self.agent.user, '/api/v1/partners/espace/tableau-de-bord/')


class RelancesTests(_Budget):
    """La liste des boutiques à relancer ne coûte pas une requête par boutique."""

    def inactives(self, n):
        from apps.partners.models import Attribution

        from ._monde import il_y_a

        for _ in range(n):
            org = self.etablissement(f'R {uuid.uuid4().hex[:4]}')
            Attribution.objects.create(
                organization=org, partner=self.partenaire, agent=self.agent,
                source=Attribution.Source.REGISTRATION, valid_from=il_y_a(40),
            )

    def comparer(self, compte, chemin):
        self.inactives(2)
        peu = self.requetes(compte, chemin)
        self.inactives(10)
        beaucoup = self.requetes(compte, chemin)
        self.assertEqual(peu, beaucoup, f'{chemin} : {peu} requêtes pour 2 boutiques, {beaucoup} pour 12')

    def test_la_liste_de_l_administration(self):
        self.comparer(self.admin_plateforme, '/api/v1/partners/admin/a-relancer/')

    def test_la_liste_de_l_espace(self):
        self.comparer(self.partenaire.user, '/api/v1/partners/espace/a-relancer/')

    def test_le_tableau_global_avec_des_relances(self):
        self.comparer(self.admin_plateforme, '/api/v1/partners/admin/tableau-de-bord/')


class EstimationsTests(_Budget):
    """L'estimation ne coûte pas une requête par renouvellement."""

    def renouvelables(self, n):
        from datetime import timedelta

        from django.utils import timezone

        from apps.partners.models import Attribution
        from apps.subscriptions.models import Subscription

        from ._monde import il_y_a

        for _ in range(n):
            org = self.etablissement(f'S {uuid.uuid4().hex[:4]}')
            Attribution.objects.create(
                organization=org, partner=self.partenaire, agent=self.agent,
                source=Attribution.Source.REGISTRATION, valid_from=il_y_a(40),
            )
            maintenant = timezone.now()
            Subscription.objects.create(
                organization=org, plan=self.plan, status='active', currency='USD',
                current_period_start=maintenant - timedelta(days=20), current_period_end=maintenant + timedelta(days=5),
            )

    def comparer(self, compte, chemin):
        self.renouvelables(2)
        peu = self.requetes(compte, chemin)
        self.renouvelables(10)
        beaucoup = self.requetes(compte, chemin)
        self.assertEqual(peu, beaucoup, f'{chemin} : {peu} requêtes pour 2 boutiques, {beaucoup} pour 12')

    def test_l_accueil_du_partenaire(self):
        self.comparer(self.partenaire.user, '/api/v1/partners/espace/tableau-de-bord/')

    def test_le_tableau_global(self):
        self.comparer(self.admin_plateforme, '/api/v1/partners/admin/tableau-de-bord/')


class ObjectifsTests(_Budget):
    """Une liste d'objectifs de mois différents se chiffre en requêtes constantes."""

    def objectifs(self, n):
        from datetime import date

        from apps.partners.models import MonthlyObjective

        deja = MonthlyObjective.objects.filter(agent=self.agent).count()
        for i in range(deja, deja + n):
            MonthlyObjective.objects.create(
                agent=self.agent, month=date(2020 + i // 12, i % 12 + 1, 1), shops_registered=3, set_by_role='partenaire',
            )

    def test_la_liste_de_l_espace(self):
        self.objectifs(2)
        peu = self.requetes(self.partenaire.user, '/api/v1/partners/espace/objectifs/')
        self.objectifs(10)
        beaucoup = self.requetes(self.partenaire.user, '/api/v1/partners/espace/objectifs/')
        self.assertEqual(peu, beaucoup, f'{peu} requêtes pour 2 objectifs, {beaucoup} pour 12')
