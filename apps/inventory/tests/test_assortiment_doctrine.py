"""
Garde-fou : l'assortiment ne s'écrit QUE par `apps/inventory/assortiment.py`.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE ÉCRITURE QUI CONTOURNE LE SERVICE CONTOURNE AUSSI SES RÈGLES.           │
│                                                                              │
│ Le service pose `updated_at` (sans lui, le tirage ne verrait pas la ligne), │
│ écrit l'événement du geste, vérifie ce qui bloque un retrait et restaure la │
│ ligne existante au lieu d'en créer une seconde (contrainte d'unicité).      │
│ Un `ProductAvailability.objects.create(...)` écrit ailleurs ferait l'inverse│
│ de chacun, sans erreur.                                                     │
└──────────────────────────────────────────────────────────────────────────────┘

Lu sur l'AST : un appel `<…>.create`, `bulk_create`, `update`, `delete`,
`get_or_create`, `update_or_create`, `restore` ou `soft_delete` dont la chaîne
nomme `ProductAvailability` (le journal des gestes, `ProductAvailabilityEvent`,
suit la même règle). Les migrations sont exemptées : la reprise écrit ses
lignes à la main, sur les modèles historiques.
"""
import ast
from pathlib import Path

from django.test import SimpleTestCase

RACINE = Path(__file__).resolve().parents[2]
AUTORISE = RACINE / 'inventory' / 'assortiment.py'
ECRITURES = {
    'create', 'bulk_create', 'update', 'delete', 'get_or_create',
    'update_or_create', 'restore', 'soft_delete', 'bulk_update',
}
MODELES = ('ProductAvailability', 'ProductAvailabilityEvent')


def _chaine(noeud):
    """Le texte d'une chaîne d'appels : `ProductAvailability._base_manager.filter(...)`."""
    try:
        return ast.unparse(noeud)
    except Exception:  # pragma: no cover
        return ''


def ecritures_hors_service(fichiers):
    fautes = []
    for chemin in fichiers:
        arbre = ast.parse(chemin.read_text(encoding='utf-8'), filename=str(chemin))
        for noeud in ast.walk(arbre):
            if not isinstance(noeud, ast.Call) or not isinstance(noeud.func, ast.Attribute):
                continue
            if noeud.func.attr not in ECRITURES:
                continue
            recepteur = _chaine(noeud.func.value)
            if any(m in recepteur for m in MODELES):
                fautes.append(f"{chemin.relative_to(RACINE.parent)}:{noeud.lineno} {recepteur}.{noeud.func.attr}")
    return fautes


def fichiers_balayes():
    return [
        p for p in RACINE.rglob('*.py')
        if '/migrations/' not in str(p) and '/tests/' not in str(p) and p != AUTORISE
    ]


class EcritureDeLAssortimentTests(SimpleTestCase):

    def test_le_balayage_balaie_le_depot(self):
        self.assertGreater(len(fichiers_balayes()), 150)

    def test_aucune_ecriture_hors_du_service(self):
        self.assertEqual(ecritures_hors_service(fichiers_balayes()), [])

    def test_le_balayage_MORD(self):
        import tempfile

        with tempfile.TemporaryDirectory() as dossier:
            faux = Path(dossier) / 'faux.py'
            faux.write_text(
                "from apps.inventory.models import ProductAvailability\n"
                "ProductAvailability.objects.create(product_id=1, warehouse_id=2)\n"
                "ProductAvailability._base_manager.filter(id=1).update(is_deleted=True)\n",
                encoding='utf-8',
            )
            global RACINE
            ancienne, RACINE = RACINE, Path(dossier)
            try:
                fautes = ecritures_hors_service([faux])
            finally:
                RACINE = ancienne
        self.assertEqual(len(fautes), 2)


# ┌──────────────────────────────────────────────────────────────────────────────┐
# │ TOUTE LIGNE DE STOCK QUI NAÎT OU SE REMPLIT PASSE PAR L'ASSORTIMENT.         │
# │                                                                              │
# │ Une entrée de stock vérifie que l'article est disponible ICI (et verrouille │
# │ la paire avant la ligne de stock) ; une remise CORRECTIVE le rend disponible│
# │ d'office. Un site qui écrit une ligne `Stock` sans l'un ou l'autre laisse le│
# │ filet de `Stock.save` réparer en silence, et c'est un défaut : le geste ne  │
# │ serait ni refusé à l'écran, ni tracé sous son vrai nom.                      │
# │                                                                              │
# │ Les exemptions sont NOMMÉES, avec leur motif : une sortie ne remplit rien.   │
# └──────────────────────────────────────────────────────────────────────────────┘
ECRITURES_DE_STOCK = {'create', 'get_or_create', 'update_or_create', 'bulk_create'}
GARDES = {'exiger_disponible_ici', 'exiger_disponibles', 'retablir_si_retire', 'rendre_disponible'}
EXEMPTES = {
    ('sales/services.py', 'apply_decrement'): (
        "une SORTIE : la vente a été contrôlée à sa création, et le règlement d'une "
        "ancienne vente à crédit n'est jamais refusé pour un assortiment"
    ),
    ('inventory/services.py', 'validate_inventory_session'): (
        "l'inventaire applique ses écarts sur les articles qu'il compte ; un retrait "
        "est refusé tant qu'il est en cours"
    ),
    ('sales/management/commands/fix_sale_status.py', 'handle'): (
        "régularisation d'une SORTIE de vente déjà émise"
    ),
}


def _corps_sans_fonctions_imbriquees(fonction):
    """Les nœuds d'une fonction, sans ceux de ses fonctions imbriquées."""
    a_voir = list(fonction.body)
    while a_voir:
        noeud = a_voir.pop()
        if isinstance(noeud, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield noeud
        a_voir.extend(ast.iter_child_nodes(noeud))


def _nom_appele(appel):
    if isinstance(appel.func, ast.Name):
        return appel.func.id
    if isinstance(appel.func, ast.Attribute):
        return appel.func.attr
    return ''


def ecritures_de_stock_sans_garde(fichiers, racine=None):
    """`(chemin relatif, fonction, ligne)` de chaque écriture de `Stock` non gardée."""
    racine = racine or RACINE
    fautes, vus = [], []
    for chemin in fichiers:
        relatif = str(chemin.relative_to(racine))
        arbre = ast.parse(chemin.read_text(encoding='utf-8'), filename=str(chemin))
        for fonction in ast.walk(arbre):
            if not isinstance(fonction, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            noeuds = list(_corps_sans_fonctions_imbriquees(fonction))
            ecritures = [
                n for n in noeuds
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in ECRITURES_DE_STOCK
                and _chaine(n.func.value).startswith('Stock.')
            ]
            if not ecritures:
                continue
            vus.append((relatif, fonction.name))
            gardee = any(isinstance(n, ast.Call) and _nom_appele(n) in GARDES for n in noeuds)
            if not gardee and (relatif, fonction.name) not in EXEMPTES:
                fautes.extend((relatif, fonction.name, e.lineno) for e in ecritures)
    return fautes, vus


def fichiers_du_depot():
    return [
        p for p in RACINE.rglob('*.py')
        if '/migrations/' not in str(p) and '/tests/' not in str(p)
    ]


class EcrituresDeStockGardeesTests(SimpleTestCase):

    def test_le_registre_trouve_les_sites(self):
        """Un balayage qui ne trouve rien passe au vert sans rien prouver."""
        _, vus = ecritures_de_stock_sans_garde(fichiers_du_depot())
        self.assertGreaterEqual(len(vus), 13, vus)

    def test_chaque_ecriture_de_stock_passe_par_l_assortiment(self):
        fautes, _ = ecritures_de_stock_sans_garde(fichiers_du_depot())
        self.assertEqual(fautes, [], (
            "Ces écritures de stock ne contrôlent ni ne rétablissent l'assortiment. "
            "Appelez `exiger_disponible_ici` (une entrée) ou `retablir_si_retire` (une "
            "remise corrective) avant le `get_or_create`, ou nommez l'exemption."
        ))

    def test_chaque_exemption_existe_encore(self):
        """Une exemption orpheline couvrirait la prochaine fonction de ce nom."""
        _, vus = ecritures_de_stock_sans_garde(fichiers_du_depot())
        self.assertEqual(set(EXEMPTES) - set(vus), set())

    def test_le_garde_fou_MORD(self):
        import tempfile

        with tempfile.TemporaryDirectory() as dossier:
            faux = Path(dossier) / 'faux.py'
            faux.write_text(
                "from apps.inventory.models import Stock\n"
                "def entrer(p, w):\n"
                "    Stock.objects.select_for_update().get_or_create(product=p, warehouse=w)\n"
                "def entrer_gardee(p, w):\n"
                "    exiger_disponible_ici(p.id, w.id)\n"
                "    Stock.objects.select_for_update().get_or_create(product=p, warehouse=w)\n",
                encoding='utf-8',
            )
            fautes, _ = ecritures_de_stock_sans_garde([faux], racine=Path(dossier))
        self.assertEqual(fautes, [('faux.py', 'entrer', 3)])
