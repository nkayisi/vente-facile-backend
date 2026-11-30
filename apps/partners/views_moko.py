"""
Le rappel de Moko pour le matériel : `POST /api/v1/partners/moko/rappel/`.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LE CORPS N'EST JAMAIS CRU : L'ÉTAT SE REDEMANDE À MOKO.                      │
│                                                                              │
│ Le jeton du rappel voyage en paramètre d'adresse, donc dans les journaux     │
│ d'accès d'un mandataire. Un rappel accepté ne fait qu'une chose : déclencher │
│ `paiements_materiel.interroger`, qui interroge Moko et applique ce qu'il dit.│
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Ouvert SANS compte (``AllowAny``), mais `ModuleActif` en tête : module éteint,
la route n'existe pas. Hors DEBUG, le jeton est EXIGÉ (`partners.E001` refuse
déjà de démarrer sans secret quand le module est allumé).

⚠ Seules les références ``vf_mat_`` sont traitées ici ; celles des abonnements
ont leur propre rappel, qui ignore celles-ci.
"""
import logging

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.subscriptions.moko_client import lire_rappel, montant_du_rappel, rappel_autorise, secret_de_rappel

from . import paiements_materiel
from .evaluation_materiel import anomalie
from .limites import RappelDeMoko
from .models import Anomaly, EquipmentPayment
from .permissions import ModuleActif

logger = logging.getLogger(__name__)


class RappelMokoMaterielView(APIView):
    permission_classes = [ModuleActif, AllowAny]
    authentication_classes = []
    throttle_classes = [RappelDeMoko]

    def post(self, request):
        if not secret_de_rappel() and not settings.DEBUG:
            logger.warning('Matériel : rappel refusé, aucun secret de rappel configuré.')
            return Response({'detail': 'Rappel refusé.'}, status=status.HTTP_403_FORBIDDEN)
        if not rappel_autorise(request.headers, request.query_params):
            return Response({'detail': 'Rappel refusé.'}, status=status.HTTP_403_FORBIDDEN)
        corps = request.data
        if not isinstance(corps, dict):
            return Response({'detail': 'Corps illisible.'}, status=status.HTTP_400_BAD_REQUEST)
        rappel = lire_rappel(corps)
        if not rappel.reference:
            return Response({'status': 'ignored', 'reason': 'no reference'})
        if not str(rappel.reference).startswith(paiements_materiel.PREFIXE):
            return Response({'status': 'ignored', 'reason': 'unexpected reference'})
        paiement = EquipmentPayment.objects.select_related('sale').filter(reference=rappel.reference).first()
        if paiement is None:
            return Response({'status': 'ok'})

        if rappel.montant is not None:
            montant = montant_du_rappel(rappel.montant)
            if montant is None:
                return Response({'detail': 'Montant illisible.'}, status=status.HTTP_400_BAD_REQUEST)
            if abs(montant - paiement.amount) > paiements_materiel.TOLERANCE:
                anomalie(
                    Anomaly.Kind.EQUIPMENT_PAYMENT_MISMATCH, paiement.sale_id, payment=paiement.reference,
                    expected=str(paiement.amount), announced=str(montant),
                )
                return Response({'detail': 'Montant différent.'}, status=status.HTTP_400_BAD_REQUEST)
        devise = (corps.get('payment') or {}).get('currency') if isinstance(corps.get('payment'), dict) else None
        if devise and str(devise).upper() != paiement.currency:
            anomalie(
                Anomaly.Kind.EQUIPMENT_PAYMENT_MISMATCH, paiement.sale_id, payment=paiement.reference,
                expected=paiement.currency, announced=str(devise),
            )
            return Response({'detail': 'Devise différente.'}, status=status.HTTP_400_BAD_REQUEST)

        paiements_materiel.interroger(paiement, delai=paiements_materiel.DELAI_SONDE)
        return Response({'status': 'ok'})
