"""
Le bilan de caisse : l'Actif, le Passif et la Synthèse d'une fenêtre.

Trois DOCUMENTS en plus des quatre rapports de caisse (jour, mois, année,
période), proposés sur le mois, l'année et la période, au menu « Exporter » et
dans la fenêtre « Bilan de caisse » du back-office et du terminal :

- **Actif** : toutes les ENTRÉES du tiroir, un montant par motif, puis le total ;
- **Passif** : toutes les SORTIES, un montant par motif, puis le total ;
- **Synthèse** : le report à nouveau, les motifs d'entrée et le total de
  l'actif, les motifs de sortie et le total du passif, le solde de la période,
  l'écart de conversion et le solde de fin.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE LISTE À PLAT DE MOTIFS, ET UN SEUL TOTAL.                               │
│                                                                              │
│ Ni rubrique (« Les entrées », « Apport en capital »), ni sous-total :        │
│ décision du 2026-12-03. Un apport en capital est un motif comme un autre,    │
│ trié avec eux ; il n'y a donc plus de « Résultat hors apports ».            │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN MOTIF EST UNE CATÉGORIE, SAUF CE QUI VIENT DU COMPTOIR.                  │
│                                                                              │
│ Une entrée saisie avec une catégorie a la ligne de sa catégorie. Les ventes  │
│ et les recouvrements n'en ont jamais : ils ont leur ligne nommée. Un apport  │
│ de fonds sans catégorie a la sienne (« Apports de fonds »). Tout le reste    │
│ sans catégorie (avances, remboursements fournisseurs, ajustements) tombe     │
│ dans « Autres entrées ». Côté sorties, la catégorie de dépense (de la        │
│ dépense ou de la sortie manuelle), sinon le type.                            │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ LA MONNAIE RENDUE SE DÉDUIT DES VENTES.                                     │
│                                                                              │
│ Un client paie 575 $ avec 1 700 000 FC : le tiroir reçoit les francs et     │
│ rend la monnaie en francs. « Ventes » se lit NETTE (encaissé moins rendu),   │
│ et deux sous-lignes en donnent le détail - sans elles, une vente réglée en   │
│ dollars et rendue en francs ferait une ligne « Ventes » NÉGATIVE en francs   │
│ que personne ne comprendrait. La monnaie n'est donc jamais au Passif, et la  │
│ Synthèse tombe toujours juste avec le tiroir, devise par devise.             │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE COLONNE PAR DEVISE, ET UN TOTAL CONVERTI À CÔTÉ.                        │
│                                                                              │
│ Chaque montant reste dans sa monnaie. La colonne « converti » ne remplace    │
│ rien : les flux au taux FIGÉ de chaque mouvement, les soldes au taux DU JOUR │
│ (`soldes.taux_du_jour`). D'où l'« Écart de conversion », seul dans la        │
│ colonne convertie, qui la fait tomber juste. À une seule devise, la colonne  │
│ répéterait celle de la devise : elle n'existe pas (`show_converted`).        │
└──────────────────────────────────────────────────────────────────────────────┘

Les lignes de vue (`lignes_de_vue`) servent la fenêtre ET le document : le
fichier ne peut pas dire autre chose que l'écran qui l'a déclenché.
"""
import unicodedata
from collections import OrderedDict
from decimal import Decimal

from django.db.models import Count, Sum, UUIDField
from django.db.models.functions import Coalesce

from apps.core.report_params import format_day

from .soldes import ZERO, CHAMP_CONVERTI, convertir, en_chaine, montant_converti

#: Le sens d'un motif : il est à l'Actif ou au Passif.
ENTREES = 'entrees'
SORTIES = 'sorties'

VENTES = 'ventes'
RECOUVREMENTS = 'type:debt_collection'
APPORTS_DE_FONDS = 'apports_de_fonds'
AUTRES_ENTREES = 'autres_entrees'
AUTRES_SORTIES = 'autres_sorties'

#: Les deux sous-lignes de « Ventes ».
ENCAISSE = 'encaisse'
MONNAIE = 'monnaie'
LIBELLES_DETAIL = OrderedDict([
    (ENCAISSE, 'Encaissé'),
    (MONNAIE, 'Dont monnaie rendue'),
])

#: Les lignes qui ne viennent pas d'une catégorie, dans l'ordre « comptoir d'abord ».
LIGNES_TYPEES = OrderedDict([
    (VENTES, 'Ventes'),
    (RECOUVREMENTS, 'Recouvrements de créances'),
    (APPORTS_DE_FONDS, 'Apports de fonds'),
    ('type:purchase', 'Achats fournisseurs'),
    ('type:sale_return', 'Remboursements clients'),
    ('type:fund_out', 'Retraits de fonds'),
    ('type:adjustment_out', 'Ajustements de caisse'),
    ('depenses_non_classees', 'Dépenses non classées'),
    (AUTRES_ENTREES, 'Autres entrées'),
    (AUTRES_SORTIES, 'Autres sorties'),
])

#: Les libellés de solde, selon la portée de la fenêtre.
LIBELLES_SOLDE = {
    'monthly': ('Solde du mois', 'Solde de fin de mois'),
    'annual': ("Solde de l'année", "Solde de fin d'année"),
    'custom': ('Solde de la période', 'Solde de fin de période'),
}

#: Le bilan ne se tire pas sur une journée : c'est un document de mois.
PORTEES_DU_BILAN = tuple(LIBELLES_SOLDE)
REFUS_PORTEE = "Le bilan de caisse se tire sur un mois, une année ou une période."

VUES = ('actif', 'passif', 'synthese')

#: Les tris proposés, alphabétique par défaut. « Autres » ferme toujours.
TRIS = OrderedDict([
    ('alpha', 'Ordre alphabétique'),
    ('montant_desc', 'Montant décroissant'),
    ('montant_asc', 'Montant croissant'),
    ('comptoir', "Comptoir d'abord"),
    ('nombre', 'Nombre de mouvements'),
])
TRI_DEFAUT = 'alpha'

STYLE_LIGNE = 'line'
STYLE_DETAIL = 'detail'
STYLE_TOTAL = 'total'
STYLE_GRAND_TOTAL = 'grand_total'


def classer(direction, movement_type, *, categorie_entree=None, categorie_sortie=None):
    """
    Le sens, la ligne et la sous-ligne d'un mouvement :
    `(sens, cle_de_ligne, detail)`, `detail` valant None hors des ventes.

    Pur, et la précédence est celle-ci, dans l'ordre :

    - entrée portant une catégorie : la ligne de sa catégorie, apport de fonds
      compris ;
    - apport de fonds sans catégorie : « Apports de fonds » ;
    - vente : « Ventes », sous-ligne « Encaissé » ;
    - recouvrement : « Recouvrements de créances » ;
    - toute autre entrée : « Autres entrées » ;
    - monnaie rendue (sortie) : « Ventes », sous-ligne « Dont monnaie rendue »,
      montant compté en NÉGATIF par l'appelant ;
    - sortie portant une catégorie de dépense (par la dépense OU directement) :
      une ligne par catégorie ;
    - autre sortie : par type, et « Autres sorties » pour tout le reste.

    Aucun mouvement ne peut tomber hors d'une ligne : la somme des lignes égale
    les entrées et les sorties du rapport, à la monnaie près (déplacée).
    """
    if direction == 'in':
        if categorie_entree:
            return ENTREES, f'entree:{categorie_entree}', None
        if movement_type == 'fund_in':
            return ENTREES, APPORTS_DE_FONDS, None
        if movement_type == 'sale':
            return ENTREES, VENTES, ENCAISSE
        if movement_type == 'debt_collection':
            return ENTREES, RECOUVREMENTS, None
        return ENTREES, AUTRES_ENTREES, None

    if movement_type == 'change':
        return ENTREES, VENTES, MONNAIE
    if categorie_sortie:
        return SORTIES, f'sortie:{categorie_sortie}', None
    if movement_type == 'expense':
        return SORTIES, 'depenses_non_classees', None
    if movement_type in ('purchase', 'sale_return', 'fund_out'):
        return SORTIES, f'type:{movement_type}', None
    if movement_type == 'adjustment':
        return SORTIES, 'type:adjustment_out', None
    return SORTIES, AUTRES_SORTIES, None


def _agregats(movements):
    """
    Une requête groupée sur des IDENTIFIANTS, jamais des noms : une catégorie
    renommée garderait sinon deux lignes.

    `.order_by()` AVANT `values()` : la fenêtre trie parfois, et un tri
    explicite entre dans le GROUP BY. Le résultat resterait juste - chaque
    rangée est ADDITIONNÉE à sa ligne - mais la requête rendrait une rangée par
    mouvement au lieu d'une par motif.
    """
    return movements.order_by().annotate(
        cat_sortie=Coalesce(
            'expense__category_id', 'expense_category_id', output_field=UUIDField(),
        ),
    ).values(
        'direction', 'movement_type', 'currency', 'income_category_id', 'cat_sortie',
    ).annotate(
        total=Sum('amount', default=ZERO),
        nombre=Count('id'),
        converti=Sum(montant_converti(), output_field=CHAMP_CONVERTI),
    )


def _vide(devises):
    return {'amounts': {d: ZERO for d in devises}, 'count': 0, 'converted': Decimal('0')}


def _ajouter(cible, devise, montant, nombre, converti):
    cible['amounts'][devise] = cible['amounts'].get(devise, ZERO) + montant
    cible['count'] += nombre
    cible['converted'] += converti or Decimal('0')


def _somme(lignes, devises):
    total = _vide(devises)
    for ligne in lignes:
        for d in devises:
            total['amounts'][d] += ligne['amounts'].get(d, ZERO)
        total['count'] += ligne['count']
        total['converted'] += ligne['converted']
    return total


def _diff(a, b, devises):
    return {
        'amounts': {d: a['amounts'][d] - b['amounts'][d] for d in devises},
        'count': None,
        'converted': a['converted'] - b['converted'],
    }


def _categorie_du_motif(cle, cat_entree, cat_sortie):
    """La catégorie que désigne une clé de motif, ou None pour un motif typé."""
    if cle.startswith('entree:'):
        return cat_entree
    if cle.startswith('sortie:'):
        return cat_sortie
    return None


def _nature_du_motif(cle, categorie) -> str:
    """`category`, `other` (« Autres entrées », « Autres sorties ») ou `type`."""
    if categorie:
        return 'category'
    if cle in (AUTRES_ENTREES, AUTRES_SORTIES):
        return 'other'
    return 'type'


def construire_bilan(movements, *, devises, ouverture, principale, scope,
                     libelle, debut, fin, taux, tri=TRI_DEFAUT) -> dict:
    """
    Le bilan d'une fenêtre, montants en `Decimal`. `bilan_en_json` le sérialise.

    `devises` et `ouverture` viennent du rapport de la même fenêtre
    (`CashMovementViewSet._rapport_de_caisse`) : les deux disent les mêmes
    colonnes et le même report à nouveau. `taux` est le taux du jour de chaque
    devise (`soldes.taux_du_jour`), pour les seuls soldes.
    """
    from .models import ExpenseCategory, IncomeCategory

    agregats = list(_agregats(movements))
    # Les catégories inactives comprises : une rubrique retirée a encore un
    # passé, et c'est ce passé qu'un rapport lit.
    entrees = {
        c.id: c for c in IncomeCategory.objects.filter(
            id__in={a['income_category_id'] for a in agregats if a['income_category_id']},
        )
    }
    sorties = {
        c.id: c for c in ExpenseCategory.objects.filter(
            id__in={a['cat_sortie'] for a in agregats if a['cat_sortie']},
        )
    }

    lignes_par_sens = {ENTREES: {}, SORTIES: {}}
    for a in agregats:
        cat_entree = entrees.get(a['income_category_id'])
        cat_sortie = sorties.get(a['cat_sortie'])
        sens, cle, detail = classer(
            a['direction'], a['movement_type'],
            categorie_entree=cat_entree.id if cat_entree else None,
            categorie_sortie=cat_sortie.id if cat_sortie else None,
        )
        categorie = _categorie_du_motif(cle, cat_entree, cat_sortie)
        ligne = lignes_par_sens[sens].setdefault(cle, {
            'key': cle,
            'label': categorie.name if categorie else LIGNES_TYPEES[cle],
            'kind': _nature_du_motif(cle, categorie),
            'category_id': str(categorie.id) if categorie else None,
            'color': categorie.color if categorie else None,
            'details': OrderedDict(),
            **_vide(devises),
        })
        montant = a['total']
        # `montant_converti` est signé (une sortie en négatif).
        converti = a['converti'] or Decimal('0')
        if sens == SORTIES:
            # Le Passif se lit en positif, comme ses colonnes par devise.
            converti = -converti
        elif a['direction'] == 'out':
            # La monnaie rendue : une sortie DÉDUITE des ventes, donc négative.
            montant = -montant
        if detail:
            sous = ligne['details'].setdefault(detail, {
                'key': f'{cle}:{detail}', 'label': LIBELLES_DETAIL[detail], **_vide(devises),
            })
            _ajouter(sous, a['currency'], montant, a['nombre'], converti)
            # « Ventes » compte les ENCAISSEMENTS : rendre la monnaie n'est pas
            # une vente de plus.
            nombre = a['nombre'] if detail == ENCAISSE else 0
        else:
            nombre = a['nombre']
        _ajouter(ligne, a['currency'], montant, nombre, converti)

    lignes = {}
    for sens, par_cle in lignes_par_sens.items():
        rangees = list(par_cle.values())
        for ligne in rangees:
            # Les sous-lignes dans un ordre fixe : encaissé, puis la monnaie.
            ligne['details'] = [
                ligne['details'][k] for k in LIBELLES_DETAIL if k in ligne['details']
            ]
        lignes[sens] = ranger(rangees, tri)

    actif = _somme(lignes[ENTREES], devises)
    passif = _somme(lignes[SORTIES], devises)
    net = _diff(actif, passif, devises)

    report = {d: ouverture.get(d, ZERO) for d in devises}
    fin_ = {d: report[d] + net['amounts'][d] for d in devises}
    report_converti = convertir(report, taux)
    fin_converti = convertir(fin_, taux)
    ecart = (
        None if report_converti is None or fin_converti is None
        else fin_converti - (report_converti + net['converted'])
    )

    solde, fin_de = LIBELLES_SOLDE[scope]
    return {
        'scope': scope,
        'label': libelle,
        'date_from': debut.isoformat(),
        'date_to': fin.isoformat(),
        'primary_currency': principale,
        'currencies': list(devises),
        'converted_currency': principale,
        'show_converted': len(devises) > 1,
        'tri': tri,
        'tri_label': TRIS[tri],
        'opening': {'amounts': report, 'count': None, 'converted': report_converti},
        'total_in': actif,
        'total_out': passif,
        'net': net,
        'conversion_gap': ecart,
        'closing': {'amounts': fin_, 'count': None, 'converted': fin_converti},
        'labels': {
            'opening': f"Report à nouveau au {format_day(debut.isoformat())}",
            'net': solde,
            'closing': fin_de,
        },
        'lines': lignes,
    }


def _sans_accents(texte):
    """« Écart » se range avec les E : l'ordre alphabétique ignore les accents."""
    return ''.join(
        c for c in unicodedata.normalize('NFD', texte.lower())
        if unicodedata.category(c) != 'Mn'
    )


def ranger(lignes, tri=TRI_DEFAUT) -> list:
    """
    Les lignes d'un sens (l'Actif ou le Passif) dans l'ordre du tri choisi.

    « Autres entrées » et « Autres sorties » restent TOUJOURS en dernier : elles
    regroupent ce qu'aucun motif ne nomme, et les remonter en tête sous un tri
    par montant ferait lire un fourre-tout comme le premier poste de la caisse.
    Les sous-lignes de « Ventes » restent attachées à elle (elles vivent dans
    `details`, pas dans la liste).
    """
    if tri not in TRIS:
        raise ValueError(f'Tri inconnu : {tri}')
    autres = [l for l in lignes if l['kind'] == 'other']
    rangees = [l for l in lignes if l['kind'] != 'other']

    def alpha(l):
        return (_sans_accents(l['label']), l['key'])

    if tri == 'montant_desc':
        rangees.sort(key=lambda l: (-l['converted'], alpha(l)))
    elif tri == 'montant_asc':
        rangees.sort(key=lambda l: (l['converted'], alpha(l)))
    elif tri == 'nombre':
        rangees.sort(key=lambda l: (-l['count'], alpha(l)))
    elif tri == 'comptoir':
        ordre = list(LIGNES_TYPEES)
        rangees.sort(key=lambda l: (
            (0, ordre.index(l['key'])) if l['kind'] == 'type' else (1, 0), alpha(l),
        ))
    else:
        rangees.sort(key=alpha)
    return rangees + autres


def _rang(cle, libelle, style, valeurs=None):
    valeurs = valeurs or {}
    return {
        'key': cle,
        'label': libelle,
        'style': style,
        'amounts': valeurs.get('amounts'),
        'count': valeurs.get('count'),
        'converted': valeurs.get('converted'),
    }


def _motifs(bilan, sens):
    """Les motifs d'un sens, chacun suivi de ses sous-lignes, sans intertitre."""
    rangs = []
    for ligne in bilan['lines'][sens]:
        rangs.append(_rang(f"{sens}:{ligne['key']}", ligne['label'], STYLE_LIGNE, ligne))
        rangs += [
            _rang(f"{sens}:{d['key']}", d['label'], STYLE_DETAIL, d) for d in ligne['details']
        ]
    return rangs


def lignes_de_vue(bilan, vue) -> list:
    """
    Les lignes de l'Actif, du Passif ou de la Synthèse, montants en `Decimal`.

    Chaque rang porte `amounts`, `count` (None sur un solde) et `converted`
    (None quand un taux manque). Aucun intertitre, aucun sous-total : la liste
    des motifs, puis UN total.
    """
    total_actif = _rang('total:actif', "Total de l'actif", STYLE_GRAND_TOTAL, bilan['total_in'])
    total_passif = _rang('total:passif', 'Total du passif', STYLE_GRAND_TOTAL, bilan['total_out'])
    if vue == 'actif':
        return _motifs(bilan, ENTREES) + [total_actif]
    if vue == 'passif':
        return _motifs(bilan, SORTIES) + [total_passif]
    if vue == 'synthese':
        libelles = bilan['labels']
        rangs = (
            [_rang('opening', libelles['opening'], STYLE_TOTAL, bilan['opening'])]
            + _motifs(bilan, ENTREES)
            + [{**total_actif, 'style': STYLE_TOTAL}]
            + _motifs(bilan, SORTIES)
            + [{**total_passif, 'style': STYLE_TOTAL}]
            + [_rang('net', libelles['net'], STYLE_TOTAL, bilan['net'])]
        )
        if bilan['show_converted']:
            # L'écart ne vit que dans la colonne convertie : par devise, le
            # report plus le solde de la période font exactement le solde de fin.
            rangs.append(_rang('conversion_gap', 'Écart de conversion', STYLE_LIGNE, {
                'amounts': {d: None for d in bilan['currencies']},
                'count': None,
                'converted': bilan['conversion_gap'],
            }))
        rangs.append(
            _rang('closing', libelles['closing'], STYLE_GRAND_TOTAL, bilan['closing'])
        )
        return rangs
    raise ValueError(f'Vue inconnue : {vue}')


def bilan_en_json(bilan) -> dict:
    """Le bilan tel qu'il voyage : montants en chaînes, et ses trois vues."""
    def montants(m):
        return None if m is None else {
            d: (None if v is None else en_chaine(v)) for d, v in m.items()
        }

    def converti(v):
        return None if v is None else en_chaine(v)

    def rang(r):
        return {**r, 'amounts': montants(r['amounts']), 'converted': converti(r['converted'])}

    def valeurs(v):
        return {'amounts': montants(v['amounts']), 'count': v['count'],
                'converted': converti(v['converted'])}

    return {
        **{k: v for k, v in bilan.items() if k not in (
            'opening', 'total_in', 'total_out', 'net', 'closing',
            'conversion_gap', 'lines',
        )},
        'opening': valeurs(bilan['opening']),
        'total_in': valeurs(bilan['total_in']),
        'total_out': valeurs(bilan['total_out']),
        'net': valeurs(bilan['net']),
        'closing': valeurs(bilan['closing']),
        'conversion_gap': converti(bilan['conversion_gap']),
        'tris': [{'value': k, 'label': v} for k, v in TRIS.items()],
        'vues': {vue: [rang(r) for r in lignes_de_vue(bilan, vue)] for vue in VUES},
    }
