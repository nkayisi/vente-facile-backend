"""
L'entrepôt d'un mouvement de caisse : UNE règle, deux expressions.

Il se DÉRIVAIT, par trois jointures (la vente, la dépense, la session et son
comptoir). Depuis que la caisse disparaît, il devient une DONNÉE : la colonne
`CashMovement.warehouse`, posée à la saisie.

⚠ LES TROIS CHEMINS RESTENT LUS, ET JUSQU'À LA SUPPRESSION DES COLONNES.
  Un terminal resté sur l'ancienne version continue de vendre et de clôturer
  pendant toute la transition : il produit des mouvements que seuls les anciens
  chemins rattachent. Un mouvement sorti du périmètre de son gérant ne se
  signale par rien - il disparaît, simplement. La colonne passe donc EN TÊTE de
  la cascade, et les trois branches tombent avec `CashMovement.session`.

⚠ UNE LECTURE S'UNIT, UNE ATTRIBUTION SE CASCADE, ET LES CONFONDRE FAIT COMPTER
  UNE CHARGE DEUX FOIS. Pour savoir ce qu'un membre a le droit de voir, on unit
  (ne rien perdre) ; pour dire à quel dépôt un mouvement APPARTIENT, on cascade
  (un seul). Une dépense de A payée depuis le tiroir de B répondrait sinon aux
  deux filtres, et la somme des dépôts dépasserait le tiroir.

Les deux expressions ci-dessous disent la même chose, l'une en Python et
l'autre en SQL, et `test_entrepot_du_mouvement.py` les croise sur les mêmes
cas : écrites séparément, elles finiraient par diverger.
"""
from django.db.models import Q, UUIDField
from django.db.models.functions import Coalesce

#: Les chemins de rattachement, du plus direct au plus ancien.
#: ⚠ L'ORDRE EST PORTEUR : la colonne d'abord, puis la pièce, puis le tiroir.
CHEMINS = ('warehouse_id', 'sale__warehouse_id', 'expense__warehouse_id',
           'session__register__warehouse_id')


def expression_entrepot() -> Coalesce:
    """L'ATTRIBUTION, en SQL : le dépôt auquel ce mouvement appartient."""
    return Coalesce(*CHEMINS, output_field=UUIDField())


def entrepot_du_mouvement(mouvement):
    """L'ATTRIBUTION, en Python. Miroir strict de `expression_entrepot`."""
    if mouvement.warehouse_id:
        return mouvement.warehouse_id
    if mouvement.sale_id:
        return mouvement.sale.warehouse_id
    if mouvement.expense_id:
        return mouvement.expense.warehouse_id
    if mouvement.session_id:
        return mouvement.session.register.warehouse_id
    return None


def dans_les_entrepots(ids) -> Q:
    """La LECTURE : tout mouvement qu'un de ces dépôts rattache, par n'importe quel chemin."""
    condition = Q()
    for chemin in CHEMINS:
        condition |= Q(**{f'{chemin}__in': ids})
    return condition


def sans_entrepot() -> Q:
    """Un mouvement que RIEN ne rattache : une opération d'établissement."""
    condition = Q(warehouse__isnull=True)
    for champ in ('sale', 'expense', 'session'):
        condition &= Q(**{f'{champ}__isnull': True})
    return condition


def entrepot_a_la_saisie(links) -> object:
    """
    L'entrepôt à écrire sur un mouvement qu'on crée, depuis ses liens.

    ⚠ UN SEUL POINT D'ÉCRITURE, ET C'EST `_movement`. Dix appelants créent des
      mouvements ; leur demander à chacun de poser l'entrepôt, c'est garantir
      qu'un l'oubliera - et un mouvement sans dépôt sort du livre de caisse de
      son gérant sans que rien ne le dise. L'appelant qui le SAIT le passe
      explicitement (une saisie manuelle, une dépense payée) ; les autres le
      laissent dériver de la pièce qu'ils rattachent déjà.
    """
    explicite = links.get('warehouse')
    if explicite is not None:
        return explicite
    for lien in ('sale', 'expense'):
        piece = links.get(lien)
        if piece is not None:
            return getattr(piece, 'warehouse', None)
    session = links.get('session')
    if session is not None:
        return getattr(getattr(session, 'register', None), 'warehouse', None)
    return None


def entrepot_par_defaut(organisation, utilisateur):
    """
    Le dépôt à poser sur une saisie que rien ne rattache : le principal parmi
    ceux où le membre peut AGIR, sinon l'unique, sinon rien.

    Miroir strict de `lib/cashbook/entrepot-depense.ts::entrepotParDefaut` et
    de `features/caisse/perimetre.ts` : deux surfaces qui rattacheraient la
    même pièce à deux dépôts différents feraient douter qu'il s'agisse de la
    même règle.

    ⚠ ENTRE PLUSIEURS DÉPÔTS SANS PRINCIPAL, ON NE DEVINE RIEN. Rattacher au
      hasard ferait sortir la pièce du livre du gérant qui l'a saisie, et il ne
      s'en apercevrait qu'en la cherchant.

    ⚠ ON CHERCHE PARMI LES ENTREPÔTS D'ACTION, JAMAIS DANS TOUTE LA TABLE :
      proposer le principal de l'établissement à un gérant affecté ailleurs
      rattacherait sa saisie à un dépôt qu'il ne voit pas.
    """
    from apps.inventory.models import Warehouse

    from .perimetre_saisie import membership_de

    membership = membership_de(organisation, utilisateur)
    if membership is None:
        return None

    from apps.core.warehouse_scope import entrepots_actionnables

    ids = entrepots_actionnables(membership)
    depots = Warehouse.objects.filter(organization=organisation)
    if ids is not None:
        depots = depots.filter(id__in=ids)
    depots = list(depots.order_by('-is_default', 'created_at')[:2])
    if not depots:
        return None
    if depots[0].is_default or len(depots) == 1:
        return depots[0]
    return None
