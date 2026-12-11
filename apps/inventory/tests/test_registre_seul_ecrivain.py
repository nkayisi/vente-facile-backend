"""
`apps/inventory/lots.py` est le SEUL écrivain de `StockBatch.quantity`.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN LOT QUI BOUGE SANS SA LIGNE DE REGISTRE EST UN LOT QUI MENT.             │
│                                                                              │
│ Les lots dérivaient du stock parce que chaque chemin les touchait (ou ne les │
│ touchait pas) à sa façon. Le registre ne tient que si TOUTE variation passe │
│ par `lots._ecrire`, qui écrit la quantité ET sa ligne. Ce balayage lit       │
│ l'AST de tout `apps/` et refuse :                                            │
│                                                                              │
│ - une affectation `x.quantity = …` / `x.quantity += …` sur un nom de lot ;   │
│ - `StockBatch.objects.create(…)` / `StockBatch(…)` ;                         │
│ - un `.update(quantity=…)` ou un `bulk_update_rows(…, quantity=…)` sur une   │
│   expression qui nomme `StockBatch` ou un lot.                               │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Un nom de lot se reconnaît à son NOM (`lot`, `batch`, `lots`, `batches`,
préfixe ou suffixe compris) : l'AST ne porte pas les types. C'est une
sur-approximation assumée, sans exception à ce jour.
"""
import ast
import re
from pathlib import Path

from django.test import SimpleTestCase

RACINE = Path(__file__).resolve().parents[2]
SEUL_ECRIVAIN = RACINE / 'inventory' / 'lots.py'
NOM_DE_LOT = re.compile(r'(^|_)(lot|lots|batch|batches)(_|$)', re.IGNORECASE)


def _nom(noeud) -> str:
    if isinstance(noeud, ast.Name):
        return noeud.id
    if isinstance(noeud, ast.Attribute):
        return noeud.attr
    if isinstance(noeud, ast.Call):
        return _nom(noeud.func)
    if isinstance(noeud, ast.Subscript):
        return _nom(noeud.value)
    return ''


def _chaine(noeud) -> str:
    """Tous les noms d'une expression pointée : `a.b(c).d` → 'a b c d'."""
    return ' '.join(
        _nom(n) for n in ast.walk(noeud)
        if isinstance(n, (ast.Name, ast.Attribute))
    )


def _vise_un_lot(noeud) -> bool:
    texte = _chaine(noeud)
    return 'StockBatch' in texte or any(
        NOM_DE_LOT.search(mot) for mot in texte.split()
    )


def fautes_du_fichier(chemin: Path) -> list[str]:
    arbre = ast.parse(chemin.read_text(encoding='utf-8'))
    fautes = []
    for noeud in ast.walk(arbre):
        cibles = []
        if isinstance(noeud, ast.Assign):
            cibles = noeud.targets
        elif isinstance(noeud, (ast.AugAssign, ast.AnnAssign)):
            cibles = [noeud.target]
        for cible in cibles:
            if (
                isinstance(cible, ast.Attribute) and cible.attr == 'quantity'
                and NOM_DE_LOT.search(_nom(cible.value) or '')
            ):
                fautes.append(f"{chemin.name}:{noeud.lineno} affecte {_nom(cible.value)}.quantity")

        if not isinstance(noeud, ast.Call):
            continue
        fonction = noeud.func
        # StockBatch(…) et StockBatch.objects.create(…)
        if isinstance(fonction, ast.Name) and fonction.id == 'StockBatch':
            fautes.append(f"{chemin.name}:{noeud.lineno} construit un StockBatch")
        if (
            isinstance(fonction, ast.Attribute) and fonction.attr in ('create', 'bulk_create')
            and 'StockBatch' in _chaine(fonction.value)
        ):
            fautes.append(f"{chemin.name}:{noeud.lineno} crée un StockBatch")
        # .update(quantity=…) sur un lot
        mots = {k.arg for k in noeud.keywords}
        if 'quantity' not in mots:
            continue
        if isinstance(fonction, ast.Attribute) and fonction.attr == 'update' and _vise_un_lot(fonction.value):
            fautes.append(f"{chemin.name}:{noeud.lineno} met à jour la quantité d'un lot en masse")
        if _nom(fonction) == 'bulk_update_rows' and noeud.args and _vise_un_lot(noeud.args[0]):
            fautes.append(f"{chemin.name}:{noeud.lineno} met à jour la quantité d'un lot en masse")
    return fautes


def _fichiers():
    for chemin in sorted(RACINE.rglob('*.py')):
        parties = set(chemin.parts)
        if 'migrations' in parties or 'tests' in parties:
            continue
        if chemin == SEUL_ECRIVAIN:
            continue
        yield chemin


class SeulEcrivainTests(SimpleTestCase):
    def test_le_balayage_balaie(self):
        self.assertGreater(len(list(_fichiers())), 150)

    def test_le_balayage_mord(self):
        import tempfile

        with tempfile.TemporaryDirectory() as dossier:
            faux = Path(dossier) / 'faux.py'
            faux.write_text(
                "def f(lot, qs):\n"
                "    lot.quantity += 1\n"
                "    StockBatch.objects.create(quantity=1)\n"
                "    lots_du_rayon.update(quantity=0)\n"
                "    StockBatch.objects.filter(id=1).update(quantity=0)\n",
                encoding='utf-8',
            )
            self.assertEqual(len(fautes_du_fichier(faux)), 4)

    def test_seul_lots_py_ecrit_la_quantite_d_un_lot(self):
        fautes = [f for chemin in _fichiers() for f in fautes_du_fichier(chemin)]
        self.assertEqual(fautes, [], "\n".join(fautes))

    def test_lots_py_ecrit_bien_la_quantite(self):
        # Le contrôle en sens inverse : si le seul écrivain cessait de l'être,
        # le balayage ci-dessus passerait au vert sur un module qui n'écrit plus.
        self.assertTrue(fautes_du_fichier(SEUL_ECRIVAIN))
