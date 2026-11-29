"""
L'interrupteur du module : un seul lecteur, lu à l'appel.

⚠ Lu À L'APPEL, jamais figé au chargement : c'est ce qui permet aux tests
d'allumer le module par `override_settings`, et à chaque récepteur, vue et tâche
de revérifier qu'il est allumé (défense en profondeur si un branchement fuyait).
"""
from django.conf import settings


def actif() -> bool:
    """Le module est-il allumé au déploiement (`PARTNERS_ENABLED`) ?"""
    return bool(getattr(settings, 'PARTNERS_ENABLED', False))
