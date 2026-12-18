"""
L'entrepôt d'une vente : d'où la marchandise sort.

Il venait de la CAISSE. Une vente de comptoir exigeait un comptoir ouvert, le
comptoir portait un dépôt, et c'est par là que le stock savait de quel rayon
descendre. La caisse disparaissant, l'entrepôt devient ce qu'il aurait dû
être : une donnée du vendeur, portée par la vente.

⚠ IL N'EST PLUS FACULTATIF POUR UNE VENTE QUI SORT DU STOCK, et c'était un
  trou. `Sale.warehouse` est nullable, et `apply_decrement` est gardé par
  `and warehouse` : une vente sans dépôt ne retirait la marchandise de NULLE
  PART, ne se voyait que du propriétaire, et rien ne le signalait. Le comptoir
  masquait le cas en imposant une caisse. Sans elle, le refus doit être
  explicite.

⚠ CE SERIALIZER NE CRÉE JAMAIS DE BROUILLON, et c'est ce qui autorise à
  refuser dès la validation. `status` n'est pas écrivable et
  `recalculer_solde_et_statut` le pose depuis le montant payé : une vente née
  ici est `pending`, `partially_paid` ou `completed`, donc elle sort toujours
  du stock.
"""
from rest_framework.exceptions import ErrorDetail, ValidationError

#: Ce que le vendeur lit quand plusieurs dépôts s'offrent à lui.
CHOISIR_LENTREPOT = "Choisissez l'entrepôt de cette vente."

#: Ce qu'il lit quand aucun dépôt ouvert ne lui est assigné. ⚠ « Choisissez »
#: serait faux ici : il n'a rien à choisir, et il irait chercher un champ
#: qu'aucun écran ne lui montre.
AUCUN_ENTREPOT_OUVERT = (
    "Aucun entrepôt ouvert ne vous est assigné : demandez-en un avant de vendre."
)


def entrepots_ou_vendre(membership):
    """
    Les dépôts où ce vendeur peut encore vendre, au plus deux.

    ⚠ ACTIFS SEULEMENT, parce que la question posée est « où peut-il encore
      vendre ». `entrepots_actionnables` rend les affectés INACTIFS COMPRIS -
      c'est voulu, une dette d'une vente faite dans un dépôt fermé s'encaisse
      toujours - mais on ne vend pas dans un rayon qu'on a fermé.

    ⚠ `entrepots_actionnables` rend `None` POUR LE PROPRIÉTAIRE, et `None` veut
      dire « aucune restriction », jamais « aucun entrepôt ». Le lire comme une
      liste vide refuserait toute vente d'un propriétaire.

    Deux suffisent à savoir qu'il y a un choix : on ne charge pas la table.
    """
    from apps.core.warehouse_scope import entrepots_actionnables
    from apps.inventory.models import Warehouse

    if membership is None:
        return []
    depots = Warehouse.objects.filter(
        organization_id=membership.organization_id, is_active=True
    )
    ids = entrepots_actionnables(membership)
    if ids is not None:
        depots = depots.filter(id__in=ids)
    return list(depots.order_by('-is_default', 'created_at')[:2])


def exiger_entrepot_de_la_vente(data, membership, *, champ='warehouse'):
    """
    Pose l'entrepôt de la vente dans ``data``, et le rend.

    Le corps d'abord - c'est le vendeur qui sait -, sinon son UNIQUE dépôt,
    sinon un refus nommé.

    ⚠ L'UNIQUE, ET SURTOUT PAS LE PRINCIPAL. C'est la différence avec
      `apps/cashbook/entrepot.py::entrepot_par_defaut`, qui prend le principal
      d'abord, et l'asymétrie est voulue : un mouvement de caisse ne déplace
      aucune marchandise, et le mal attribuer ne change que le livre dans
      lequel un gérant le retrouve. Une vente, elle, VIDE UN RAYON. Deviner
      entre trois boutiques ferait sortir le stock de la mauvaise, et personne
      ne s'en apercevrait avant l'inventaire suivant. Entre plusieurs dépôts,
      on ne choisit donc rien : c'est au vendeur de dire lequel il sert.

    ⚠ UN SEUL CODE, DEUX PHRASES. Le client fait la même chose des deux - il
      fait choisir, ou il dit que la vente est impossible - mais « choisissez »
      est faux quand il n'y a rien à choisir, et le vendeur chercherait un
      champ qu'aucun écran ne lui montre.
    """
    depot = data.get(champ)
    if depot is not None:
        return depot

    candidats = entrepots_ou_vendre(membership)
    if len(candidats) == 1:
        data[champ] = candidats[0]
        return candidats[0]

    raise ValidationError({champ: ErrorDetail(
        CHOISIR_LENTREPOT if candidats else AUCUN_ENTREPOT_OUVERT,
        code='entrepot_requis',
    )})
