"""
Client HTTP pour MOKO / GoFreshPay API v2.
Documentation: https://moko.gofreshpay.com

Endpoints utilisés:
- POST /v1/payments - Initier un paiement
- GET /v1/payments/status?reference=xxx - Vérifier le statut
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode

from django.conf import settings

logger = logging.getLogger(__name__)


class MokoConfigurationError(RuntimeError):
    """Clé API MOKO manquante ou URL non configurée."""


def _require_config_v2() -> None:
    """Vérifie que la configuration MOKO v2 est présente."""
    if not getattr(settings, "MOKO_API_V2_URL", "").strip():
        raise MokoConfigurationError("MOKO_API_V2_URL is not set")
    if not getattr(settings, "MOKO_API_KEY", "").strip():
        raise MokoConfigurationError("MOKO_API_KEY is not set")


def _get_base_url() -> str:
    """Retourne l'URL de base de l'API MOKO v2."""
    return getattr(settings, "MOKO_API_V2_URL", "https://moko.gofreshpay.com").rstrip("/")


def _get_api_key() -> str:
    """Retourne la clé API MOKO."""
    return getattr(settings, "MOKO_API_KEY", "")


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, dict[str, Any] | list | str]:
    """Effectue une requête POST JSON."""
    data = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            code = resp.getcode()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        code = e.code
    try:
        parsed: dict[str, Any] | list | str = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        parsed = body
    return code, parsed


def _get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, dict[str, Any] | list | str]:
    """Effectue une requête GET JSON."""
    h = {"Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            code = resp.getcode()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        code = e.code
    try:
        parsed: dict[str, Any] | list | str = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        parsed = body
    return code, parsed


def initiate_payment_v2(
    *,
    amount: str,
    currency: str,
    phone: str,
    method: str,
    reference: str,
    callback_url: str,
) -> tuple[int, dict[str, Any] | list | str]:
    """
    Initie un paiement Mobile Money via MOKO API v2.
    
    POST /v1/payments
    
    Args:
        amount: Montant du paiement (ex: "10000")
        currency: Devise (CDF ou USD)
        phone: Numéro de téléphone du client (ex: "0997057917")
        method: Opérateur (airtel, orange, mpesa, africell)
        reference: Référence unique du paiement
        callback_url: URL de callback pour notification
    
    Returns:
        Tuple (http_code, response_data)
        
    Response example:
        {
            "payment": {
                "reference": "INV-2026-00277HH",
                "status": "Submitted",
                "amount": 10000.0,
                ...
            },
            "gateway_response": {
                "Transaction_id": "pd20260410177583222304111d6b4",
                "Status": "Success",
                ...
            }
        }
    """
    _require_config_v2()
    
    base_url = _get_base_url()
    url = f"{base_url}/v1/payments"
    
    payload = {
        "amount": float(amount) if isinstance(amount, str) else amount,
        "currency": currency,
        "phone": phone,
        "method": method,
        "reference": reference,
        "callback_url": callback_url,
    }
    
    headers = {
        "Authorization": f"Bearer {_get_api_key()}",
    }
    
    logger.info("MOKO v2 initiate payment: ref=%s method=%s amount=%s %s", 
                reference, method, amount, currency)
    
    code, data = _post_json(url, payload, headers=headers)
    
    if code >= 400:
        logger.warning("MOKO v2 initiate failed: code=%s data=%s", code, data)
    else:
        logger.info("MOKO v2 initiate success: code=%s", code)
    
    return code, data


def get_payment_status_v2(
    reference: str,
    timeout: int = 60,
) -> tuple[int, dict[str, Any] | list | str]:
    """
    Vérifie le statut d'un paiement via MOKO API v2.
    
    GET /v1/payments/status?reference=xxx
    
    Args:
        reference: Référence du paiement à vérifier
        timeout: Secondes d'attente réseau. Le défaut de 60 s convient à un
            worker Celery, qui n'a que son propre temps à perdre. Il ne convient
            PAS à une vue HTTP : gunicorn tourne à 2 workers × 4 threads avec
            `--timeout 60` (voir entrypoint.sh), donc un MOKO lent y bloquerait
            un huitième de la capacité de la plateforme et atteindrait la limite
            de gunicorn elle-même. Les appelants HTTP passent une valeur courte.
    
    Returns:
        Tuple (http_code, response_data)
        
    Response example:
        {
            "payment": {
                "id": 47001649,
                "reference": "INV-2026-00277HH",
                "status": "Successful",  # ou Submitted, Pending, Failed
                "gateway_reference": "pd20260410177583222304111d6b4",
                ...
            }
        }
    
    Statuts possibles:
        - Submitted: Paiement soumis, en attente de traitement
        - Pending: Paiement en cours de traitement
        - Successful: Paiement réussi
        - Failed: Paiement échoué
    """
    _require_config_v2()
    
    base_url = _get_base_url()
    params = urlencode({"reference": reference})
    url = f"{base_url}/v1/payments/status?{params}"
    
    headers = {
        "Authorization": f"Bearer {_get_api_key()}",
    }
    
    logger.debug("MOKO v2 check status: ref=%s", reference)
    
    code, data = _get_json(url, headers=headers, timeout=timeout)
    
    if code >= 400:
        logger.warning("MOKO v2 status check failed: ref=%s code=%s", reference, code)
    
    return code, data


def extract_transaction_id_v2(data: dict[str, Any] | list | str | None) -> str:
    """
    Extrait l'identifiant de transaction depuis la réponse d'initiation v2.
    
    Cherche dans gateway_response.Transaction_id
    """
    if not isinstance(data, dict):
        return ""
    
    # Chercher dans gateway_response
    gw = data.get("gateway_response") or data.get("Gateway_response") or {}
    if isinstance(gw, dict):
        tid = (
            gw.get("Transaction_id")
            or gw.get("transaction_id")
            or ""
        )
        if tid:
            return str(tid).strip()
    
    # Fallback: chercher dans payment
    payment = data.get("payment") or {}
    if isinstance(payment, dict):
        tid = payment.get("gateway_reference") or ""
        if tid:
            return str(tid).strip()
    
    return ""


def extract_payment_status_v2(data: dict[str, Any] | list | str | None) -> str:
    """
    Extrait le statut du paiement depuis la réponse de status v2.
    
    Retourne: Submitted, Pending, Successful, Failed, ou chaîne vide
    """
    if not isinstance(data, dict):
        return ""
    
    payment = data.get("payment") or {}
    if isinstance(payment, dict):
        status = payment.get("status") or payment.get("Status") or ""
        return str(status).strip()
    
    return ""


def is_payment_successful_v2(status: str) -> bool:
    """Vérifie si le statut indique un paiement réussi."""
    return status.lower() in ("successful", "success", "completed")


def is_payment_failed_v2(status: str) -> bool:
    """Vérifie si le statut indique un paiement échoué."""
    return status.lower() in ("failed", "error", "cancelled", "canceled", "rejected")


def is_payment_pending_v2(status: str) -> bool:
    """Vérifie si le statut indique un paiement en cours."""
    return status.lower() in ("submitted", "pending", "processing")


# ─────────────────────────────────────────────────────────────────────────────
# Les aides partagées par les deux paiements Mobile Money de la plateforme :
# l'abonnement d'un établissement, et le matériel que le réseau de parrainage
# reverse. Elles vivaient, privées, dans `views.py` des abonnements ;
# `tests/test_moko_rappel.py` fixe le comportement qu'elles doivent garder.
# ─────────────────────────────────────────────────────────────────────────────


def normaliser_numero(brut: str) -> str:
    """Le numéro tel que Moko l'attend : les chiffres seuls."""
    return "".join(c for c in (brut or "").strip() if c.isdigit())


def corps_en_erreur(data) -> bool:
    """Moko a refusé l'initiation (ou rendu un corps qui n'est pas un objet)."""
    if not isinstance(data, dict):
        return True
    return str(data.get("Status", "")).strip().lower() == "error"


def accuse_de_reception(data) -> bool:
    """Moko a accusé réception de l'initiation."""
    if not isinstance(data, dict):
        return False
    return str(data.get("Status", "")).strip().lower() == "success"


def secret_de_rappel() -> str:
    return getattr(settings, "MOKO_CALLBACK_SECRET", "") or ""


def adresse_de_rappel(chemin: str) -> str:
    """L'adresse que Moko rappellera, jeton compris s'il est configuré.

    ⚠ Le jeton voyage en paramètre d'adresse : c'est le chemin que Moko emploie
    aujourd'hui. Il se lit donc dans les journaux d'accès d'un mandataire, et
    c'est pourquoi un rappel ne doit pas être cru sur parole.
    """
    adresse = f"{settings.PUBLIC_BACKEND_URL.rstrip('/')}/{chemin.lstrip('/')}"
    secret = secret_de_rappel()
    if secret:
        adresse = f"{adresse}?{urlencode({'token': secret})}"
    return adresse


def rappel_autorise(entetes, parametres) -> bool:
    """Le jeton du rappel, dans l'ordre : Bearer, X-Webhook-Token, ``?token=``.

    Sans secret configuré, tout rappel passe : c'est le comportement de
    développement, et `partners.E001` l'interdit hors DEBUG dès que le
    parrainage est allumé.
    """
    import hmac

    attendu = secret_de_rappel()
    if not attendu:
        return True
    autorisation = entetes.get("Authorization", "") or ""
    fourni = ""
    if autorisation.lower().startswith("bearer "):
        fourni = autorisation[7:].strip()
    if not fourni:
        fourni = entetes.get("X-Webhook-Token", "") or ""
    if not fourni:
        fourni = parametres.get("token", "") or ""
        if fourni:
            logger.warning(
                "MOKO callback: secret reçu en query string (deprecated). "
                "Migrer côté Moko vers Authorization: Bearer."
            )
    if not fourni or not hmac.compare_digest(fourni, attendu):
        logger.warning("MOKO callback: invalid or missing secret")
        return False
    return True


class Rappel:
    """Ce qu'un rappel de Moko dit, quel que soit son format (v2 ou ancien)."""

    __slots__ = ("reference", "statut", "description", "montant")

    def __init__(self, reference, statut, description, montant):
        self.reference = reference
        self.statut = statut
        self.description = description
        self.montant = montant


def lire_rappel(corps: dict) -> Rappel:
    """La référence, le statut, la description et le montant d'un rappel."""
    reference = statut = None
    description = ""
    montant = None

    paiement = corps.get("payment")
    if isinstance(paiement, dict):
        reference = paiement.get("reference")
        statut = paiement.get("status")
        description = paiement.get("description") or ""
        if "amount" in paiement:
            montant = paiement.get("amount")

    if not reference:
        reference = corps.get("Reference") or corps.get("reference")
    if not statut:
        statut = (
            corps.get("Trans_Status")
            or corps.get("trans_status")
            or corps.get("status")
            or ""
        )
    if not description:
        description = (
            corps.get("Trans_Status_Description")
            or corps.get("Status_Description")
            or corps.get("description")
            or ""
        )
    if montant is None:
        montant = corps.get("amount") or corps.get("Amount")
    return Rappel(reference, statut, description, montant)


def montant_du_rappel(montant):
    """Le montant annoncé, en `Decimal` ; ``None`` s'il est illisible.

    ⚠ `decimal.InvalidOperation` n'est ni un `ValueError` ni un `TypeError` :
    un montant comme « dix » faisait répondre 500 au rappel, que Moko rejoue,
    au lieu du 400 que le code voulait rendre.

    ⚠ « NaN » se LIT, lui (et le JSON de Python accepte ``NaN`` nu) : c'est la
    comparaison suivante qui levait `InvalidOperation`, donc le même 500. Un
    montant qui n'est pas fini est illisible.
    """
    from decimal import Decimal, InvalidOperation

    try:
        valeur = Decimal(str(montant))
    except (TypeError, ValueError, InvalidOperation):
        return None
    return valeur if valeur.is_finite() else None


def filtre_de_cadence(cadence, maintenant):
    """Les tentatives DUES selon une cadence ``{statut: ((âge max, intervalle), …)}``,
    en SQL, sans la clause « jamais interrogée » que chaque appelant ajoute.

    ⚠ En SQL, et AVANT le plafond de lot : filtrée après la coupe, de vieux
    échecs hors cadence occuperaient tout le lot et évinceraient une tentative
    fraîche, celle dont l'argent peut être en transit. C'est le corps commun du
    rapprochement des abonnements et de celui du matériel.
    """
    from functools import reduce
    from operator import or_

    from django.db.models import Q

    dus = []
    for statut, paliers in cadence.items():
        borne_haute = None  # âge minimal du palier, sous forme de date
        for age_max, intervalle in paliers:
            palier = Q(status=statut, last_reconciled_at__lte=maintenant - intervalle)
            if borne_haute is not None:
                palier &= Q(created_at__lte=borne_haute)
            if age_max is not None:
                palier &= Q(created_at__gt=maintenant - age_max)
                borne_haute = maintenant - age_max
            dus.append(palier)
    return reduce(or_, dus)
