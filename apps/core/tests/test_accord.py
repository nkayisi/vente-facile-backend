"""L'accord d'un nom avec son nombre : le singulier sous deux, en valeur absolue."""
from decimal import Decimal

from django.test import SimpleTestCase

from apps.core.accord import accord, compte


class AccordTests(SimpleTestCase):
    def test_le_singulier_vaut_sous_deux(self):
        for n in (0, 1, Decimal('1.5'), None):
            with self.subTest(n=n):
                self.assertEqual(accord(n, 'retour', 'retours'), 'retour')

    def test_le_pluriel_a_partir_de_deux_meme_negatif(self):
        for n in (2, 12, -3):
            with self.subTest(n=n):
                self.assertEqual(accord(n, 'retour', 'retours'), 'retours')

    def test_compte_ecrit_le_nombre_et_son_mot(self):
        self.assertEqual(compte(1, 'ligne vendue', 'lignes vendues'), '1 ligne vendue')
        self.assertEqual(compte(3, 'ligne vendue', 'lignes vendues'), '3 lignes vendues')
