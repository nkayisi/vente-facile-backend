"""
Gardes communes à toutes les vues du module.
"""
from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission

from .interrupteur import actif


class ModuleInactif(NotFound):
    default_detail = "Le parrainage n'est pas ouvert sur cette plateforme."
    default_code = 'module_inactif'


class ModuleActif(BasePermission):
    """404 tant que le module est éteint : la route n'existe pas pour le client.

    ⚠ 404 et non 403 : un client qui demande si le module existe doit pouvoir le
    lire au statut, sans qu'on lui fasse croire qu'il lui manque un droit.
    """

    def has_permission(self, request, view):
        if not actif():
            raise ModuleInactif()
        return True
