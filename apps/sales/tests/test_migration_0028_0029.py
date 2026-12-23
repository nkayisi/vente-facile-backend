"""
`sales/0028` et `0029` sur de vraies lignes : la caisse part, l'entrepôt reste.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE VENTE QUI NE PORTAIT QUE SA CAISSE NE DOIT PAS PERDRE SON DÉPÔT.        │
│                                                                              │
│ `Sale.warehouse` est nullable (les ventes anciennes). Une vente que seule    │
│ sa caisse rattachait à un dépôt serait sortie du périmètre de son gérant à   │
│ l'instant où la colonne `register` disparaît, sans que rien ne le signale.   │
│ `0028` la rattache AVANT ; `0029` supprime ensuite sans rien perdre.         │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from django.core.exceptions import FieldDoesNotExist
from django.db import connection

from apps.core.tests.migrations_harness import MigrationDataTestCase


class RattrapageDesVentesTests(MigrationDataTestCase):
    migrate_from = ('sales', '0027_devis_entrepot_et_une_session_par_personne')
    migrate_to = ('sales', '0028_rattacher_les_ventes_a_leur_depot')

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        Branch = apps.get_model('organizations', 'Branch')
        Warehouse = apps.get_model('inventory', 'Warehouse')
        Register = apps.get_model('sales', 'Register')
        Sale = apps.get_model('sales', 'Sale')

        org = Organization.objects.create(name='Boutique', slug='boutique-0028')
        branche = Branch.objects.create(organization=org, name='Principale', code='B1')
        self.depot_caisse = Warehouse.objects.create(
            organization=org, name='Dépôt de la caisse', code='WH-A', branch=branche)
        self.autre_depot = Warehouse.objects.create(
            organization=org, name='Autre dépôt', code='WH-B', branch=branche)
        caisse = Register.objects.create(
            organization=org, branch=branche, warehouse=self.depot_caisse,
            name='Caisse', code='REG-1')

        # Ne portait que sa caisse.
        self.par_la_caisse = Sale.objects.create(
            organization=org, reference='VT-1', register=caisse)
        # Portait déjà son dépôt, différent de celui de la caisse : jamais réécrit.
        self.deja_posee = Sale.objects.create(
            organization=org, reference='VT-2', register=caisse,
            warehouse=self.autre_depot)
        # Ni caisse ni dépôt : une vente ancienne, elle le reste.
        self.sans_rien = Sale.objects.create(organization=org, reference='VT-3')

    def _depot(self, vente):
        Sale = self.apps_apres.get_model('sales', 'Sale')
        return Sale.objects.get(pk=vente.pk).warehouse_id

    def test_la_caisse_rattache_ce_que_rien_d_autre_ne_rattachait(self):
        self.assertEqual(self._depot(self.par_la_caisse), self.depot_caisse.pk)

    def test_un_depot_deja_pose_n_est_jamais_reecrit(self):
        self.assertEqual(self._depot(self.deja_posee), self.autre_depot.pk)

    def test_une_vente_ancienne_sans_caisse_reste_sans_depot(self):
        self.assertIsNone(self._depot(self.sans_rien))


class SuppressionDeLaCaisseTests(MigrationDataTestCase):
    migrate_from = ('sales', '0028_rattacher_les_ventes_a_leur_depot')
    migrate_to = ('sales', '0029_retirer_la_caisse')

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        Branch = apps.get_model('organizations', 'Branch')
        Warehouse = apps.get_model('inventory', 'Warehouse')
        User = apps.get_model('users', 'User')
        Register = apps.get_model('sales', 'Register')
        Session = apps.get_model('sales', 'RegisterSession')
        Balance = apps.get_model('sales', 'RegisterSessionCurrencyBalance')
        Sale = apps.get_model('sales', 'Sale')

        org = Organization.objects.create(name='Boutique', slug='boutique-0029')
        branche = Branch.objects.create(organization=org, name='Principale', code='B1')
        self.depot = Warehouse.objects.create(
            organization=org, name='Dépôt', code='WH-A', branch=branche)
        caissier = User.objects.create(email='caissier-0029@test.vf')
        caisse = Register.objects.create(
            organization=org, branch=branche, warehouse=self.depot,
            name='Caisse', code='REG-1')
        session = Session.objects.create(
            organization=org, register=caisse, opened_by=caissier)
        Balance.objects.create(
            organization=org, session=session, currency='CDF')
        self.vente = Sale.objects.create(
            organization=org, reference='VT-9', register=caisse, session=session,
            warehouse=self.depot)

    def test_les_trois_tables_ont_disparu(self):
        with connection.cursor() as c:
            tables = set(connection.introspection.table_names(c))
        for nom in ('registers', 'register_sessions',
                    'register_session_currency_balances'):
            self.assertNotIn(nom, tables)

    def test_la_vente_survit_avec_son_depot(self):
        Sale = self.apps_apres.get_model('sales', 'Sale')
        vente = Sale.objects.get(pk=self.vente.pk)
        self.assertEqual(vente.warehouse_id, self.depot.pk)

    def test_la_vente_ne_porte_plus_ni_caisse_ni_session(self):
        Sale = self.apps_apres.get_model('sales', 'Sale')
        for champ in ('register', 'session'):
            with self.assertRaises(FieldDoesNotExist, msg=champ):
                Sale._meta.get_field(champ)
