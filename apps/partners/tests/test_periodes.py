"""
Les bornes des tableaux de bord, éprouvées sur des jours CHOISIS.

Un découpage faux ne lève rien : il range une boutique dans le mauvais mois, ou
compare 30 jours à 31, et le pourcentage d'évolution affiché ment sans que rien
ne le signale. D'où des dates qui piègent : la fin de mars, le 1er mars, un 29
février.
"""
from datetime import date

from django.test import SimpleTestCase

from apps.partners import periodes


class BornesTests(SimpleTestCase):
    def test_trente_jours_finissent_aujourd_hui_et_comptent_trente_seaux(self):
        p = periodes.bornes('30j', date(2026, 3, 31))
        self.assertEqual((p.debut, p.fin, p.grain), (date(2026, 3, 2), date(2026, 3, 31), 'jour'))
        self.assertEqual(len(p.seaux), 30)
        self.assertEqual(p.seaux[-1], date(2026, 3, 31))
        self.assertEqual(p.jours, 30)

    def test_trois_mois_font_treize_semaines_pleines(self):
        p = periodes.bornes('3m', date(2026, 3, 31))
        self.assertEqual(p.jours, 91)
        self.assertEqual(len(p.seaux), 13)
        self.assertEqual(p.seau_de(p.debut), 0)
        self.assertEqual(p.seau_de(p.fin), 12)

    def test_douze_mois_calendaires_le_dernier_en_cours(self):
        p = periodes.bornes('12m', date(2026, 3, 31))
        self.assertEqual(p.debut, date(2025, 4, 1))
        self.assertEqual(p.seaux[0], date(2025, 4, 1))
        self.assertEqual(p.seaux[-1], date(2026, 3, 1))
        self.assertEqual(p.seau_de(date(2026, 3, 31)), 11)
        self.assertEqual(p.seau_de(date(2025, 12, 31)), 8)

    def test_un_29_fevrier(self):
        p = periodes.bornes('12m', date(2024, 2, 29))
        self.assertEqual(p.debut, date(2023, 3, 1))
        self.assertEqual(p.seau_de(date(2024, 2, 29)), 11)
        trente = periodes.bornes('30j', date(2024, 2, 29))
        self.assertEqual(trente.debut, date(2024, 1, 31))

    def test_un_premier_mars(self):
        p = periodes.bornes('30j', date(2026, 3, 1))
        self.assertEqual(p.debut, date(2026, 1, 31))
        self.assertEqual(p.fin_precedente, date(2026, 1, 30))

    def test_la_precedente_a_la_meme_longueur_et_finit_la_veille(self):
        for cle in periodes.CLES:
            for jour in (date(2026, 3, 31), date(2026, 3, 1), date(2024, 2, 29), date(2026, 1, 1)):
                with self.subTest(cle=cle, jour=jour):
                    p = periodes.bornes(cle, jour)
                    self.assertEqual((p.debut - p.fin_precedente).days, 1)
                    self.assertEqual((p.fin_precedente - p.debut_precedent).days + 1, p.jours)

    def test_un_jour_hors_periode_n_a_pas_de_seau(self):
        p = periodes.bornes('30j', date(2026, 3, 31))
        self.assertIsNone(p.seau_de(date(2026, 3, 1)))
        self.assertTrue(p.dans_la_precedente(date(2026, 3, 1)))
        self.assertFalse(p.dans_la_precedente(date(2026, 3, 2)))
        self.assertIsNone(p.seau_de(date(2026, 4, 1)))


class LectureTests(SimpleTestCase):
    def test_sans_cle_le_defaut_et_une_cle_inconnue_est_refusee(self):
        self.assertEqual(periodes.lire_cle(None), '30j')
        self.assertEqual(periodes.lire_cle(''), '30j')
        self.assertEqual(periodes.lire_cle('12m'), '12m')
        self.assertIsNone(periodes.lire_cle('7j'))


class VariationTests(SimpleTestCase):
    def test_rien_ne_se_compare_a_rien(self):
        self.assertIsNone(periodes.variation(12, 0))
        self.assertIsNone(periodes.variation(0, 0))

    def test_une_decimale_et_un_signe(self):
        self.assertEqual(periodes.variation(15, 10), 50.0)
        self.assertEqual(periodes.variation(5, 10), -50.0)
        self.assertEqual(periodes.variation('2.40', '3.00'), -20.0)
        self.assertEqual(periodes.variation(1, 3), -66.7)

    def test_un_taux_varie_en_points(self):
        self.assertEqual(periodes.taux(1, 3), 33.3)
        self.assertIsNone(periodes.taux(0, 0))
        self.assertEqual(periodes.ecart_points(40.0, 25.5), 14.5)
        self.assertIsNone(periodes.ecart_points(None, 25.5))
