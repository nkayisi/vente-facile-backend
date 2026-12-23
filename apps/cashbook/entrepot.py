"""
L'entrepôt d'un mouvement de caisse : UNE règle, deux expressions.

Il se DÉRIVAIT, par trois jointures (la vente, la dépense, la session et son
comptoir). La caisse ayant disparu, c'est une DONNÉE : la colonne
`CashMovement.warehouse`, posée à la saisie. La vente et la dépense restent
lues APRÈS elle, pour un mouvement ancien que la colonne ne rattacherait pas.

⚠ UN MOUVEMENT SORTI DU PÉRIMÈTRE DE SON GÉRANT NE SE SIGNALE PAR RIEN : il
  disparaît, simplement. C'est pourquoi la migration qui a retiré la session
  (`cashbook/0017`) rattache d'abord, par le corps de `0015`, tout mouvement
  qui n'avait que sa session pour porter un entrepôt.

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
#: ⚠ L'ORDRE EST PORTEUR : la colonne d'abord, puis la pièce.
CHEMINS = ('warehouse_id', 'sale__warehouse_id', 'expense__warehouse_id')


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
    for champ in ('sale', 'expense'):
        condition &= Q(**{f'{champ}__isnull': True})
    return condition


def entrepot_a_la_saisie(links, organisation=None, utilisateur=None) -> object:
    """
    L'entrepôt à écrire sur un mouvement qu'on crée, depuis ses liens.

    ⚠ UN SEUL POINT D'ÉCRITURE, ET C'EST `_movement`. Dix appelants créent des
      mouvements ; leur demander à chacun de poser l'entrepôt, c'est garantir
      qu'un l'oubliera - et un mouvement sans dépôt sort du livre de caisse de
      son gérant sans que rien ne le dise. L'appelant qui le SAIT le passe
      explicitement (une saisie manuelle, une dépense payée) ; les autres le
      laissent dériver de la pièce qu'ils rattachent déjà.

    ⚠ SANS PIÈCE, LE DÉPÔT PAR DÉFAUT DE L'AUTEUR. Un recouvrement de dette,
      une avance, un paiement ou un remboursement fournisseur n'ont ni vente ni
      dépense : sans dépôt, cette entrée d'espèces ne figurerait dans le
      comptage de personne, et son auteur compterait un écart de son montant.
      Avant le retrait de la caisse, la session portait ce dépôt. Un auteur sans
      dépôt d'action, ou à plusieurs dépôts sans principal, garde `None` : on
      ne devine pas (voir `entrepot_par_defaut`).
    """
    explicite = links.get('warehouse')
    if explicite is not None:
        return explicite
    for lien in ('sale', 'expense'):
        piece = links.get(lien)
        if piece is not None:
            return getattr(piece, 'warehouse', None)
    # ⚠ UN `warehouse=None` ÉCRIT PAR L'APPELANT EST UNE RÉPONSE, pas un oubli :
    #   l'écart d'un comptage sur deux dépôts se pose volontairement sans dépôt.
    #   Seule une CLÉ ABSENTE appelle le défaut de l'auteur.
    if 'warehouse' in links:
        return None
    if organisation is not None and utilisateur is not None:
        return entrepot_par_defaut(organisation, utilisateur)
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

    ⚠ UN DÉPÔT DÉSACTIVÉ N'EST JAMAIS UN DÉFAUT : il est fermé à toute
      opération (`entrepots_ou_vendre` le filtre de la même façon), et les
      deux clients ne proposent que les dépôts actifs. Le laisser passer
      rattacherait la pièce à un dépôt que le marchand ne voit plus dans ses
      listes de saisie.
    """
    from apps.inventory.models import Warehouse

    from .perimetre_saisie import membership_de

    membership = membership_de(organisation, utilisateur)
    if membership is None:
        return None

    from apps.core.warehouse_scope import entrepots_actionnables

    ids = entrepots_actionnables(membership)
    depots = Warehouse.objects.filter(organization=organisation, is_active=True)
    if ids is not None:
        depots = depots.filter(id__in=ids)
    depots = list(depots.order_by('-is_default', 'created_at')[:2])
    if not depots:
        return None
    if depots[0].is_default or len(depots) == 1:
        return depots[0]
    return None
