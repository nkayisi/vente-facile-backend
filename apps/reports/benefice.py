"""
Le BÉNÉFICE, défini une seule fois pour tout le serveur.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE DÉPENSE NE TOUCHE JAMAIS LE BÉNÉFICE BRUT, ET SEULE UNE CHARGE TOUCHE    │
│ LE NET.                                                                      │
│                                                                              │
│ Signalé par les marchands : « quand on fait une dépense, ça déduit le        │
│ bénéfice ». Il y avait quatre façons de le calculer, et aucune n'était       │
│ juste partout :                                                              │
│                                                                              │
│ - le rapport par entrepôt retirait des ventes TTC toute dépense, BROUILLON   │
│   compris, sans retirer le coût des articles vendus ;                        │
│ - le bénéfice net retirait toute dépense payée, achat de marchandises        │
│   compris (compté une seconde fois, le coût étant déjà dans les ventes),     │
│   retrait du propriétaire compris ;                                          │
│ - le tableau de bord calculait le brut en TTC, sur les seules ventes         │
│   réglées, sans repli sur le coût du catalogue ;                             │
│ - aucun ne déduisait les retours clients.                                    │
│                                                                              │
│ La règle, arrêtée avec l'utilisateur :                                       │
│                                                                              │
│ - BRUT = CA hors taxe net (`subtotal - discount_amount`, cagnotte comprise)  │
│   − coût des articles vendus − part HT des retours + coût des articles       │
│   revenus en rayon. Toute vente émise compte, crédit compris                 │
│   (`STATUTS_VENDUS`), au jour de la vente. Un retour compte au jour où il    │
│   est approuvé.                                                              │
│ - NET = brut − CHARGES. Une charge est une sortie de caisse non annulée dont │
│   la catégorie est de nature « charge », au JOUR OÙ L'ARGENT SORT. Un        │
│   brouillon, une dépense approuvée mais pas payée, un achat de marchandises, │
│   un retrait du propriétaire ou un équipement n'y entrent jamais.            │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ LES CHARGES SE LISENT SUR LES SORTIES DE CAISSE, PAS SUR `Expense`.          │
│                                                                              │
│ Une dépense payée crée toujours sa sortie, liée par `expense` ; une sortie   │
│ manuelle du terminal porte directement `expense_category`. Lire la caisse    │
│ couvre les deux, compte chaque dépense UNE fois, et date la charge au jour   │
│ du paiement. C'est aussi le classement du bilan de caisse                    │
│ (`Coalesce(expense__category, expense_category)`) : les charges de ce        │
│ rapport se rapprochent ligne à ligne du Passif.                              │
│                                                                              │
│ ⚠ La monnaie rendue (`change`) n'est jamais une charge : le bilan la range   │
│ sous les ventes, et ce module suit la même précédence.                       │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ LES ARRONDIS : UN SEUL, AU SOU, PAR VENTE ET PAR LIGNE, DEMI LOIN DE ZÉRO.   │
│                                                                              │
│ Le CA d'une vente est arrondi une fois en devise principale (`Round` SQL,    │
│ qui arrondit le demi loin de zéro, comme `ROUND_HALF_UP` de Python). Sa      │
│ répartition par ligne retombe EXACTEMENT sur ce chiffre (le reste va à la    │
│ dernière ligne) : la somme des bénéfices par produit égale le brut, au sou.  │
│ Le terminal applique la même règle en centimes entiers.                      │
└──────────────────────────────────────────────────────────────────────────────┘

Le module reçoit des querysets DÉJÀ bornés au périmètre du demandeur : il ne
lit jamais la requête, ce qui permet au tableau de bord et aux rapports de le
partager sans partager leur façon de résoudre le membre.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from django.db.models import (
    Case, CharField, Count, DecimalField, ExpressionWrapper, F, Q, Sum, UUIDField,
    Value, When,
)
from django.db.models.functions import Coalesce, Round

from apps.cashbook import natures
from apps.cashbook.services import primary_sum
from apps.cashbook.soldes import debut_du_jour

#: Toute vente émise : réglée, réglée en partie, ou à crédit sans acompte.
#: Un brouillon n'est pas une vente, une vente annulée ou remboursée n'en est
#: plus une. UNE seule constante : la liste vivait en trois copies différentes.
STATUTS_VENDUS = ('pending', 'partially_paid', 'completed')

SOU = Decimal('0.01')
ZERO = Decimal('0')
_MONNAIE = DecimalField(max_digits=24, decimal_places=6)


def sou(valeur) -> Decimal:
    """Au sou, le demi LOIN DE ZÉRO : la règle du `Round` de PostgreSQL."""
    return Decimal(valeur or 0).quantize(SOU, rounding=ROUND_HALF_UP)


def marge(benefice, chiffre_affaires) -> Optional[Decimal]:
    """
    Le bénéfice rapporté au CA, ou None quand il n'y a pas de CA à rapporter.

    ⚠ Une marge peut dépasser ±1000 % (un CA de 10, un loyer de 5 000 sur la
    journée) : le serializer la porte sur douze chiffres. Elle valait cinq, et
    `profit_margins` répondait 500 sur une journée creuse où l'on paie le loyer.
    """
    if not chiffre_affaires or chiffre_affaires <= 0:
        return None
    return (Decimal(benefice) / Decimal(chiffre_affaires) * 100).quantize(
        SOU, rounding=ROUND_HALF_UP,
    )


# ─────────────────────────────────────────────────────────────── les ventes

def taux_de_ligne(item, sale) -> Decimal:
    """
    Le taux qui ramène une ligne en devise principale.

    Une ligne annoncée dans une autre devise que sa facture porte le sien ;
    sinon c'est celui de la VENTE. ⚠ Les lignes d'avant la devise par ligne ont
    `price_currency` vide et un taux de 1 : prendre `price_exchange_rate` sans
    condition diviserait leur recette par deux mille huit cents.
    """
    devise = (item.price_currency or '').strip()
    if devise and devise != (sale.currency or '').strip():
        return Decimal(item.price_exchange_rate or 1)
    return Decimal(sale.exchange_rate or 1)


def taux_de_ligne_expr(prefixe: str = '') -> Case:
    """`taux_de_ligne` en SQL, pour agréger des lignes sans les charger."""
    p = prefixe
    return Case(
        When(
            ~Q(**{f'{p}price_currency': ''}) & ~Q(**{f'{p}price_currency': F(f'{p}sale__currency')}),
            then=F(f'{p}price_exchange_rate'),
        ),
        default=F(f'{p}sale__exchange_rate'),
        output_field=DecimalField(max_digits=20, decimal_places=12),
    )


def ca_ht_de_vente_expr() -> Round:
    """Le CA HT d'une vente en devise principale, arrondi au sou (sur `Sale`)."""
    return Round(
        ExpressionWrapper(
            (F('subtotal') - F('discount_amount')) * F('exchange_rate'),
            output_field=_MONNAIE,
        ),
        2,
    )


def _cout_unitaire_expr() -> Case:
    """Le coût figé sur la ligne (FIFO) s'il existe, sinon celui du catalogue."""
    return Case(
        When(cost_price__gt=0, then=F('cost_price')),
        default=Coalesce(F('product__cost_price'), Value(ZERO)),
        output_field=DecimalField(max_digits=15, decimal_places=2),
    )


def cout_de_ligne_expr() -> Round:
    """Le coût d'une ligne, arrondi au sou (sur `SaleItem`). Jamais converti :
    le catalogue n'a pas de devise, il est DÉJÀ en principale."""
    return Round(
        ExpressionWrapper(F('quantity') * _cout_unitaire_expr(), output_field=_MONNAIE),
        2,
    )


def cout_unitaire(item) -> Decimal:
    cp = item.cost_price or ZERO
    if cp > 0:
        return Decimal(cp)
    return Decimal(getattr(item.product, 'cost_price', None) or ZERO)


def cout_de_ligne(item, quantite=None) -> Decimal:
    q = item.quantity if quantite is None else quantite
    return sou(Decimal(q) * cout_unitaire(item))


def ca_ht_de_vente(sale) -> Decimal:
    return sou((Decimal(sale.subtotal or 0) - Decimal(sale.discount_amount or 0))
               * Decimal(sale.exchange_rate or 1))


def recettes_ht_par_ligne(sale, items=None) -> list:
    """
    `[(ligne, recette HT en principale)]`, la somme égale `ca_ht_de_vente(sale)`.

    La recette de la vente est répartie au prorata de la base de chaque ligne
    (`subtotal - discount_amount`, ramenée en principale par SON taux) : la
    remise globale et la cagnotte, qui ne sont portées par aucune ligne, se
    répartissent ainsi d'elles-mêmes. Le reste d'arrondi va à la DERNIÈRE
    ligne.

    ⚠ Les lignes sont triées par identifiant. `SaleItem` n'a pas d'ordre
    déclaré : sans tri, la ligne qui prend le reste changerait d'un appel à
    l'autre, et le bénéfice d'un produit avec elle. Le terminal trie de même
    (l'ordre des chaînes d'UUID est l'ordre de PostgreSQL).
    """
    lignes = sorted(items if items is not None else sale.items.all(), key=lambda i: str(i.id))
    if not lignes:
        return []
    cible = ca_ht_de_vente(sale)
    bases = [
        (Decimal(i.subtotal or 0) - Decimal(i.discount_amount or 0)) * taux_de_ligne(i, sale)
        for i in lignes
    ]
    somme = sum(bases, ZERO)
    if somme <= 0:
        bases = [Decimal(i.subtotal or 0) * taux_de_ligne(i, sale) for i in lignes]
        somme = sum(bases, ZERO)
    if somme <= 0:
        bases = [Decimal(1)] * len(lignes)
        somme = Decimal(len(lignes))

    resultat, cumul = [], ZERO
    for index, (ligne, base) in enumerate(zip(lignes, bases)):
        if index == len(lignes) - 1:
            part = cible - cumul
        else:
            part = sou(cible * base / somme)
            cumul += part
        resultat.append((ligne, part))
    return resultat


def chiffres_des_ventes(ventes) -> dict:
    """
    CA HT et coût des ventes, en DEUX agrégats.

    ⚠ Mêler dans un seul `aggregate` un `Sum` sur la vente et un `Sum` sur ses
    lignes joint les lignes, et chaque vente est comptée UNE FOIS PAR LIGNE
    (mesuré : 107 356,40 devenait 217 227,70). Le tableau de bord l'a payé.
    """
    from apps.sales.models import SaleItem

    v = ventes.order_by().aggregate(
        ca=Coalesce(Sum(ca_ht_de_vente_expr()), ZERO, output_field=_MONNAIE),
        nombre=Count('id'),
    )
    lignes = SaleItem.objects.filter(sale__in=ventes.order_by().values('id'))
    c = lignes.aggregate(
        cout=Coalesce(Sum(cout_de_ligne_expr()), ZERO, output_field=_MONNAIE),
        sans_cout=Count('id', filter=Q(cost_price__lte=0) & (
            Q(product__cost_price__isnull=True) | Q(product__cost_price__lte=0)
        )),
    )
    return {
        'ca_ht': sou(v['ca']),
        'cout': sou(c['cout']),
        'nombre': v['nombre'] or 0,
        'lignes_sans_cout': c['sans_cout'] or 0,
    }


# ─────────────────────────────────────────────────────────────── les retours

def retours_de_la_fenetre(retours, debut: date, fin: date):
    """
    Les retours APPROUVÉS dans la fenêtre, au jour de leur approbation.

    `approved_at` est posé par `approve_return` à l'heure de l'acte ; un retour
    ancien qui n'en aurait pas se date à son retour au comptoir. Bornes LOCALES :
    un retour de 23 h 30 à Kinshasa est déjà le lendemain en UTC.
    """
    return retours.filter(status='completed').annotate(
        _jour_du_retour=Coalesce('approved_at', 'return_date'),
    ).filter(
        _jour_du_retour__gte=debut_du_jour(debut),
        _jour_du_retour__lt=debut_du_jour(date.fromordinal(fin.toordinal() + 1)),
    )


@dataclass
class Retours:
    ca_ht: Decimal = ZERO
    cout_remis: Decimal = ZERO
    nombre: int = 0
    #: produit → {'ca_ht', 'cout_remis', 'quantite', 'produit'}. Le produit
    #: lui-même voyage avec : relu par `Product.objects`, un article supprimé
    #: en douceur depuis la vente disparaîtrait, et son retour avec lui.
    par_produit: dict = field(default_factory=dict)
    #: entrepôt de la vente d'origine → {'ca_ht', 'cout_remis'}
    par_entrepot: dict = field(default_factory=dict)


def detail_des_retours(retours) -> Retours:
    """
    La part de CA et le coût que les retours retirent du brut.

    - La part retirée est la recette HT ALLOUÉE à la ligne d'origine, au prorata
      de la quantité rendue. Jamais `SaleReturnItem.total`, qui vaut
      `quantité × prix` : il ignore remises, cagnotte et taxe, et il est dans la
      devise de la ligne.
    - Le coût n'est retiré que si la marchandise REVIENT EN RAYON : un article
      cassé reste une perte, son coût demeure dans le brut.
    """
    from apps.sales.models import SaleReturnItem

    resultat = Retours()
    lignes_rendues = list(
        SaleReturnItem.objects.filter(sale_return__in=retours.order_by().values('id'))
        .select_related('original_item__product', 'sale_return__original_sale')
    )
    if not lignes_rendues:
        return resultat

    ventes = {r.sale_return.original_sale_id: r.sale_return.original_sale for r in lignes_rendues}
    from apps.sales.models import SaleItem

    lignes_des_ventes = defaultdict(list)
    for ligne in SaleItem.objects.filter(sale_id__in=list(ventes)).select_related('product'):
        lignes_des_ventes[ligne.sale_id].append(ligne)
    recette_de = {}
    for sid, sale in ventes.items():
        for ligne, part in recettes_ht_par_ligne(sale, lignes_des_ventes[sid]):
            recette_de[ligne.id] = part

    retours_vus = set()
    for r in lignes_rendues:
        origine = r.original_item
        vendue = Decimal(origine.quantity or 0)
        rendue = Decimal(r.quantity or 0)
        if vendue <= 0 or rendue <= 0:
            continue
        ca = sou(recette_de.get(origine.id, ZERO) * rendue / vendue)
        cout = cout_de_ligne(origine, rendue) if r.restock else ZERO
        resultat.ca_ht += ca
        resultat.cout_remis += cout
        retours_vus.add(r.sale_return_id)

        produit = resultat.par_produit.setdefault(
            origine.product_id,
            {'ca_ht': ZERO, 'cout_remis': ZERO, 'quantite': ZERO, 'produit': origine.product},
        )
        produit['ca_ht'] += ca
        produit['cout_remis'] += cout
        produit['quantite'] += rendue

        depot = resultat.par_entrepot.setdefault(
            r.sale_return.original_sale.warehouse_id, {'ca_ht': ZERO, 'cout_remis': ZERO},
        )
        depot['ca_ht'] += ca
        depot['cout_remis'] += cout
    resultat.nombre = len(retours_vus)
    return resultat


def brut(chiffres: dict, retours: Retours) -> dict:
    """Le bénéfice brut, ses composantes et sa marge."""
    ca_net = chiffres['ca_ht'] - retours.ca_ht
    cout_net = chiffres['cout'] - retours.cout_remis
    benefice = ca_net - cout_net
    return {
        'ca_ventes': chiffres['ca_ht'],
        'ca_retours': retours.ca_ht,
        'ca_net': ca_net,
        'cout_ventes': chiffres['cout'],
        'cout_remis': retours.cout_remis,
        'cout_net': cout_net,
        'brut': benefice,
        'marge_brute': marge(benefice, ca_net),
        'nombre_ventes': chiffres['nombre'],
        'nombre_retours': retours.nombre,
        'lignes_sans_cout': chiffres['lignes_sans_cout'],
    }


# ─────────────────────────────────────────────────────────────── les charges

#: Le groupe « hors bénéfice » de chaque sortie sans catégorie. Un paiement
#: fournisseur est un achat de marchandises ; un remboursement client est déjà
#: compté dans les retours ; le reste n'est pas classé.
GROUPE_SANS_CATEGORIE = {
    'purchase': natures.ACHAT_MARCHANDISES,
    'sale_return': 'retours',
    'fund_out': natures.RETRAIT_PROPRIETAIRE,
}
NON_CLASSEES = 'non_classees'
LIBELLES_GROUPES = OrderedDict([
    (natures.ACHAT_MARCHANDISES, 'Achats de marchandises'),
    (natures.RETRAIT_PROPRIETAIRE, 'Retraits du propriétaire'),
    (natures.EQUIPEMENT, 'Équipement'),
    ('retours', 'Remboursements clients (déjà comptés dans les retours)'),
    (NON_CLASSEES, 'Sorties non classées'),
])


def depot_derive_expr() -> Coalesce:
    """
    L'entrepôt d'une sortie : le sien, sinon celui de sa pièce, sinon du tiroir.

    C'est la règle du rapport par entrepôt. ⚠ Jamais un OU des chemins pour
    FILTRER : une dépense de A payée depuis le tiroir de B passerait le filtre
    A ET le filtre B, et la même charge compterait dans deux entrepôts. C'est
    une ATTRIBUTION, donc une cascade - voir `apps/cashbook/entrepot.py`.
    """
    from apps.cashbook.entrepot import expression_entrepot

    return expression_entrepot()


def sorties_de_la_fenetre(mouvements, debut: date, fin: date):
    """Les sorties non annulées de la fenêtre, hors monnaie rendue."""
    return mouvements.filter(
        direction='out',
        is_cancelled=False,
        movement_date__gte=debut_du_jour(debut),
        movement_date__lt=debut_du_jour(date.fromordinal(fin.toordinal() + 1)),
    ).exclude(movement_type='change')


def _classees(sorties):
    """Une rangée par (catégorie, nature, type) : des IDENTIFIANTS, jamais des noms."""
    return sorties.order_by().annotate(
        _categorie=Coalesce(
            'expense__category_id', 'expense_category_id', output_field=UUIDField(),
        ),
        _nature=Coalesce(
            'expense__category__nature', 'expense_category__nature',
            output_field=CharField(),
        ),
    ).values('_categorie', '_nature', 'movement_type').annotate(
        total=primary_sum('amount'),
        nombre=Count('id'),
    )


def charges(sorties) -> dict:
    """
    Les charges (ce qui réduit le net) et ce qui n'en est pas (« hors bénéfice »).

    `sorties` vient de `sorties_de_la_fenetre`, déjà borné au périmètre.
    """
    from apps.cashbook.models import ExpenseCategory

    rangees = list(_classees(sorties))
    noms = dict(
        ExpenseCategory.objects.filter(
            id__in={r['_categorie'] for r in rangees if r['_categorie']}
        ).values_list('id', 'name')
    )

    par_categorie = {}
    hors = {cle: {'amount': ZERO, 'count': 0} for cle in LIBELLES_GROUPES}
    for r in rangees:
        montant = Decimal(r['total'] or 0)
        nombre = r['nombre'] or 0
        if r['_categorie']:
            nature = r['_nature'] or natures.CHARGE
            if nature == natures.CHARGE:
                ligne = par_categorie.setdefault(r['_categorie'], {
                    'category_id': str(r['_categorie']),
                    'name': noms.get(r['_categorie'], 'Catégorie supprimée'),
                    'amount': ZERO, 'count': 0,
                })
                ligne['amount'] += montant
                ligne['count'] += nombre
                continue
            groupe = nature
        else:
            groupe = GROUPE_SANS_CATEGORIE.get(r['movement_type'], NON_CLASSEES)
        hors[groupe]['amount'] += montant
        hors[groupe]['count'] += nombre

    lignes = []
    for ligne in par_categorie.values():
        ligne['amount'] = sou(ligne['amount'])
        lignes.append(ligne)
    lignes.sort(key=lambda l: (-l['amount'], l['name'].lower()))

    hors_benefice = [
        {'key': cle, 'label': libelle, 'amount': sou(hors[cle]['amount']), 'count': hors[cle]['count']}
        for cle, libelle in LIBELLES_GROUPES.items()
        if hors[cle]['count']
    ]
    return {
        'total': sum((l['amount'] for l in lignes), ZERO),
        'nombre': sum((l['count'] for l in lignes), 0),
        'par_categorie': lignes,
        'hors_benefice': hors_benefice,
    }


def charges_par_entrepot(sorties) -> dict:
    """`{entrepôt dérivé (ou None) : (total, nombre)}` des seules charges."""
    rangees = sorties.order_by().annotate(
        _nature=Coalesce(
            'expense__category__nature', 'expense_category__nature',
            output_field=CharField(),
        ),
        _depot=depot_derive_expr(),
    ).filter(_nature=natures.CHARGE).values('_depot').annotate(
        total=primary_sum('amount'), nombre=Count('id'),
    )
    return {r['_depot']: (sou(r['total']), r['nombre'] or 0) for r in rangees}


def filtrer_sur_entrepot(sorties, entrepot_id):
    """Les sorties d'UN entrepôt, par l'entrepôt dérivé."""
    return sorties.annotate(_depot_filtre=depot_derive_expr()).filter(_depot_filtre=entrepot_id)


def borner_au_depot_derive(mouvements, entrepots):
    """
    Les mouvements dont l'entrepôt DÉRIVÉ est l'un de `entrepots`.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LE PÉRIMÈTRE DE CAISSE EST UN OU, LE BÉNÉFICE RANGE PAR LE DÉRIVÉ.      │
    │                                                                          │
    │ Une dépense de A payée au tiroir de B passe le périmètre d'un gérant de  │
    │ B (elle est sortie de son tiroir) mais elle DÉRIVE en A : c'est une      │
    │ charge de A. Sans cette borne, elle entrait dans le bénéfice net de B et │
    │ tombait dans « Sans entrepôt » de son rapport par entrepôt, où l'on lit  │
    │ les seules opérations d'établissement.                                   │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ Un mouvement rattaché à rien dérive en NULL et sort aussi : seul un
    lecteur NON borné voit les charges d'établissement, et on n'appelle pas
    cette fonction pour lui. Le livre de caisse de B, lui, garde la sortie :
    c'est son tiroir.
    """
    return mouvements.annotate(_depot_lu=depot_derive_expr()).filter(_depot_lu__in=entrepots)


# ─────────────────────────────────────────────────────────────── le net

NET_POUR_UN_VENDEUR = (
    "Le bénéfice net ne se calcule pas pour un vendeur : les charges "
    "appartiennent à l'établissement, pas à une personne."
)
NET_SUR_SES_VENTES = (
    "Vous ne voyez que vos propres ventes : le bénéfice net, qui retire les "
    "charges de l'établissement, ne se calcule pas sur elles."
)


def net(brut_: Decimal, total_charges: Decimal, ca_net: Decimal) -> dict:
    benefice = brut_ - total_charges
    return {'net': benefice, 'marge_nette': marge(benefice, ca_net)}
