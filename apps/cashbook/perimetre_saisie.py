"""
Le membership d'un utilisateur, hors de toute requête HTTP.

`_get_membership` et `membership_for_organization` partent d'une requête ;
les services de caisse, eux, sont appelés aussi par le journal de
synchronisation, qui n'en a pas toujours une sous la main. Cette porte-ci
prend l'organisation et l'utilisateur, rien d'autre.

⚠ Elle n'est PAS mémoïsée : les deux autres le sont sur la requête, qui est
  l'objet dont la durée de vie le permet. Une saisie en crée un par appel, ce
  qui est une requête de plus sur un chemin d'ÉCRITURE - acceptable, là où le
  mémo des deux autres sert des chemins de lecture appelés des dizaines de
  fois par requête.
"""


def membership_de(organisation, utilisateur):
    """Le membership actif de cet utilisateur dans cette organisation, ou `None`."""
    if utilisateur is None or not getattr(utilisateur, 'is_authenticated', False):
        return None
    from apps.organizations.models import OrganizationMembership

    return (
        OrganizationMembership.objects
        .filter(organization=organisation, user=utilisateur, is_active=True)
        .select_related('organization')
        .first()
    )
