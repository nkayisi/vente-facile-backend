"""
Les codes de parrainage, les mots de passe provisoires et la fermeture d'un compte.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from apps.partners import codes
from apps.partners.comptes import (
    ALPHABET_MOT_DE_PASSE,
    creer_compte_du_reseau,
    fermer_compte,
    mot_de_passe_provisoire,
)

User = get_user_model()


class CodesTests(SimpleTestCase):
    def test_l_alphabet_genere_ne_porte_aucun_caractere_confondable(self):
        self.assertEqual(len(codes.ALPHABET), 31)
        self.assertEqual(set('0O1IL') & set(codes.ALPHABET), set())

    def test_un_code_genere_compte_six_caracteres_de_l_alphabet(self):
        code = codes.tirer(lambda cle: False)
        self.assertEqual(len(code), 6)
        self.assertTrue(set(code) <= set(codes.ALPHABET))
        self.assertEqual(codes.cle(code), code, "La clé d'un code généré est le code lui-même.")

    def test_la_cle_ramene_les_confusions_a_une_seule_forme(self):
        self.assertEqual(codes.cle(' jean-limete '), 'JEAN11METE')
        self.assertEqual(codes.cle('JEAN 1IMETE'), codes.cle('Jean-Limete'))
        self.assertEqual(codes.cle('BOO'), 'B00')

    def test_l_affichage_garde_les_lettres_du_marchand(self):
        self.assertEqual(codes.affichage(' jean-limete '), 'JEANLIMETE')

    def test_un_code_choisi_valide(self):
        self.assertEqual(codes.valider_choisi('kin-2026'), 'KIN2026')

    def test_les_refus_d_un_code_choisi(self):
        for saisie in ('AB1', 'A' * 13, 'JEAN!', '12345', ''):
            with self.subTest(saisie=saisie):
                with self.assertRaises(codes.CodeInvalide):
                    codes.valider_choisi(saisie)

    def test_le_tirage_evite_un_code_pris(self):
        pris = []

        def est_pris(cle):
            pris.append(cle)
            return len(pris) < 3

        code = codes.tirer(est_pris)
        self.assertEqual(len(pris), 3)
        self.assertEqual(codes.cle(code), pris[-1])

    def test_le_tirage_est_borne(self):
        with self.assertRaises(RuntimeError):
            codes.tirer(lambda cle: True)


class MotDePasseProvisoireTests(SimpleTestCase):
    def test_trois_groupes_de_quatre_dans_l_alphabet_a_dicter(self):
        for _ in range(30):
            mot = mot_de_passe_provisoire()
            groupes = mot.split('-')
            self.assertEqual([len(g) for g in groupes], [4, 4, 4])
            self.assertTrue(set(''.join(groupes)) <= set(ALPHABET_MOT_DE_PASSE))
            validate_password(mot)


class CompteDuReseauTests(APITestCase):
    def setUp(self):
        cache.clear()

    def test_un_compte_cree_doit_changer_son_mot_de_passe(self):
        compte, mot = creer_compte_du_reseau(
            email='Agent.Terrain@VF.test', first_name='Jean', last_name='Mukendi',
        )
        compte.refresh_from_db()
        self.assertTrue(compte.must_change_password)
        self.assertTrue(compte.check_password(mot))
        self.assertEqual(compte.email, 'Agent.Terrain@vf.test')

    def test_un_compte_ferme_ne_peut_plus_rien_faire(self):
        """Par de VRAIS jetons : `force_authenticate` contournerait ce qu'on éprouve."""
        compte, mot = creer_compte_du_reseau(
            email='ferme@vf.test', first_name='Awa', last_name='Kalala',
        )
        jetons = self.client.post('/api/v1/auth/token/', {'email': compte.email, 'password': mot}, format='json').data
        self.assertIn('access', jetons)

        fermer_compte(compte)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {jetons['access']}")
        self.assertEqual(self.client.get('/api/v1/users/me/').status_code, 401)
        self.client.credentials()
        rafraichi = self.client.post('/api/v1/auth/token/refresh/', {'refresh': jetons['refresh']}, format='json')
        self.assertEqual(rafraichi.status_code, 401)
        compte.refresh_from_db()
        self.assertFalse(compte.is_active)
