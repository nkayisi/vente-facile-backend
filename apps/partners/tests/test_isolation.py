"""
Le parrainage est un module À SENS UNIQUE, et ces tests le tiennent.

┌──────────────────────────────────────────────────────────────────────────────┐
│ AUCUN MODULE EXISTANT N'IMPORTE `apps.partners`.                             │
│                                                                              │
│ C'est la condition pour qu'il évolue, ou soit retiré, sans qu'une ligne de   │
│ l'inscription, de la caisse ou du paiement ne change. Seuls `app/settings.py`│
│ (l'installation) et `app/urls.py` (le montage) le nomment. Le reste de la    │
│ plateforme lui PARLE par les points d'accroche de `apps.core.extensions`.    │
└──────────────────────────────────────────────────────────────────────────────┘

On lit l'AST et non le texte : un import s'écrit sur plusieurs lignes, et une
chaîne de prose qui cite le module ne doit pas compter.
"""
import ast
from pathlib import Path

from django.test import SimpleTestCase

RACINE = Path(__file__).resolve().parents[3]  # backend/
APPS = RACINE / 'apps'
MODULE = APPS / 'partners'

#: Les seuls fichiers hors du module qui ont le droit de le nommer.
NOMMENT_LE_MODULE = {RACINE / 'app' / 'settings.py', RACINE / 'app' / 'urls.py'}

#: Ce dont le module peut dépendre. Tout le reste est une dépendance à décider.
DEPENDANCES_PERMISES = {
    'apps.core',
    'apps.users',
    'apps.organizations',
    'apps.subscriptions',
    'apps.sales',
    'apps.settings',
    'apps.platform_admin',
}

#: Chaque point d'accroche est envoyé depuis UN fichier, et lui seul.
EMETTEURS = {
    'etablissement_cree': APPS / 'core' / 'services.py',
    'paiement_abonnement_confirme': APPS / 'subscriptions' / 'services.py',
    'profil_de_connexion': APPS / 'users' / 'serializers.py',
}
DIFFUSEURS = {'diffuser_protege', 'diffuser_apres_commit', 'contributions'}


def _fichiers(racine):
    for chemin in sorted(racine.rglob('*.py')):
        if 'migrations' in chemin.parts or '__pycache__' in chemin.parts:
            continue
        yield chemin


def _arbre(chemin):
    return ast.parse(chemin.read_text(encoding='utf-8'), filename=str(chemin))


def _modules_importes(arbre):
    for noeud in ast.walk(arbre):
        if isinstance(noeud, ast.Import):
            for alias in noeud.names:
                yield noeud.lineno, alias.name
        elif isinstance(noeud, ast.ImportFrom) and noeud.module and noeud.level == 0:
            yield noeud.lineno, noeud.module


class PersonneNImporteLeModuleTests(SimpleTestCase):
    def test_aucun_import_ni_chaine_vers_le_module_hors_de_lui(self):
        fautes, balayes = [], 0
        hors_module = [
            *(c for c in _fichiers(APPS) if MODULE not in c.parents),
            *_fichiers(RACINE / 'app'),
        ]
        for chemin in hors_module:
            if chemin in NOMMENT_LE_MODULE:
                continue
            balayes += 1
            arbre = _arbre(chemin)
            for ligne, module in _modules_importes(arbre):
                if module == 'apps.partners' or module.startswith('apps.partners.'):
                    fautes.append(f'{chemin.relative_to(RACINE)}:{ligne} importe {module}')
            for noeud in ast.walk(arbre):
                if (
                    isinstance(noeud, ast.Constant)
                    and isinstance(noeud.value, str)
                    and noeud.value.startswith('apps.partners')
                ):
                    fautes.append(f'{chemin.relative_to(RACINE)}:{noeud.lineno} nomme {noeud.value!r}')
        # ⚠ Un balayage qui ne balaie rien passe au vert et ne prouve rien.
        self.assertGreater(balayes, 150, f'{balayes} fichiers seulement balayés.')
        self.assertEqual(fautes, [], 'Le parrainage doit rester à sens unique :\n' + '\n'.join(fautes))

    def test_le_point_d_accroche_n_importe_aucune_application(self):
        arbre = _arbre(APPS / 'core' / 'extensions.py')
        importes = [m for _, m in _modules_importes(arbre) if m.startswith('apps')]
        self.assertEqual(importes, [])


class LeModuleNeDependQueDeCeQuOnANommeTests(SimpleTestCase):
    def test_dependances_permises(self):
        fautes, balayes = [], 0
        for chemin in _fichiers(MODULE):
            if 'tests' in chemin.parts:
                continue
            balayes += 1
            for ligne, module in _modules_importes(_arbre(chemin)):
                if not module.startswith('apps.') or module.startswith('apps.partners'):
                    continue
                racine = '.'.join(module.split('.')[:2])
                if racine not in DEPENDANCES_PERMISES:
                    fautes.append(f'{chemin.relative_to(RACINE)}:{ligne} importe {module}')
        self.assertGreater(balayes, 5)
        self.assertEqual(fautes, [], '\n'.join(fautes))

    def test_le_moteur_de_regles_ne_lit_que_la_bibliotheque_standard(self):
        """Sans base, sans Django, sans horloge : c'est ce qui le rend déterministe.

        Les bornes des tableaux de bord (`periodes.py`) suivent la même règle :
        un découpage qui lirait l'horloge ou la base ne se testerait plus sur un
        31 mars ou un 29 février choisis.
        """
        import sys

        for nom in ('regles.py', 'periodes.py'):
            with self.subTest(module=nom):
                importes = {m.split('.')[0] for _, m in _modules_importes(_arbre(MODULE / nom))}
                etrangers = sorted(m for m in importes if m not in sys.stdlib_module_names and m != '__future__')
                self.assertEqual(etrangers, [])

    def test_seul_branchement_se_connecte_aux_signaux(self):
        fautes = []
        for chemin in _fichiers(MODULE):
            if 'tests' in chemin.parts or chemin.name == 'branchement.py':
                continue
            for noeud in ast.walk(_arbre(chemin)):
                if (
                    isinstance(noeud, ast.Call)
                    and isinstance(noeud.func, ast.Attribute)
                    and noeud.func.attr == 'connect'
                ):
                    fautes.append(f'{chemin.relative_to(RACINE)}:{noeud.lineno} .connect(...)')
                if isinstance(noeud, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for deco in noeud.decorator_list:
                        nom = getattr(getattr(deco, 'func', deco), 'id', '')
                        if nom == 'receiver':
                            fautes.append(f'{chemin.relative_to(RACINE)}:{noeud.lineno} @receiver')
        self.assertEqual(fautes, [], '\n'.join(fautes))


class ChaquePointAUnSeulEmetteurTests(SimpleTestCase):
    def test_chaque_point_est_envoye_depuis_son_fichier(self):
        emissions = {nom: [] for nom in EMETTEURS}
        for chemin in _fichiers(APPS):
            if 'tests' in chemin.parts or chemin == APPS / 'core' / 'extensions.py':
                continue
            for noeud in ast.walk(_arbre(chemin)):
                if not isinstance(noeud, ast.Call):
                    continue
                nom_fonction = getattr(noeud.func, 'id', None) or getattr(noeud.func, 'attr', None)
                if nom_fonction in DIFFUSEURS and noeud.args:
                    signal = getattr(noeud.args[0], 'id', None)
                    if signal in emissions:
                        emissions[signal].append(chemin)
                # Un envoi direct contournerait la protection des diffuseurs.
                if (
                    isinstance(noeud.func, ast.Attribute)
                    and noeud.func.attr in {'send', 'send_robust'}
                    and getattr(noeud.func.value, 'id', None) in EMETTEURS
                ):
                    emissions[noeud.func.value.id].append(f'{chemin} (envoi direct)')

        for signal, attendu in EMETTEURS.items():
            with self.subTest(signal=signal):
                self.assertEqual(emissions[signal], [attendu])

    def test_le_terminal_porte_aussi_le_profil_des_modules(self):
        """La porte du terminal (`LoginView`) appelle le même assemblage que celle
        du web ; sans elle, un compte de parrainage ouvrirait une session de caisse."""
        source = (APPS / 'users' / 'views.py').read_text(encoding='utf-8')
        self.assertIn('profil_des_modules(user, request, profil)', source)
