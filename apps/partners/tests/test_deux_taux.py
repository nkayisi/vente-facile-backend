"""
Les deux taux d'une ligne de conditions (abonnements, matériel) : qui les pose,
et ce qu'une modification garde.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE CLÉ ABSENTE GARDE LE TAUX EN VIGUEUR, UN `null` LE RETIRE.              │
│                                                                              │
│ Chaque changement crée une ligne de conditions COMPLÈTE. Un formulaire ou un │
│ client qui n'envoie que le taux des abonnements effacerait sinon le taux du  │
│ matériel, sans un mot : la commission du matériel s'arrêterait, et personne  │
│ ne saurait pourquoi.                                                         │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from apps.partners import services
from apps.partners.journal import Role
from apps.partners.refus import Refus
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, jour


class DeuxTauxServiceTests(Monde, TestCase):
    def setUp(self):
        self.construire_le_monde()

    def test_changer_le_taux_abonnement_garde_le_taux_materiel(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate='25', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        c = services.conditions_courantes(self.partenaire)
        self.assertEqual((c.rate, c.equipment_rate), (Decimal('25'), Decimal('10')))

    def test_un_null_explicite_retire_le_taux(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate=None, contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        c = services.conditions_courantes(self.partenaire)
        self.assertEqual((c.rate, c.equipment_rate), (None, Decimal('10')))

    def test_un_partenaire_sans_aucun_taux_est_refuse(self):
        with self.assertRaises(Refus) as e:
            services.nouvelles_conditions_partenaire(
                self.partenaire, rate=None, contract_start=jour(-400), contract_end=jour(400), par=self.admin,
            )
        self.assertEqual(e.exception.payload['code'], 'aucun_taux')

    def test_rien_ne_change_si_les_deux_taux_sont_les_memes(self):
        avant = self.partenaire.terms.count()
        services.nouvelles_conditions_partenaire(
            self.partenaire, contract_start=services.conditions_courantes(self.partenaire).contract_start,
            contract_end=services.conditions_courantes(self.partenaire).contract_end, par=self.admin,
        )
        self.assertEqual(self.partenaire.terms.count(), avant)

    def test_la_part_materiel_exige_un_taux_materiel_du_partenaire(self):
        with self.assertRaises(Refus) as e:
            services.nouvelles_conditions_agent(
                self.agent, equipment_rate='50', par=self.partenaire.user, role=Role.PARTENAIRE,
            )
        self.assertEqual(e.exception.payload['code'], 'sans_taux_materiel')

    def test_la_part_materiel_est_permise_des_que_le_partenaire_a_un_taux_materiel(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        services.nouvelles_conditions_agent(self.agent, equipment_rate='50', par=self.partenaire.user, role=Role.PARTENAIRE)
        c = services.conditions_courantes(self.agent)
        self.assertEqual((c.rate, c.equipment_rate), (Decimal('40'), Decimal('50')), 'La part abonnement est gardée.')

    def test_la_part_abonnement_exige_un_taux_abonnement_du_partenaire(self):
        """La règle du matériel vaut pour les abonnements : chacun des deux taux
        du partenaire est facultatif, et une part de rien ne rapporte rien."""
        services.nouvelles_conditions_partenaire(
            self.partenaire, rate=None, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400),
            par=self.admin,
        )
        with self.assertRaises(Refus) as e:
            services.nouvelles_conditions_agent(self.agent, rate='30', par=self.partenaire.user, role=Role.PARTENAIRE)
        self.assertEqual(e.exception.payload['code'], 'sans_taux_abonnement')
        # Garder la part déjà accordée reste permis : seule une part qui change se vérifie.
        services.nouvelles_conditions_agent(
            self.agent, equipment_rate='50', par=self.partenaire.user, role=Role.PARTENAIRE,
        )
        c = services.conditions_courantes(self.agent)
        self.assertEqual((c.rate, c.equipment_rate), (Decimal('40'), Decimal('50')))

    def test_l_agent_d_un_partenaire_peut_n_avoir_aucune_part(self):
        services.nouvelles_conditions_agent(self.agent, rate=None, par=self.partenaire.user, role=Role.PARTENAIRE)
        c = services.conditions_courantes(self.agent)
        self.assertEqual((c.rate, c.equipment_rate), (None, None))

    def test_un_agent_direct_sans_aucun_taux_est_refuse(self):
        with self.assertRaises(Refus) as e:
            services.nouvelles_conditions_agent(
                self.direct, rate=None, contract_start=jour(-400), contract_end=jour(400),
                par=self.admin, role=Role.ADMIN,
            )
        self.assertEqual(e.exception.payload['code'], 'aucun_taux')

    def test_le_journal_n_ecrit_jamais_le_texte_none(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        from apps.partners.models import JournalEntry

        entree = JournalEntry.objects.filter(target_id=str(self.partenaire.pk)).order_by('-created_at').first()
        self.assertIsNone(entree.before['equipment_rate'])
        self.assertEqual(Decimal(entree.after['equipment_rate']), Decimal('10'))


class DeuxTauxApiTests(Monde, AvecParrainage, TestCase):
    """Par l'API : le dialogue qui n'envoie qu'un taux ne fait pas perdre l'autre."""

    def setUp(self):
        super().setUp()
        self.construire_le_monde()
        racine = type(self.admin).objects.create_user(email='racine-deux-taux@pa.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        PlatformAdminService.grant(self.admin, PlatformRole.SUPER_ADMIN, granted_by=racine)
        cache.clear()
        self.client = APIClient()

    def test_le_dialogue_des_conditions_garde_le_taux_qu_il_n_envoie_pas(self):
        self.client.force_authenticate(self.admin)
        url = f'/api/v1/partners/admin/partenaires/{self.partenaire.pk}/conditions/'
        debut, fin = jour(-400).isoformat(), jour(400).isoformat()
        r = self.client.post(url, {'equipment_rate': '10', 'contract_start': debut, 'contract_end': fin}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        r = self.client.post(url, {'rate': '30', 'contract_start': debut, 'contract_end': fin}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['rate'], r.data['equipment_rate']), ('30.00', '10.00'))

    def test_la_part_de_l_agent_garde_celle_qu_elle_n_envoie_pas(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        self.client.force_authenticate(self.partenaire.user)
        url = f'/api/v1/partners/espace/agents/{self.agent.pk}/part/'
        r = self.client.post(url, {'equipment_share': '50'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['share'], r.data['equipment_share']), ('40.00', '50.00'))
        r = self.client.post(url, {'share': '30'}, format='json')
        self.assertEqual((r.data['share'], r.data['equipment_share']), ('30.00', '50.00'))

    def test_un_partenaire_sans_taux_materiel_ne_donne_pas_de_part_materiel(self):
        self.client.force_authenticate(self.partenaire.user)
        r = self.client.post(f'/api/v1/partners/espace/agents/{self.agent.pk}/part/', {'equipment_share': '50'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['code'], 'sans_taux_materiel')
