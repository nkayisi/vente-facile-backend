"""
`cashbook/0017` sur de vraies lignes : l'entrepôt posé AVANT que la session parte.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN MOUVEMENT SANS ENTREPÔT SORT DU PÉRIMÈTRE DE SON GÉRANT, EN SILENCE.     │
│                                                                              │
│ `0015` a posé l'entrepôt de chaque mouvement existant ; un terminal resté    │
│ sur l'ancienne version a pu en créer d'autres depuis, que seule la session   │
│ rattachait. Retirer la session sans les reprendre les ferait disparaître du  │
│ livre de caisse de leur gérant, et rien ne le signalerait.                   │
│                                                                              │
│ Ces tests posent des retardataires de chaque nature, et les migrent. La      │
│ répétition sur une copie de la base de dev a d'ailleurs trouvé, avant eux,   │
│ que remplir puis retirer la colonne dans UNE migration échoue sur            │
│ PostgreSQL : c'est pourquoi `0017` et `0018` sont deux migrations.           │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ `defaire_les_dependants` : `sales/0029` supprime `RegisterSession`, donc
  dépend de `cashbook/0018`, donc de celle-ci. Le harnais la défait en reculant.
"""
from datetime import datetime, timezone as tz
from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist

from apps.core.tests.migrations_harness import MigrationDataTestCase

D = Decimal
ANCIEN = datetime(2026, 1, 1, tzinfo=tz.utc)


def _mouvement(apps, org, ref, **liens):
    return apps.get_model('cashbook', 'CashMovement').objects.create(
        organization=org, reference=ref, direction='in', movement_type='other_in',
        amount=D('10.00'), currency='CDF', description='essai',
        movement_date=ANCIEN, **liens,
    )


class RattrapageDesMouvementsTests(MigrationDataTestCase):
    migrate_from = ('cashbook', '0016_comptage_de_caisse')
    migrate_to = ('cashbook', '0017_rattacher_les_retardataires')
    defaire_les_dependants = True

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        Branch = apps.get_model('organizations', 'Branch')
        Warehouse = apps.get_model('inventory', 'Warehouse')
        User = apps.get_model('users', 'User')
        Register = apps.get_model('sales', 'Register')
        Session = apps.get_model('sales', 'RegisterSession')
        Sale = apps.get_model('sales', 'Sale')

        org = Organization.objects.create(name='Boutique', slug='boutique-0017')
        branche = Branch.objects.create(organization=org, name='Principale', code='B1')
        self.depot_caisse = Warehouse.objects.create(
            organization=org, name='Dépôt de la caisse', code='WH-A', branch=branche)
        self.autre_depot = Warehouse.objects.create(
            organization=org, name='Autre dépôt', code='WH-B', branch=branche)
        caissier = User.objects.create(email='caissier-0017@test.vf')
        caisse = Register.objects.create(
            organization=org, branch=branche, warehouse=self.depot_caisse,
            name='Caisse', code='REG-1')
        session = Session.objects.create(
            organization=org, register=caisse, opened_by=caissier)
        vente = Sale.objects.create(
            organization=org, reference='VT-0017', warehouse=self.autre_depot)

        # Retardataire pur : la session SEULE le rattache.
        self.par_la_session = _mouvement(apps, org, 'MC-1', session=session)
        # Déjà posé, sur un AUTRE dépôt que celui de la caisse : jamais réécrit.
        self.deja_pose = _mouvement(
            apps, org, 'MC-2', session=session, warehouse=self.autre_depot)
        # La vente passe AVANT la session, comme dans la cascade qu'on remplace.
        self.par_la_vente = _mouvement(apps, org, 'MC-3', session=session, sale=vente)
        # Aucune source : une opération d'établissement, elle le reste.
        self.sans_source = _mouvement(apps, org, 'MC-4')

        Mouvement = apps.get_model('cashbook', 'CashMovement')
        Mouvement.objects.update(updated_at=ANCIEN)

    def _depot(self, mouvement):
        Mouvement = self.apps_apres.get_model('cashbook', 'CashMovement')
        return Mouvement.objects.get(pk=mouvement.pk).warehouse_id

    def test_la_session_rattache_ce_que_rien_d_autre_ne_rattachait(self):
        self.assertEqual(self._depot(self.par_la_session), self.depot_caisse.pk)

    def test_un_entrepot_deja_pose_n_est_jamais_reecrit(self):
        self.assertEqual(self._depot(self.deja_pose), self.autre_depot.pk)

    def test_la_vente_passe_avant_la_session(self):
        self.assertEqual(self._depot(self.par_la_vente), self.autre_depot.pk)

    def test_une_operation_d_etablissement_reste_sans_depot(self):
        self.assertIsNone(self._depot(self.sans_source))

    def test_l_horodatage_ne_bouge_pas(self):
        """Le toucher ferait re-tirer tout l'historique de caisse sur chaque terminal."""
        Mouvement = self.apps_apres.get_model('cashbook', 'CashMovement')
        for m in Mouvement.objects.all():
            self.assertEqual(m.updated_at, ANCIEN, m.reference)


class RetraitDeLaSessionTests(MigrationDataTestCase):
    migrate_from = ('cashbook', '0017_rattacher_les_retardataires')
    migrate_to = ('cashbook', '0018_retirer_la_session')
    defaire_les_dependants = True

    def test_le_champ_n_existe_plus(self):
        Mouvement = self.apps_apres.get_model('cashbook', 'CashMovement')
        with self.assertRaises(FieldDoesNotExist):
            Mouvement._meta.get_field('session')
