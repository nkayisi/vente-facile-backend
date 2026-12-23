"""
`organizations/0011` sur de vraies lignes : la permission de la caisse retirée.

Si elle restait, le web renverrait la liste existante du membre et les
validateurs répondraient « Permissions invalides » : le marchand ne pourrait
plus modifier ses droits.
"""
from datetime import datetime, timezone as tz

from apps.core.tests.migrations_harness import MigrationDataTestCase

ANCIEN = datetime(2026, 1, 1, tzinfo=tz.utc)
RETIRE = 'sales.manage_registers'


class RetraitDeLaPermissionDeCaisseTests(MigrationDataTestCase):
    migrate_from = ('organizations', '0010_consultation_tous_entrepots')
    migrate_to = ('organizations', '0011_retrait_permission_caisse')

    def preparer(self, apps):
        User = apps.get_model('users', 'User')
        Organization = apps.get_model('organizations', 'Organization')
        Membership = apps.get_model('organizations', 'OrganizationMembership')
        org = Organization.objects.create(name='Retrait', slug='retrait')

        def membre(email, accordees):
            utilisateur = User.objects.create(email=email)
            return Membership.objects.create(
                user=utilisateur, organization=org, role='manager',
                extra_permissions=accordees,
            )

        self.avec = membre('avec@retrait.vf', [RETIRE, 'stock.adjust'])
        self.seule = membre('seule@retrait.vf', [RETIRE])
        self.sans = membre('sans@retrait.vf', ['stock.adjust'])
        self.vide = membre('vide@retrait.vf', [])
        Membership.objects.update(updated_at=ANCIEN)

    def _relire(self, membre):
        Membership = self.apps_apres.get_model('organizations', 'OrganizationMembership')
        return Membership.objects.get(pk=membre.pk)

    def test_le_code_retire_part_les_autres_droits_restent(self):
        self.assertEqual(self._relire(self.avec).extra_permissions, ['stock.adjust'])
        self.assertEqual(self._relire(self.seule).extra_permissions, [])

    def test_un_membre_qui_ne_le_portait_pas_n_est_pas_touche(self):
        for membre, attendu in ((self.sans, ['stock.adjust']), (self.vide, [])):
            relu = self._relire(membre)
            self.assertEqual(relu.extra_permissions, attendu)
            self.assertEqual(relu.updated_at, ANCIEN, "ligne réécrite sans raison")

    def test_une_ligne_touchee_bouge_pour_le_tirage(self):
        self.assertGreater(self._relire(self.avec).updated_at, ANCIEN)
