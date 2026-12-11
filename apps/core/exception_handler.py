"""
Gestionnaire d'exceptions DRF global.

Objectif « production » : garantir qu'une requête API ne renvoie JAMAIS une page
d'erreur HTML 500 non parsable côté frontend. Le client (axios + drf-error.ts)
s'attend toujours à du JSON structuré ; une 500 HTML casse ce contrat et dégrade
l'expérience (message d'erreur illisible, comportement imprévisible).

Comportement :
1. On délègue d'abord au handler DRF par défaut (gère APIException, 404, 403,
   validation, throttling, etc. - inchangé).
2. Si le handler retourne None (exception NON gérée, ex: KeyError/AttributeError
   dans une vue), on logue l'exception (remontée à Sentry si configuré) et on
   renvoie une réponse JSON 500 propre au lieu de laisser Django produire une
   page HTML.
"""

import logging
import math

from django.db.models.deletion import ProtectedError
from rest_framework.views import exception_handler as drf_exception_handler
from rest_framework.response import Response
from rest_framework import status

from rest_framework.exceptions import ValidationError as DRFValidationError

from apps.core.exceptions import RefusAvecCorps, RefusMetier, code_remarquable

logger = logging.getLogger("apps.api")


def api_exception_handler(exc, context):
    # ⚠ AVANT la délégation, et c'est obligatoire : DRF fait traverser tout
    # détail dictionnaire par `_get_error_details`, qui convertit en CHAÎNES
    # les booléens et les nombres. `is_blocked: True` sortirait `"True"`, et un
    # client qui le compare à `true` lirait un corps qui a l'air juste. Le
    # corps de ce refus est donc rendu brut, tel que l'exception l'a composé.
    if isinstance(exc, RefusAvecCorps):
        reponse = Response(exc.payload, status=exc.status_code)
        if exc.wait:
            reponse["Retry-After"] = str(int(math.ceil(exc.wait)))
        # Un refus d'AUTHENTIFICATION (`SessionFermee`) : DRF a posé l'en-tête
        # sur l'exception, et ce chemin court-circuite celui qui le recopie.
        if getattr(exc, "auth_header", None):
            reponse["WWW-Authenticate"] = exc.auth_header
        return reponse

    # ┌──────────────────────────────────────────────────────────────────────┐
    # │ UN REFUS MÉTIER EST UN 400, PAS UNE PANNE.                           │
    # │                                                                      │
    # │ `RefusMetier` hérite de `ValueError`, et aucun gestionnaire ne le    │
    # │ rattrapait : une vue qui ne l'attrapait pas elle-même rendait 500,   │
    # │ « erreur interne, nos équipes ont été notifiées », là où il fallait  │
    # │ dire au marchand pourquoi on refuse. Le journal du terminal, lui, le │
    # │ range déjà en `rejected` (`sync/operations.py::_classify`).          │
    # └──────────────────────────────────────────────────────────────────────┘
    if isinstance(exc, RefusMetier):
        return Response(
            {"detail": str(exc), "code": getattr(exc, "code", "refus_metier"), **exc.champs()},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Une suppression que la base refuse parce que la ligne est encore citée
    # ailleurs (`on_delete=PROTECT`) n'est pas une panne, c'est une règle : elle
    # rendait un 500 « erreur interne » à qui venait simplement de demander une
    # chose impossible, sans lui dire laquelle.
    if isinstance(exc, ProtectedError):
        return Response(
            {
                "detail": "Cette ressource est encore utilisée ailleurs : elle ne peut pas être supprimée.",
                "code": "protected_reference",
            },
            status=status.HTTP_409_CONFLICT,
        )

    response = drf_exception_handler(exc, context)

    if response is not None:
        # Le code d'un refus de périmètre remonte au premier niveau, à côté des
        # erreurs de champ : voir `CODES_REMARQUABLES`.
        if isinstance(exc, DRFValidationError) and isinstance(response.data, dict):
            code = code_remarquable(exc)
            if code and 'code' not in response.data:
                response.data['code'] = code
        return response

    # Exception non gérée par DRF → 500. On logue avec le contexte de la vue
    # (remonté automatiquement à Sentry via l'intégration Django logging/erreurs).
    view = context.get("view") if context else None
    request = context.get("request") if context else None
    logger.exception(
        "Erreur serveur non gérée dans %s (%s %s)",
        getattr(view, "__class__", type(view)).__name__ if view else "?",
        getattr(request, "method", "?"),
        getattr(request, "path", "?"),
        exc_info=exc,
    )

    return Response(
        {
            "detail": "Une erreur interne est survenue. Nos équipes ont été notifiées.",
            "code": "internal_error",
        },
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )
