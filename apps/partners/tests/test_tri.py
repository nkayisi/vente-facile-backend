"""
Le tri des listes du module : par le serveur, sur des clés nommées, et jamais
sur ce qu'un agent ne voit pas.

On lit le résolveur RÉEL (comme `test_contrat_permissions`) : une liste ajoutée
demain sans `TriNomme` serait nommée ici, au lieu de rouvrir l'`OrderingFilter`
global de DRF, qui acceptait n'importe quel champ.
"""
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from rest_framework.mixins import ListModelMixin
from rest_framework.test import APIClient

from apps.partners.models import CommissionLine
from apps.partners.tri import FILTRES, ordres

from ._aide import AvecParrainage
from ._monde import Monde
from .test_contrat_permissions import _vues_du_module

#: Les champs qu'un agent ne voit jamais : il ne trie pas dessus non plus.
INTERDITS_A_L_ESPACE = ('rate', 'basis', 'share', 'payment_amount')


def _listes():
    return [cls for cls in _vues_du_module() if issubclass(cls, ListModelMixin)]


class ContratDuTriTests(SimpleTestCase):
    def test_le_balayage_trouve_des_listes(self):
        self.assertGreaterEqual(len(_listes()), 12)

    def test_chaque_liste_trie_par_le_serveur_sur_des_cles_nommees(self):
        fautives = sorted(
            cls.__name__ for cls in _listes()
            if list(getattr(cls, 'filter_backends', [])) != FILTRES or not getattr(cls, 'tris', None)
        )
        self.assertEqual(fautives, [], "Une liste sans `TriNomme` rouvrirait l'`OrderingFilter` de DRF.")

    def test_l_espace_ne_trie_jamais_sur_un_taux_ni_une_assiette(self):
        for cls in _listes():
            # `views_espace` et `views_espace_materiel` : tout l'espace du réseau.
            if not cls.__module__.split('.')[-1].startswith('views_espace'):
                continue
            for cle, champs in cls.tris.items():
                for champ in champs:
                    with self.subTest(vue=cls.__name__, cle=cle):
                        self.assertFalse(
                            any(interdit in champ for interdit in INTERDITS_A_L_ESPACE), champ,
                        )

    def test_une_cle_inconnue_retombe_sur_l_ordre_par_defaut(self):
        tris = {'nom': ('name',)}
        self.assertEqual(
            [str(o) for o in ordres('basis', tris, ('-created_at',))],
            [str(o) for o in ordres('', tris, ('-created_at',))],
        )

    def test_le_signe_moins_inverse_chaque_champ(self):
        defaut = ordres('nom', {'nom': ('a', '-b')}, ())
        inverse = ordres('-nom', {'nom': ('a', '-b')}, ())
        self.assertEqual([o.descending for o in defaut[:2]], [False, True])
        self.assertEqual([o.descending for o in inverse[:2]], [True, False])


class TriSurLesCommissionsTests(AvecParrainage, Monde, TestCase):
    """De bout en bout : l'agent trie ses commissions, et `?ordering=` ne fait plus rien."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        self.agent.user.must_change_password = False
        self.agent.user.save(update_fields=['must_change_password', 'updated_at'])
        from apps.partners import evaluation

        self.rattacher(partenaire=self.partenaire, agent=self.agent)
        for montant in ('100', '300', '200'):
            evaluation.evaluer_paiement(self.paiement(montant=montant).pk)
        self.client = APIClient()
        self.client.force_authenticate(user=self.agent.user)

    def _montants(self, **params):
        reponse = self.client.get('/api/v1/partners/espace/commissions/', params)
        self.assertEqual(reponse.status_code, 200, reponse.data)
        return [r['amount'] for r in reponse.data['results']]

    def test_le_tri_porte_sur_toute_la_liste(self):
        self.assertEqual(CommissionLine.objects.filter(creditor_agent=self.agent).count(), 3)
        self.assertEqual(self._montants(tri='montant'), ['8.00', '16.00', '24.00'])
        self.assertEqual(self._montants(tri='-montant'), ['24.00', '16.00', '8.00'])

    def test_ordering_de_drf_est_sans_effet(self):
        self.assertEqual(self._montants(ordering='basis'), self._montants())
