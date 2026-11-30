"""
Les limites de débit du module, comptées par la VRAIE adresse de l'appelant.

⚠ La vérification d'un code est ouverte à tous (le vendeur n'a pas encore de
compte) : sans limite, elle permettrait d'énumérer les codes et les prénoms de
leurs titulaires. Deux seuils : une rafale (30 par minute) et une journée (500).
Une adresse partagée (NAT d'opérateur) peut buter dessus : c'est un risque
nommé, préférable à une énumération libre.
"""
from rest_framework.throttling import SimpleRateThrottle

from apps.core.adresse import adresse_client


class VerificationDeCode(SimpleRateThrottle):
    scope = 'partners_code'
    rate = '30/min'

    def get_cache_key(self, request, view):
        ident = adresse_client(request) or self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class VerificationDeCodeParJour(VerificationDeCode):
    scope = 'partners_code_jour'
    rate = '500/day'


class RappelDeMoko(SimpleRateThrottle):
    """Le rappel de l'opérateur, ouvert sans compte : une rafale par adresse.

    Moko rappelle une fois par paiement, et rejoue en cas d'échec ; 120 par
    minute laissent passer tous les rappels honnêtes et coupent une salve.
    """

    scope = 'partners_rappel_moko'
    rate = '120/min'

    def get_cache_key(self, request, view):
        ident = adresse_client(request) or self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}
