"""
L'entrepôt d'un mouvement de caisse : une colonne, puis la pièce qui le porte.

┌──────────────────────────────────────────────────────────────────────────────┐
│ C'EST CE QUI TIENT LE CLOISONNEMENT DU LIVRE DE CAISSE.                     │
│                                                                              │
│ Le périmètre du livre se lisait par trois jointures, dont la SESSION - c'est │
│ par elle qu'un apport saisi au comptoir trouvait son dépôt. La caisse ayant  │
│ disparu, la colonne `CashMovement.warehouse` la remplace : sans elle, le     │
│ livre cesserait d'être cloisonné, ce que le retrait des caisses ne doit en   │
│ aucun cas coûter. Ces tests fixent, ligne par ligne, ce qu'un gérant voit.   │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Le demandeur est un GÉRANT : un propriétaire sort du périmètre en amont et ne
  prouverait rien.
"""
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from apps.cashbook.entrepot import (
    dans_les_entrepots,
    entrepot_a_la_saisie,
    entrepot_du_mouvement,
    entrepot_par_defaut,
    expression_entrepot,
    sans_entrepot,
)
from apps.cashbook.models import CashMovement, Expense, ExpenseCategory
from apps.core.warehouse_scope import LECTURE, TOUT, filter_cash_movement_queryset
from apps.inventory.models import Warehouse
from apps.sales.models import Sale
from apps.sales.tests._helpers import make_org_with_users

D = Decimal


class LeLivreEstCloisonneParEntrepotTests(TestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.gerant = self.d['manager']
        self.depot = self.d['warehouse']
        self.ailleurs = Warehouse.objects.create(
            organization=self.org, code='W-AILLEURS', name='Un autre dépôt')

        self.vente = Sale.objects.create(
            organization=self.org, reference='VT-E1', warehouse=self.depot,
            subtotal=D('10'), total=D('10'))
        self.vente_ailleurs = Sale.objects.create(
            organization=self.org, reference='VT-E2', warehouse=self.ailleurs,
            subtotal=D('10'), total=D('10'))
        categorie = ExpenseCategory.objects.create(organization=self.org, name='Loyer')
        self.depense = Expense.objects.create(
            organization=self.org, reference='DEP-E1', category=categorie,
            description='Loyer', warehouse=self.depot, amount=D('5'),
            expense_date=timezone.localdate())

        # Les cinq cas, et le cas « ailleurs » qui sert de contrôle : sans lui,
        # une règle qui rendrait TOUT passerait la comparaison.
        self.par_vente = self._mvt('MC-E1', sale=self.vente)
        self.par_depense = self._mvt('MC-E2', expense=self.depense)
        self.sans_rien = self._mvt('MC-E4')
        self.hors_perimetre = self._mvt('MC-E5', sale=self.vente_ailleurs)

        # ⚠ LE CAS QUE LA COLONNE EXISTE POUR PORTER : une saisie manuelle (un
        #   apport, un retrait) que ni vente ni dépense ne rattache. Sans
        #   colonne, elle sortirait du livre de son gérant.
        self.sans_piece = self._mvt('MC-DIRECT', warehouse=self.depot)
        self.sans_piece_ailleurs = self._mvt('MC-DIRECT-B', warehouse=self.ailleurs)

    def _mvt(self, reference, **liens):
        return CashMovement.objects.create(
            organization=self.org, reference=reference, direction='in',
            movement_type='other_in', amount=D('1'), description='x',
            currency='CDF', movement_date=timezone.now(), created_by=self.gerant,
            **liens,
        ).pk

    def _refs(self, condition):
        return set(
            CashMovement.objects.filter(organization=self.org)
            .filter(condition).values_list('reference', flat=True))

    # ------------------------------------------------------------ périmètre

    def test_la_regle_rend_exactement_ce_que_le_gerant_a_le_droit_de_voir(self):
        """
        L'invariant qui porte tout ce fichier : l'ensemble EXACT, jamais un
        compte. Il contient bien quelque chose (une règle qui masquerait tout
        échouerait ici) et laisse dehors les deux pièces d'un autre dépôt (une
        règle qui rendrait tout échouerait aussi).
        """
        self.assertEqual(
            self._refs(dans_les_entrepots([self.depot.id])),
            {'MC-E1', 'MC-E2', 'MC-DIRECT'})

    def test_un_mouvement_sans_rien_est_une_operation_d_etablissement(self):
        self.assertEqual(self._refs(sans_entrepot()), {'MC-E4'})

    def test_le_depot_d_a_cote_reste_dehors(self):
        """Le contrôle : une règle qui rendrait tout passerait la comparaison."""
        refs = self._refs(dans_les_entrepots([self.depot.id]))
        self.assertNotIn('MC-E5', refs)
        self.assertNotIn('MC-DIRECT-B', refs)

    def test_la_vue_rend_le_meme_ensemble_que_la_regle(self):
        membership = self.org.memberships.get(user=self.gerant)
        vus = set(
            filter_cash_movement_queryset(
                CashMovement.objects.filter(organization=self.org),
                membership, nature=LECTURE, etendue=TOUT,
            ).values_list('reference', flat=True))
        self.assertEqual(vus, {'MC-E1', 'MC-E2', 'MC-DIRECT'})

    # ------------------------------------------------- les deux expressions

    def test_PYTHON_ET_SQL_DISENT_LA_MEME_CHOSE(self):
        """
        ⚠ Écrites séparément, elles finiraient par diverger - et la divergence
          ne se verrait que sur le rapport par entrepôt d'un marchand.
        """
        en_sql = dict(
            CashMovement.objects.filter(organization=self.org)
            .annotate(_depot=expression_entrepot())
            .values_list('reference', '_depot'))
        for mouvement in CashMovement.objects.filter(organization=self.org):
            with self.subTest(reference=mouvement.reference):
                self.assertEqual(
                    en_sql[mouvement.reference], entrepot_du_mouvement(mouvement))

    def test_une_attribution_ne_rend_QU_UN_depot(self):
        """
        Une vente de A saisie avec un dépôt explicite B appartient à B, pas aux
        deux : c'est ce qui empêche la même charge de compter deux fois.
        """
        mixte = CashMovement.objects.get(pk=self._mvt(
            'MC-E6', sale=self.vente, warehouse=self.ailleurs))
        self.assertEqual(entrepot_du_mouvement(mixte), self.ailleurs.id)

    # ------------------------------------------------------- à l'écriture

    def test_la_saisie_pose_le_depot_de_sa_piece(self):
        self.assertEqual(
            entrepot_a_la_saisie({'sale': self.vente}), self.depot)
        self.assertEqual(
            entrepot_a_la_saisie({'expense': self.depense}), self.depot)

    def test_un_depot_explicite_l_emporte(self):
        # L'appelant qui SAIT (une saisie manuelle) n'est pas contredit.
        self.assertEqual(
            entrepot_a_la_saisie({'warehouse': self.ailleurs, 'sale': self.vente}),
            self.ailleurs)

    def test_rien_a_rattacher_rend_rien(self):
        # Jamais un dépôt inventé : sans auteur connu, rien à proposer.
        self.assertIsNone(entrepot_a_la_saisie({}))

    def test_sans_piece_le_depot_par_defaut_de_l_auteur(self):
        # Un recouvrement de dette, une avance : l'argent entre dans le tiroir
        # de celui qui l'encaisse, donc dans le dépôt qu'il sert.
        self.assertEqual(
            entrepot_a_la_saisie({}, self.org, self.d['owner']), self.depot)

    def test_sans_piece_un_auteur_sans_depot_ne_rattache_rien(self):
        membership = self.org.memberships.get(user=self.gerant)
        membership.assigned_warehouses.set([self.depot, self.ailleurs])
        # Deux dépôts d'action, aucun principal parmi eux : on ne devine pas.
        Warehouse.objects.filter(id=self.depot.id).update(is_default=False)
        self.assertIsNone(entrepot_a_la_saisie({}, self.org, self.gerant))

    def test_un_depot_ecrit_comme_AUCUN_n_appelle_pas_le_defaut(self):
        # L'écart d'un comptage sur deux dépôts : `warehouse=None` est une
        # réponse de l'appelant, pas un oubli.
        self.assertIsNone(
            entrepot_a_la_saisie({'warehouse': None}, self.org, self.d['owner']))

    def test_un_depot_de_piece_l_emporte_sur_le_defaut_de_l_auteur(self):
        self.assertEqual(
            entrepot_a_la_saisie({'sale': self.vente_ailleurs}, self.org, self.d['owner']),
            self.ailleurs)

    # ----------------------------------------------- le dépôt par défaut

    def test_le_defaut_ne_propose_jamais_un_depot_desactive(self):
        """
        Le principal fermé ne se propose pas : `entrepots_ou_vendre` le filtre de
        la même façon, et les deux clients ne proposent que les dépôts actifs.
        """
        self.assertEqual(entrepot_par_defaut(self.org, self.d['owner']), self.depot)
        Warehouse.objects.filter(id=self.depot.id).update(is_active=False)
        # Il ne reste que « ailleurs », actif et sans principal : l'unique.
        self.assertEqual(entrepot_par_defaut(self.org, self.d['owner']), self.ailleurs)

    def test_aucun_defaut_quand_tous_les_depots_du_membre_sont_fermes(self):
        membership = self.org.memberships.get(user=self.gerant)
        membership.assigned_warehouses.set([self.depot])
        Warehouse.objects.filter(id=self.depot.id).update(is_active=False)
        self.assertIsNone(entrepot_par_defaut(self.org, self.gerant))
