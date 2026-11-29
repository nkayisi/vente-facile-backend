"""
Vues du parrainage.
"""
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .interrupteur import actif
from .limites import VerificationDeCode, VerificationDeCodeParJour
from .permissions import ModuleActif


class EtatView(APIView):
    """`GET /partners/etat/` : le module est-il allumé, la saisie ouverte ?

    La SEULE vue du module qui répond module éteint : c'est elle qui dit aux deux
    clients s'ils doivent montrer le champ du code de parrainage.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response(etat())


def etat() -> dict:
    """Le module est-il allumé, et accepte-t-il de NOUVEAUX parrainages ?

    Deux niveaux : `PARTNERS_ENABLED` au déploiement, puis le réglage à chaud de
    l'administration. Fermer la saisie n'arrête pas les commissions des
    rattachements existants : elle retire le champ du code et l'inscription
    depuis l'espace.
    """
    from .models import PartnersSettings

    allume = actif()
    return {
        'actif': allume,
        'saisie_ouverte': allume and PartnersSettings.courants().new_referrals_open,
    }


class VerificationCodeView(APIView):
    """`GET /partners/codes/<code>/verifier/` : le code est-il accepté ?

    Ouverte à tous (le vendeur n'a pas encore de compte) et limitée par adresse
    contre l'énumération. Répond toujours 200 : un refus est une réponse, pas
    une erreur, et le champ du formulaire l'affiche tel quel.
    """

    permission_classes = [ModuleActif]
    authentication_classes = []
    throttle_classes = [VerificationDeCode, VerificationDeCodeParJour]

    def get(self, request, code):
        from .attributions import FERME, juger_code

        if not etat()['saisie_ouverte']:
            return Response({'valide': False, 'message': FERME, 'motif': 'saisie_fermee'})
        jugement = juger_code(code)
        if not jugement.accepte:
            return Response({'valide': False, 'message': jugement.message, 'motif': jugement.motif})
        return Response({'valide': True, 'titulaire': jugement.titulaire})
