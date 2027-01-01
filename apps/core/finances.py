"""
Les chiffres financiers confidentiels : le bénéfice et la valeur du stock.

┌──────────────────────────────────────────────────────────────────────────┐
│ LE PROPRIÉTAIRE SEUL LES LIT, ET C'EST LE SERVEUR QUI LE TIENT.         │
│                                                                          │
│ Le bénéfice (brut, par produit, par entrepôt) et la valeur du stock, au │
│ prix d'achat comme au prix de vente, ne sortent du serveur que pour un  │
│ membre qui porte `finances.view`. Cette permission n'est accordée qu'au │
│ rôle propriétaire, et elle figure dans                                   │
│ `PERMISSIONS_RESERVEES_PROPRIETAIRE` : elle ne s'accorde jamais, pas     │
│ même par le propriétaire.                                                │
│                                                                          │
│ Un autre membre reçoit `None` à la place de chaque chiffre (ou un 403    │
│ sur une route qui ne porte que cela). Les écrans retirent ensuite ce qui │
│ est nul : masquer à l'écran seul laisserait le chiffre dans l'API.       │
└──────────────────────────────────────────────────────────────────────────┘

⚠ Ce module n'importe aucune application métier : les serializers de
l'inventaire, des ventes et des rapports le consomment.
"""

PERMISSION_FINANCES = 'finances.view'


def voit_finances_membre(membership) -> bool:
    """Le membre porte-t-il `finances.view` ? (`None` : non.)"""
    if membership is None:
        return False
    from apps.core.services import PermissionService

    return PERMISSION_FINANCES in PermissionService.get_effective_permissions(membership)


def voit_finances(request) -> bool:
    """
    Le demandeur de cette requête lit-il les chiffres financiers ?

    Mémoïsé sur la requête : une liste de deux cents lignes appelle cette
    fonction deux cents fois depuis `to_representation`.
    """
    if request is None:
        return False
    deja = getattr(request, '_voit_finances', None)
    if deja is not None:
        return deja
    from apps.core.api_permissions import _get_membership

    verdict = voit_finances_membre(_get_membership(request))
    try:
        setattr(request, '_voit_finances', verdict)
    except AttributeError:
        pass
    return verdict


def masquer(donnees: dict, cles, voit: bool) -> dict:
    """Met à `None` chaque clé financière de `donnees` quand `voit` est faux."""
    if not voit:
        for cle in cles:
            if cle in donnees:
                donnees[cle] = None
    return donnees


class ChampsFinanciersMixin:
    """
    Un serializer déclare `champs_financiers` ; un non-propriétaire les reçoit nuls.

    La demande vient de `self.context['request']`. Sans requête (un appel
    interne, un export qui construit son propre contexte), on MASQUE : un
    chiffre confidentiel ne sort pas d'un chemin dont on ne sait pas qui le lit.
    """

    champs_financiers: tuple = ()

    def voit_finances(self) -> bool:
        """
        Pour un `get_<champ>` coûteux : sortir AVANT de calculer ce qui sera
        masqué (une liste de vingt entrepôts paierait vingt agrégats pour rien).
        """
        return voit_finances(self.context.get('request'))

    def to_representation(self, instance):
        donnees = super().to_representation(instance)
        return masquer(donnees, self.champs_financiers, self.voit_finances())
