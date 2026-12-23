"""
La caisse n'existe plus : plus rien ne doit la nommer, et le périmètre tient.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE TABLE RETIRÉE SE RETROUVE PAR SES NOMS, PAS PAR SES TESTS.              │
│                                                                              │
│ `Register`, `RegisterSession` et `RegisterSessionCurrencyBalance` sont       │
│ supprimés (C7). Un module qui les importerait encore ne casserait qu'à       │
│ l'exécution du chemin qui les lit : un Z, une clôture, un filtre de          │
│ périmètre. Ce balayage lit l'AST de TOUT `apps/` et nomme le fichier et la   │
│ ligne, avant qu'un marchand ne tombe dessus.                                 │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ ON LIT L'AST, PAS LES LIGNES : un nom écrit dans un commentaire ou une
  docstring raconte l'histoire, et c'est permis. Seul un NOM employé ou une
  chaîne exacte désignant l'ancienne table compte.

⚠ LES MIGRATIONS ET LEURS TESTS SONT EXEMPTÉS : elles décrivent le passé, avec
  des modèles historiques. C'est leur rôle.
"""
import ast
from pathlib import Path

from django.apps import apps as registre
from django.core.exceptions import FieldDoesNotExist
from django.test import SimpleTestCase

RACINE = Path(__file__).resolve().parents[3]

#: Noms qui ne doivent plus apparaître comme IDENTIFIANT (import, appel, attribut).
NOMS = {
    'Register', 'RegisterSession', 'RegisterSessionCurrencyBalance',
    'RegisterViewSet', 'RegisterSessionViewSet',
    'open_register_session', 'close_register_session',
    'get_open_session_for_user',
}

#: Chaînes EXACTES qui désignaient l'ancienne table (clés de manifeste, actes,
#: permission, jointure de périmètre).
CHAINES = {
    'register_sessions', 'registers', 'register_session_currency_balances',
    'register_session.open', 'register_session.close',
    'sales.manage_registers', 'session__register__warehouse_id',
    'session__register',
}


def _fichiers():
    # `scripts/` aussi : un script de contrôle qui importe un modèle retiré ne
    # plante qu'à son lancement, donc personne ne le voit.
    sources = sorted(RACINE.glob('apps/**/*.py')) + sorted(RACINE.glob('scripts/*.py'))
    for chemin in sources:
        partie = chemin.relative_to(RACINE).as_posix()
        if '/migrations/' in partie or chemin.name.startswith('test_migration_'):
            continue
        if chemin.name in ('test_caisse_retiree.py', 'test_vendre_sans_caisse.py'):
            continue
        yield chemin, partie


def _occurrences(chemin):
    arbre = ast.parse(chemin.read_text(encoding='utf-8'))
    trouvees = []
    for noeud in ast.walk(arbre):
        if isinstance(noeud, ast.Name) and noeud.id in NOMS:
            trouvees.append((noeud.lineno, noeud.id))
        elif isinstance(noeud, ast.Attribute) and noeud.attr in NOMS:
            trouvees.append((noeud.lineno, noeud.attr))
        elif isinstance(noeud, (ast.ImportFrom, ast.Import)):
            for alias in noeud.names:
                if alias.name.split('.')[-1] in NOMS:
                    trouvees.append((noeud.lineno, alias.name))
            if isinstance(noeud, ast.ImportFrom) and (noeud.module or '').endswith(
                'register_sessions'
            ):
                trouvees.append((noeud.lineno, noeud.module))
        elif isinstance(noeud, ast.Constant) and isinstance(noeud.value, str):
            if noeud.value in CHAINES:
                trouvees.append((noeud.lineno, noeud.value))
    return trouvees


class LaCaisseNEstPlusNommeeTests(SimpleTestCase):
    def test_le_balayage_balaie_bien_quelque_chose(self):
        # Un balayage qui ne lit rien passe au vert : ce dépôt s'est fait prendre.
        self.assertGreater(len(list(_fichiers())), 300)

    def test_aucun_module_ne_nomme_plus_la_caisse(self):
        restes = []
        for chemin, partie in _fichiers():
            for ligne, nom in _occurrences(chemin):
                restes.append(f'{partie}:{ligne}  {nom}')
        self.assertEqual(
            restes, [],
            "La caisse est supprimée : ces lignes liraient une table qui n'existe plus.\n"
            + '\n'.join(restes),
        )

    def test_le_balayage_MORD(self):
        """Le contrôle : sans lui, un balayage cassé passerait au vert."""
        import tempfile
        from pathlib import Path

        source = (
            "from apps.sales.models import RegisterSession\n"
            "from apps.sales.register_sessions import ouvrir\n"
            "x = 'register_sessions'\n"
        )
        with tempfile.TemporaryDirectory() as dossier:
            chemin = Path(dossier) / 'exemple.py'
            chemin.write_text(source, encoding='utf-8')
            trouvees = _occurrences(chemin)
        self.assertGreaterEqual(len(trouvees), 3, trouvees)


class LesModelesDeCaisseSontSupprimesTests(SimpleTestCase):
    def test_les_trois_modeles_n_existent_plus(self):
        for modele in ('Register', 'RegisterSession', 'RegisterSessionCurrencyBalance'):
            with self.subTest(modele=modele):
                with self.assertRaises(LookupError):
                    registre.get_model('sales', modele)

    def test_les_colonnes_qui_les_designaient_sont_parties(self):
        Sale = registre.get_model('sales', 'Sale')
        CashMovement = registre.get_model('cashbook', 'CashMovement')
        for modele, champ in ((Sale, 'register'), (Sale, 'session'), (CashMovement, 'session')):
            with self.subTest(modele=modele.__name__, champ=champ):
                with self.assertRaises(FieldDoesNotExist):
                    modele._meta.get_field(champ)

    def test_l_entrepot_est_une_donnee_du_mouvement_et_de_la_vente(self):
        Sale = registre.get_model('sales', 'Sale')
        CashMovement = registre.get_model('cashbook', 'CashMovement')
        self.assertEqual(Sale._meta.get_field('warehouse').name, 'warehouse')
        self.assertEqual(CashMovement._meta.get_field('warehouse').name, 'warehouse')
