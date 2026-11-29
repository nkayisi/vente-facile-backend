"""
Les boutiques à relancer : une raison par test, les bornes en jours de Kinshasa,
chacun ne voit que les siennes, et jamais un montant.

⚠ Les bornes se testent DES DEUX CÔTÉS (J-14 relancée, J-13 non) : un test qui
ne regarde qu'un côté passerait avec une borne décalée d'un jour.
"""
import uuid
from datetime import datetime, time, timedelta, timezone as tz

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import relances
from apps.partners.models import Attribution
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService
from apps.subscriptions.models import Subscription

from ._aide import AvecParrainage
from ._monde import Monde, il_y_a, jour

ESPACE = '/api/v1/partners/espace/a-relancer/'
ADMIN = '/api/v1/partners/admin/a-relancer/'
#: Ce qu'une ligne de relance montre : jamais un montant ni un nombre de ventes.
CLES = {'id', 'organization', 'since', 'reasons', 'trial_end', 'days_without_sale', 'subscription', 'usage'}


def a_minuit_kinshasa(decalage, heure=12):
    fuseau = timezone.get_default_timezone()
    return timezone.make_aware(datetime.combine(jour(decalage), time(hour=heure)), fuseau)


class _Relances(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])

    def boutique(self, *, agent=None, partenaire=None, depuis_jours=60):
        org = self.etablissement(f'Boutique {uuid.uuid4().hex[:4]}')
        Attribution.objects.create(
            organization=org, partner=partenaire if partenaire is not None else self.partenaire, agent=agent,
            source=Attribution.Source.REGISTRATION, valid_from=il_y_a(depuis_jours),
        )
        return org

    def vente(self, org, quand):
        from apps.sales.models import Sale

        vente = Sale.objects.create(organization=org, reference=f'VT-{uuid.uuid4().hex[:8]}', status='completed')
        Sale.objects.filter(pk=vente.pk).update(sale_date=quand)

    def abonnement(self, org, statut, *, fin_essai=None):
        maintenant = timezone.now()
        Subscription.objects.create(
            organization=org, plan=self.plan, status=statut, trial_end=fin_essai,
            current_period_start=maintenant - timedelta(days=10), current_period_end=maintenant + timedelta(days=20),
        )

    def lire(self, compte, chemin=ESPACE, **params):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client.get(chemin, params)

    def raisons(self, org, compte=None):
        r = self.lire(compte or self.partenaire.user)
        self.assertEqual(r.status_code, 200, r.data)
        return next((x['reasons'] for x in r.data if x['organization']['id'] == str(org.pk)), [])


class RaisonsTests(_Relances):
    def test_un_essai_qui_finit_sous_trois_jours(self):
        org = self.boutique()
        self.vente(org, il_y_a(1))
        self.abonnement(org, 'trial', fin_essai=a_minuit_kinshasa(3, heure=20))
        self.assertEqual(self.raisons(org), ['trial_ending'])

    def test_un_essai_qui_finit_dans_quatre_jours_attend(self):
        org = self.boutique()
        self.vente(org, il_y_a(1))
        self.abonnement(org, 'trial', fin_essai=a_minuit_kinshasa(4, heure=1))
        self.assertEqual(self.raisons(org), [])

    def test_un_retard_de_paiement(self):
        org = self.boutique()
        self.vente(org, il_y_a(1))
        self.abonnement(org, 'past_due')
        self.assertEqual(self.raisons(org), ['past_due'])

    def test_quatorze_jours_sans_vente_relance_treize_non(self):
        quatorze, treize = self.boutique(), self.boutique()
        self.vente(quatorze, a_minuit_kinshasa(-14, heure=22))
        self.vente(treize, a_minuit_kinshasa(-13, heure=1))
        self.assertEqual(self.raisons(quatorze), ['inactive'])
        self.assertEqual(self.raisons(treize), [])

    def test_le_jour_est_celui_de_kinshasa(self):
        # 23 h 30 UTC la veille du J-13 est déjà le J-13 à Kinshasa (UTC+1) : 13 jours, pas 14.
        org = self.boutique()
        veille = datetime.combine(jour(-14), time(23, 30), tzinfo=tz.utc)
        self.vente(org, veille)
        self.assertEqual(self.raisons(org), [])

    def test_une_boutique_qui_n_a_jamais_vendu_compte_depuis_son_rattachement(self):
        ancienne, recente = self.boutique(depuis_jours=20), self.boutique(depuis_jours=5)
        self.assertEqual(self.raisons(ancienne), ['inactive'])
        self.assertEqual(self.raisons(recente), [])

    def test_plusieurs_raisons_a_la_fois(self):
        org = self.boutique(depuis_jours=40)
        self.abonnement(org, 'past_due')
        self.assertEqual(self.raisons(org), ['past_due', 'inactive'])

    def test_une_boutique_qui_n_est_plus_rattachee_ne_se_relance_pas(self):
        org = self.boutique(depuis_jours=40)
        Attribution.objects.filter(organization=org).update(valid_to=il_y_a(1))
        self.assertEqual(self.raisons(org), [])


class OrdreEtPorteeTests(_Relances):
    def test_les_essais_d_abord_puis_les_retards_puis_l_inactivite_la_plus_longue(self):
        inactive_longue = self.boutique(depuis_jours=90)
        inactive_courte = self.boutique(depuis_jours=20)
        retard = self.boutique()
        self.vente(retard, il_y_a(1))
        self.abonnement(retard, 'past_due')
        essai_tard, essai_tot = self.boutique(), self.boutique()
        for org, j in ((essai_tard, 3), (essai_tot, 1)):
            self.vente(org, il_y_a(1))
            self.abonnement(org, 'trial', fin_essai=a_minuit_kinshasa(j))
        ordre = [x['organization']['id'] for x in self.lire(self.partenaire.user).data]
        self.assertEqual(ordre, [str(o.pk) for o in (essai_tot, essai_tard, retard, inactive_longue, inactive_courte)])

    def test_l_agent_ne_voit_que_les_siennes_sans_nom_d_agent(self):
        a_lui = self.boutique(agent=self.agent, depuis_jours=40)
        self.boutique(depuis_jours=40)
        lignes = self.lire(self.agent.user).data
        self.assertEqual([x['organization']['id'] for x in lignes], [str(a_lui.pk)])
        self.assertEqual(set(lignes[0]), CLES)

    def test_le_partenaire_voit_celles_de_ses_agents_et_qui_les_a_amenees(self):
        self.boutique(agent=self.agent, depuis_jours=40)
        lignes = self.lire(self.partenaire.user).data
        self.assertEqual(set(lignes[0]), CLES | {'agent'})
        self.assertEqual(lignes[0]['agent']['id'], str(self.agent.pk))

    def test_la_boutique_d_un_autre_est_invisible(self):
        from apps.partners import services

        autre, _ = services.creer_partenaire(
            par=self.admin, email=f'autre-{uuid.uuid4().hex[:6]}@vf.test', first_name='Ma', last_name='Ri',
            rate='10', contract_start=jour(-10), contract_end=jour(10),
        )
        org = self.boutique(partenaire=autre, depuis_jours=40)
        self.assertEqual(self.raisons(org), [])

    def test_une_seule_raison_se_filtre(self):
        org = self.boutique(depuis_jours=40)
        self.abonnement(org, 'past_due')
        self.boutique(depuis_jours=40)
        lignes = self.lire(self.partenaire.user, raison='past_due').data
        self.assertEqual([x['organization']['id'] for x in lignes], [str(org.pk)])
        self.assertEqual(self.lire(self.partenaire.user, raison='riche').status_code, 400)


class AdminTests(_Relances):
    def setUp(self):
        super().setUp()
        racine = self.admin
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        from django.contrib.auth import get_user_model

        self.support = get_user_model().objects.create_user(email=f'sup-{uuid.uuid4().hex[:6]}@vf.test', password='x')
        PlatformAdminService.grant(self.support, PlatformRole.SUPPORT, granted_by=racine)

    def test_le_support_lit_la_liste_paginee_avec_le_titulaire(self):
        self.boutique(agent=self.agent, depuis_jours=40)
        r = self.lire(self.support, ADMIN)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['count'], 1)
        ligne = r.data['results'][0]
        self.assertEqual(set(ligne), CLES | {'agent', 'partner'})
        self.assertEqual(ligne['partner']['id'], str(self.partenaire.pk))

    def test_bornee_a_un_agent(self):
        self.boutique(agent=self.agent, depuis_jours=40)
        self.boutique(depuis_jours=40)
        self.assertEqual(self.lire(self.support, ADMIN, agent=str(self.agent.pk)).data['count'], 1)

    def test_le_tableau_de_bord_compte_les_relances(self):
        self.boutique(depuis_jours=40)
        r = self.lire(self.partenaire.user, '/api/v1/partners/espace/tableau-de-bord/')
        self.assertEqual(r.data['relances']['count'], 1)
        r = self.lire(self.support, '/api/v1/partners/admin/tableau-de-bord/')
        self.assertEqual(r.data['relances']['count'], 1)
        self.assertIn('partner', r.data['relances']['top'][0])


class ConditionsPartageesTests(TestCase):
    def test_chaque_raison_a_son_annotation(self):
        self.assertEqual(set(relances.CHAMP_DE_RAISON), set(relances.RAISONS))
