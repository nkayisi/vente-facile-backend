"""
L'entrepôt d'un mouvement : la colonne dit EXACTEMENT ce que la cascade disait.

┌──────────────────────────────────────────────────────────────────────────────┐
│ C'EST CE QUI AUTORISE À DÉPLOYER LA COLONNE SEULE.                          │
│                                                                              │
│ Le périmètre du livre de caisse se lisait par trois jointures, dont la      │
│ SESSION - c'est par elle qu'un apport saisi au comptoir trouvait son dépôt. │
│ Les caisses disparaissant, ce chemin disparaît : sans colonne, le livre     │
│ cesserait d'être cloisonné, ce que le retrait des caisses ne doit en aucun  │
│ cas coûter. La colonne la remplace, et ces tests prouvent qu'elle rend le   │
│ MÊME ensemble - ligne par ligne, et pas seulement en nombre.                │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Le demandeur est un GÉRANT : un propriétaire sort du périmètre en amont et ne
  prouverait rien.
"""
from decimal import Decimal

from django.db.models import Q
from django.test import TestCase
from django.utils import timezone

from apps.cashbook.entrepot import (
    dans_les_entrepots,
    entrepot_a_la_saisie,
    entrepot_du_mouvement,
    expression_entrepot,
    sans_entrepot,
)
from apps.cashbook.models import CashMovement, Expense, ExpenseCategory
from apps.core.warehouse_scope import LECTURE, TOUT, filter_cash_movement_queryset
from apps.inventory.models import Warehouse
from apps.sales.models import RegisterSession, Sale
from apps.sales.tests._helpers import make_org_with_users

D = Decimal


def ancienne_disjonction(ids, borne):
    """
    Le périmètre TEL QU'IL ÉTAIT avant la colonne, recopié ici exprès.

    ⚠ Il est écrit en dur, et c'est tout l'objet : comparer la nouvelle règle
      à elle-même ne prouverait rien. Il part avec les trois branches, à la
      suppression des colonnes.
    """
    condition = (
        Q(sale__warehouse_id__in=ids)
        | Q(expense__warehouse_id__in=ids)
        | Q(session__register__warehouse_id__in=ids)
    )
    if borne:
        condition |= Q(sale__isnull=True, expense__isnull=True, session__isnull=True)
    return condition


class LaColonneDitCeQueLaCascadeDisaitTests(TestCase):
    def setUp(self):
        self.d = make_org_with_users()
        self.org = self.d['org']
        self.gerant = self.d['manager']
        self.depot = self.d['warehouse']
        self.ailleurs = Warehouse.objects.create(
            organization=self.org, code='W-AILLEURS', name='Un autre dépôt')

        self.session = RegisterSession.objects.create(
            organization=self.org, register=self.d['register'],
            opened_by=self.gerant, status='open', opening_balance=D('0'))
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
        self.par_session = self._mvt('MC-E3', session=self.session)
        self.sans_rien = self._mvt('MC-E4')
        self.hors_perimetre = self._mvt('MC-E5', sale=self.vente_ailleurs)

        # Ce que la migration `cashbook/0015` écrira : exactement la cascade.
        for mouvement in CashMovement.objects.filter(organization=self.org):
            CashMovement.objects.filter(pk=mouvement.pk).update(
                warehouse_id=entrepot_du_mouvement(mouvement))

        # ⚠ LE CAS QUE L'UNION EXISTE POUR COUVRIR, ET SANS LUI CES TESTS
        #   PASSERAIENT SUR RIEN. Un terminal resté sur l'ancienne version
        #   continue d'ouvrir des sessions et d'y rattacher ses mouvements :
        #   ceux-là naissent APRÈS la migration, donc leur colonne est vide, et
        #   seule la jointure les rattache. Retirer les trois branches les
        #   ferait disparaître du livre de leur gérant - en silence.
        self.du_terminal_ancien = self._mvt('MC-ANCIEN', session=self.session)
        assert CashMovement.objects.get(pk=self.du_terminal_ancien).warehouse_id is None

        # ⚠ ET LE CAS SYMÉTRIQUE : une saisie que SEULE la colonne rattache.
        #   C'est ce que produira une saisie manuelle quand la session aura
        #   disparu, et c'est ce qui fait que le croisement Python/SQL croise
        #   réellement quelque chose : partout ailleurs la colonne ÉGALE la
        #   cascade, donc retirer l'une ou l'autre ne s'y verrait pas.
        self.sans_piece = self._mvt('MC-DIRECT', warehouse=self.depot)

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

    # ------------------------------------------------------- non-régression

    def test_LE_MEME_ENSEMBLE_QU_AVANT(self):
        """
        L'invariant qui porte tout ce fichier, et sa borne exacte.

        ⚠ IL VAUT SUR CE QUE LA MIGRATION A TROUVÉ, PAS SUR CE QUI NAÎT APRÈS.
          Une saisie que SEULE la colonne rattache (`MC-DIRECT`) est un AJOUT
          délibéré : l'ancienne règle ne la voyait pas, faute de jointure, et
          c'est précisément le trou que la colonne vient combler. L'écarter
          ici n'affaiblit rien - `test_une_saisie_directe_est_VUE` l'affirme à
          part, et une règle qui cesserait de la voir y tomberait.
        """
        ids = [self.depot.id]
        heritees = CashMovement.objects.filter(organization=self.org).exclude(
            pk=self.sans_piece)
        for borne in (False, True):
            with self.subTest(borne=borne):
                apres = dans_les_entrepots(ids)
                if borne:
                    apres |= sans_entrepot()
                self.assertEqual(
                    set(heritees.filter(ancienne_disjonction(ids, borne))
                        .values_list('reference', flat=True)),
                    set(heritees.filter(apres).values_list('reference', flat=True)),
                )

    def test_une_saisie_directe_est_VUE(self):
        """
        Le pendant du test précédent : ce que l'ancienne règle ne voyait pas.

        Un apport saisi au comptoir trouvait son dépôt par la SESSION. Celle-ci
        disparaissant, seule la colonne le rattache - et si elle ne suffisait
        pas, le gérant perdrait de vue la pièce qu'il vient d'écrire.
        """
        self.assertIn('MC-DIRECT', self._refs(dans_les_entrepots([self.depot.id])))
        self.assertNotIn('MC-DIRECT', self._refs(ancienne_disjonction([self.depot.id], False)))

    def test_et_il_contient_bien_QUELQUE_CHOSE(self):
        """Deux ensembles vides sont égaux : le test précédent passerait sur rien."""
        self.assertEqual(
            self._refs(dans_les_entrepots([self.depot.id])),
            {'MC-E1', 'MC-E2', 'MC-E3', 'MC-ANCIEN', 'MC-DIRECT'})

    def test_le_depot_d_a_cote_reste_dehors(self):
        """Le contrôle : une règle qui rendrait tout passerait la comparaison."""
        self.assertNotIn(
            'MC-E5', self._refs(dans_les_entrepots([self.depot.id])))

    def test_la_vue_rend_le_meme_ensemble_que_la_regle(self):
        membership = self.org.memberships.get(user=self.gerant)
        vus = set(
            filter_cash_movement_queryset(
                CashMovement.objects.filter(organization=self.org),
                membership, nature=LECTURE, etendue=TOUT,
            ).values_list('reference', flat=True))
        self.assertEqual(vus, {'MC-E1', 'MC-E2', 'MC-E3', 'MC-ANCIEN', 'MC-DIRECT'})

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
        Une dépense de A payée depuis le tiroir de B appartient à A, pas aux
        deux : c'est ce qui empêche la même charge de compter deux fois.
        """
        autre_session = RegisterSession.objects.create(
            organization=self.org, register=self.d['register'],
            opened_by=self.d['owner'], status='closed', opening_balance=D('0'))
        mixte = CashMovement.objects.get(pk=self._mvt(
            'MC-E6', sale=self.vente_ailleurs, session=autre_session))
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
        # Jamais un dépôt inventé : un apport sans pièce est d'établissement.
        self.assertIsNone(entrepot_a_la_saisie({}))
