"""
Toute vue du parrainage dit qui peut quoi, et rien ne s'ouvre par oubli.

Même contrat que `apps/platform_admin/tests/test_contrat_permissions.py`, qui ne
balaie QUE ses propres vues : celles du module y échapperaient. On lit le
résolveur RÉEL, pas une liste tenue à la main.
"""
from django.test import SimpleTestCase
from django.urls import URLPattern, URLResolver, get_resolver

from apps.core.api_permissions import DENY
from apps.partners.permissions import ModuleActif
from apps.partners.permissions_espace import TOUS, MembreDuReseau
from apps.platform_admin.permissions import HasPlatformPermission
from apps.platform_admin.permissions_catalog import PLATFORM_PERMISSION_CATALOG

#: Les seules vues du module ouvertes SANS COMPTE. `ModuleActif` reste en tête
#: de celles qui le portent : module éteint, elles n'existent pas.
#: - `EtatView` : le formulaire d'inscription demande si le module est allumé
#:   (la seule qui répond module éteint) ;
#: - `VerificationCodeView` : le vendeur vérifie un code avant d'avoir un compte ;
#: - `RappelMokoMaterielView` : l'opérateur Mobile Money rappelle, jeton exigé.
PUBLIQUES = {'EtatView'}
SANS_COMPTE = {'EtatView', 'VerificationCodeView', 'RappelMokoMaterielView'}


def _vues_du_module():
    trouvees = {}

    def descendre(patterns):
        for p in patterns:
            if isinstance(p, URLResolver):
                descendre(p.url_patterns)
            elif isinstance(p, URLPattern):
                cls = getattr(p.callback, 'view_class', None) or getattr(p.callback, 'cls', None)
                if cls is None or not cls.__module__.startswith('apps.partners'):
                    continue
                autorisees = {m.lower() for m in getattr(cls, 'http_method_names', [])}
                actions = getattr(p.callback, 'actions', None)
                if actions:
                    noms = {a for m, a in actions.items() if m.lower() in autorisees}
                else:
                    noms = {m for m in autorisees if m not in ('options', 'head') and hasattr(cls, m)}
                trouvees.setdefault(cls, set()).update(noms)

    descendre(get_resolver().url_patterns)
    return trouvees


def _codes(valeur):
    return set(valeur) if isinstance(valeur, (list, tuple, set, frozenset)) else {valeur}


class ContratTests(SimpleTestCase):
    def test_le_balayage_trouve_bien_des_vues(self):
        self.assertGreaterEqual(len(_vues_du_module()), 5)

    def test_seules_les_vues_nommees_sont_publiques(self):
        publiques = sorted(
            cls.__name__ for cls in _vues_du_module()
            if ModuleActif not in (cls.permission_classes or []) and cls.__name__ not in PUBLIQUES
        )
        self.assertEqual(publiques, [], 'Une vue du module répond module éteint.')
        self.assertEqual(
            {cls.__name__ for cls in _vues_du_module() if cls.__name__ in PUBLIQUES}, PUBLIQUES,
        )

    def test_toute_vue_d_administration_porte_la_permission_granulaire(self):
        sans = sorted(
            cls.__name__ for cls in _vues_du_module()
            if cls.__module__.split('.')[-1].startswith('views_admin') and HasPlatformPermission not in cls.permission_classes
        )
        self.assertEqual(sans, [])

    def test_seules_les_vues_nommees_s_ouvrent_sans_compte(self):
        """Une vue sans authentification ni membre du réseau ni administrateur
        est une porte publique : elle doit être NOMMÉE ici."""
        from rest_framework.permissions import IsAuthenticated

        ouvertes = sorted(
            cls.__name__ for cls in _vues_du_module()
            if not ({IsAuthenticated, MembreDuReseau} & set(cls.permission_classes or []))
        )
        self.assertEqual(ouvertes, sorted(SANS_COMPTE))

    def test_le_module_eteint_passe_avant_toute_autre_garde(self):
        """404 pour tout le monde, jamais 401 ni 403 : la route n'existe pas."""
        for cls in _vues_du_module():
            gardes = list(cls.permission_classes or [])
            if ModuleActif in gardes:
                with self.subTest(vue=cls.__name__):
                    self.assertIs(gardes[0], ModuleActif)

    def test_toute_action_routee_est_declaree(self):
        manquantes = []
        for cls, actions in _vues_du_module().items():
            if HasPlatformPermission not in (cls.permission_classes or []):
                continue
            table = getattr(cls, 'action_permissions', {}) or {}
            manquantes += [f'{cls.__name__}.{nom}' for nom in sorted(actions) if nom not in table]
        self.assertEqual(manquantes, [])

    def test_tout_code_cite_existe_au_catalogue(self):
        inconnus = []
        for cls in _vues_du_module():
            for action, valeur in (getattr(cls, 'action_permissions', {}) or {}).items():
                inconnus += [
                    f'{cls.__name__}.{action} → {code}' for code in _codes(valeur)
                    if code != DENY and code not in PLATFORM_PERMISSION_CATALOG
                ]
        self.assertEqual(inconnus, [])

    def test_aucune_suppression_ni_reecriture_complete_n_est_routee(self):
        interdites = {'destroy', 'update', 'delete', 'put'}
        ouvertes = sorted(
            f'{cls.__name__}.{nom}' for cls, actions in _vues_du_module().items()
            for nom in actions & interdites
        )
        self.assertEqual(ouvertes, [])


class ContratEspaceTests(SimpleTestCase):
    """L'espace : chaque action routée déclare les rôles qui la font."""

    def espace(self):
        return {c: a for c, a in _vues_du_module().items() if MembreDuReseau in (c.permission_classes or [])}

    def test_le_balayage_trouve_l_espace(self):
        self.assertGreaterEqual(len(self.espace()), 8)

    def test_toute_action_routee_declare_ses_roles(self):
        manquantes = []
        for cls, actions in self.espace().items():
            table = getattr(cls, 'roles_par_action', {}) or {}
            manquantes += [f'{cls.__name__}.{nom}' for nom in sorted(actions) if not table.get(nom)]
            manquantes += [
                f'{cls.__name__}.{nom} → {set(roles) - TOUS}' for nom, roles in table.items()
                if not set(roles) <= TOUS
            ]
        self.assertEqual(manquantes, [])

    def test_l_espace_ne_s_ouvre_pas_aux_administrateurs_par_erreur(self):
        """Un administrateur de la plateforme n'est pas un membre du réseau."""
        for cls in self.espace():
            with self.subTest(vue=cls.__name__):
                self.assertNotIn(HasPlatformPermission, cls.permission_classes)
