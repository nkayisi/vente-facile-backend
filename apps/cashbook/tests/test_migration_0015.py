"""
`cashbook/0015` sur de vraies lignes : l'entrepôt figé avant la suppression.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUE CES TESTS GARDENT, ET POURQUOI IL FAUT LE HARNAIS POUR LE VOIR.      │
│                                                                              │
│ Une base de test est VIDE : le corps d'un `RunPython` qui boucle sur         │
│ `objects.all()` ne s'y exécute jamais, et la suite reste verte quoi qu'il    │
│ contienne. C'est ainsi qu'une migration a arrêté la production le 9          │
│ novembre. Ici le harnais recule la base, pose une ligne par chemin de        │
│ rattachement, puis applique la migration et lit ce qu'elle a écrit.          │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from datetime import datetime, timezone as tz
from decimal import Decimal

import importlib
from unittest import mock

from django.test import SimpleTestCase

from apps.core.tests.migrations_harness import MigrationDataTestCase

D = Decimal
QUAND = datetime(2026, 1, 1, tzinfo=tz.utc)


class RattachementDesMouvementsTests(MigrationDataTestCase):
    migrate_from = ('cashbook', '0014_entrepot_du_mouvement')
    migrate_to = ('cashbook', '0015_rattacher_les_mouvements')
    # La migration qui retire la caisse (`sales.0029`) en dépend.
    defaire_les_dependants = True

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        Branch = apps.get_model('organizations', 'Branch')
        Warehouse = apps.get_model('inventory', 'Warehouse')
        Register = apps.get_model('sales', 'Register')
        RegisterSession = apps.get_model('sales', 'RegisterSession')
        Sale = apps.get_model('sales', 'Sale')
        Expense = apps.get_model('cashbook', 'Expense')
        ExpenseCategory = apps.get_model('cashbook', 'ExpenseCategory')
        CashMovement = apps.get_model('cashbook', 'CashMovement')
        User = apps.get_model('users', 'User')

        org = Organization.objects.create(name='Boutique', slug='boutique')
        caissier = User.objects.create(email='caissier@migration.test')
        self.depot_vente = Warehouse.objects.create(
            organization=org, code='W-VENTE', name='Dépôt de la vente')
        self.depot_depense = Warehouse.objects.create(
            organization=org, code='W-DEP', name='Dépôt de la dépense')
        self.depot_caisse = Warehouse.objects.create(
            organization=org, code='W-CAISSE', name='Dépôt du comptoir')

        succursale = Branch.objects.create(
            organization=org, code='B-1', name='Siège', is_main=True)
        comptoir = Register.objects.create(
            organization=org, branch=succursale, code='REG-1', name='Comptoir',
            warehouse=self.depot_caisse)
        session = RegisterSession.objects.create(
            organization=org, register=comptoir, status='closed', opened_at=QUAND,
            opened_by=caissier)
        vente = Sale.objects.create(
            organization=org, reference='VT-1', warehouse=self.depot_vente,
            subtotal=D('10'), total=D('10'), sale_date=QUAND)
        categorie = ExpenseCategory.objects.create(organization=org, name='Loyer')
        depense = Expense.objects.create(
            organization=org, reference='DEP-1', category=categorie,
            description='Loyer de janvier', warehouse=self.depot_depense,
            amount=D('5'), expense_date=QUAND.date())

        def mouvement(reference, **liens):
            return CashMovement.objects.create(
                organization=org, reference=reference, direction='in',
                movement_type='other_in', amount=D('1'), description='x',
                movement_date=QUAND, **liens,
            ).pk

        self.par_vente = mouvement('MC-1', sale=vente)
        self.par_depense = mouvement('MC-2', expense=depense)
        self.par_session = mouvement('MC-3', session=session)
        # ⚠ Rien ne le rattache : une opération d'ÉTABLISSEMENT, qui doit le rester.
        self.sans_rien = mouvement('MC-4')
        # La cascade a un ORDRE : la vente l'emporte sur la session.
        self.les_deux = mouvement('MC-5', sale=vente, session=session)

        # ┌────────────────────────────────────────────────────────────────────┐
        # │ LES DEUX CAS QUI FAISAIENT BOUCLER LA MIGRATION.                   │
        # │                                                                    │
        # │ La source EXISTE, et elle n'a PAS d'entrepôt. Le `MC-4` ci-dessus  │
        # │ n'en dit rien : ses trois liens étant nuls, il n'entre dans AUCUNE │
        # │ des trois passes. Ceux-ci y entrent, et c'est toute la différence - │
        # │ une charge d'établissement payée hors de tout tiroir, une vente    │
        # │ ancienne sans dépôt.                                               │
        # │                                                                    │
        # │ ⚠ LE TROISIÈME CHEMIN N'A PAS DE CAS, ET C'EST MESURÉ :            │
        # │   `registers.warehouse_id` est NOT NULL en base, donc un comptoir  │
        # │   désigne toujours un dépôt et la passe des sessions ne peut pas   │
        # │   rencontrer de source sans entrepôt. Sa clause de filtre est une  │
        # │   CEINTURE : elle ne mord pas aujourd'hui, et elle protège le jour │
        # │   où la colonne deviendrait nullable. Ne pas écrire de fixture     │
        # │   pour elle : un `Register(warehouse=None)` lève une IntegrityError│
        # │   et le test échouerait pour une raison qui n'est pas la sienne.   │
        # └────────────────────────────────────────────────────────────────────┘
        charge = Expense.objects.create(
            organization=org, reference='DEP-2', category=categorie,
            description="Loyer du siège, hors de tout tiroir", warehouse=None,
            amount=D('7'), expense_date=QUAND.date())
        vente_ancienne = Sale.objects.create(
            organization=org, reference='VT-2', warehouse=None,
            subtotal=D('3'), total=D('3'), sale_date=QUAND)

        self.charge_etablissement = mouvement('MC-6', expense=charge)
        self.vente_sans_depot = mouvement('MC-7', sale=vente_ancienne)

        # ⚠ `updated_at` est `auto_now` : il ne se POSE pas, il se relève.
        #   C'est sa valeur d'AVANT la migration qu'il faut garder, sans quoi
        #   on comparerait à une heure qu'aucune écriture n'a produite.
        self.horodatages = dict(
            CashMovement.objects.values_list('pk', 'updated_at'))

    # ------------------------------------------------------------------ cas

    def _mouvements(self):
        return self.apps_apres.get_model('cashbook', 'CashMovement').objects

    def test_chaque_chemin_pose_son_depot(self):
        lire = lambda pk: self._mouvements().get(pk=pk).warehouse_id
        self.assertEqual(lire(self.par_vente), self.depot_vente.pk)
        self.assertEqual(lire(self.par_depense), self.depot_depense.pk)
        self.assertEqual(lire(self.par_session), self.depot_caisse.pk)

    def test_la_vente_l_emporte_sur_la_session(self):
        # L'ordre de la cascade qu'on remplace : la pièce avant le tiroir.
        self.assertEqual(
            self._mouvements().get(pk=self.les_deux).warehouse_id, self.depot_vente.pk)

    def test_un_mouvement_que_rien_ne_rattache_reste_sans_depot(self):
        # Un apport sans tiroir appartient à l'établissement, pas à un dépôt :
        # lui en inventer un le ferait entrer dans le livre d'un gérant.
        self.assertIsNone(self._mouvements().get(pk=self.sans_rien).warehouse_id)

    def test_l_horodatage_ne_bouge_pas(self):
        # ⚠ LE TEST QUI GARDE LA DÉCISION CONTRE-INTUITIVE.
        #   `cash_movements` pagine sur `(updated_at, id)` : le toucher ferait
        #   re-tirer tout l'historique de caisse sur chaque terminal du parc.
        #   C'est pourquoi la migration n'emploie PAS `bulk_update_rows`.
        for pk in (self.par_vente, self.par_depense, self.par_session):
            self.assertEqual(
                self._mouvements().get(pk=pk).updated_at, self.horodatages[pk])

    def test_une_source_sans_depot_laisse_le_mouvement_sans_depot(self):
        """Et surtout : la migration TERMINE.

        Sur le filtre d'origine, ces trois lignes étaient sélectionnées,
        réécrites à NULL, comptées parmi les lignes touchées, puis retrouvées
        au paquet suivant : mesuré sur la base de développement, 2 076 tours en
        trois secondes pour quatre lignes. `touchees == 0` ne pouvait pas le
        voir - PostgreSQL compte une réécriture à l'identique. Si ce test est
        atteint, c'est que la boucle a rendu la main.
        """
        lire = lambda pk: self._mouvements().get(pk=pk).warehouse_id
        self.assertIsNone(lire(self.charge_etablissement))
        self.assertIsNone(lire(self.vente_sans_depot))

    def test_elle_se_rejoue_sans_rien_changer(self):
        from django.db.migrations.executor import MigrationExecutor
        from django.db import connection

        migration = MigrationExecutor(connection).loader.get_migration(
            'cashbook', '0015_rattacher_les_mouvements')
        rattacher = migration.operations[0].code
        rattacher(self.apps_apres, None)
        self.assertEqual(
            self._mouvements().get(pk=self.par_vente).warehouse_id, self.depot_vente.pk)
        self.assertIsNone(self._mouvements().get(pk=self.sans_rien).warehouse_id)


class LesFiltresNeDemandentQueLEcrivableTests(SimpleTestCase):
    """┌──────────────────────────────────────────────────────────────────────┐
       │ LE GARDE-FOU QUI NOMME LA RÉGRESSION, ET QUI NE BOUCLE JAMAIS.      │
       │                                                                      │
       │ Le test de comportement ci-dessus garde la règle, mais il doit       │
       │ APPLIQUER la migration pour le faire : si quelqu'un retire une       │
       │ clause, c'est la borne de `_remplir` qui le sauve d'une suite qui ne │
       │ rendrait pas la main. Celui-ci lit les filtres que `rattacher` PASSE │
       │ réellement, sans toucher la base ni évaluer une requête, et dit en   │
       │ une milliseconde lequel des trois chemins a perdu sa clause.         │
       │                                                                      │
       │ Il ne RECOPIE pas les filtres : il les capture. Une copie dériverait.│
       └──────────────────────────────────────────────────────────────────────┘
    """

    def _filtres_passes(self):
        """Les trois filtres, capturés sans qu'aucune requête ne parte."""
        module = importlib.import_module(
            'apps.cashbook.migrations.0015_rattacher_les_mouvements')
        captures = []
        # ⚠ Un registre FACTICE, jamais `django.apps.apps` : les modèles de la
        #   caisse (`RegisterSession`) n'existent plus dans le registre vivant
        #   depuis `sales/0029`, et `_remplir` est neutralisé de toute façon,
        #   donc aucun modèle ne sert qu'à construire ses sous-requêtes.
        with mock.patch.object(
            module, '_remplir',
            side_effect=lambda _modele, _sous_requete, filtre: captures.append(filtre),
        ):
            module.rattacher(mock.MagicMock(), None)
        return captures

    def test_chaque_chemin_exige_une_source_qui_porte_un_depot(self):
        attendus = {
            'sale_id': 'sale__warehouse_id__isnull',
            'expense_id': 'expense__warehouse_id__isnull',
            'session_id': 'session__register__warehouse_id__isnull',
        }
        filtres = self._filtres_passes()
        self.assertEqual(len(filtres), 3, "les trois passes de la cascade")

        for filtre in filtres:
            lien = next(c for c in filtre if c.endswith('_id__isnull'))
            clause = attendus[lien.removesuffix('__isnull')]
            self.assertIn(
                clause, filtre,
                f"La passe « {lien} » sélectionnerait une ligne qu'elle ne peut "
                f"pas écrire : il lui manque `{clause}: False`, et elle "
                f"bouclerait sur toute source sans entrepôt.",
            )
            self.assertIs(
                filtre[clause], False,
                f"`{clause}` doit valoir False : on ne demande que l'écrivable.",
            )
