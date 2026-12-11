"""
Les dates de péremption : la fenêtre, le vendable, la règle d'entrée, l'état
d'un lot, et la tolérance des anciens terminaux.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE MARCHANDISE PÉRIMÉE NE SE VEND PAS (décision du 2026-12-09).            │
│                                                                              │
│ Elle reste dans le rayon et dans le stock physique, mais elle ne compte pas │
│ dans ce qu'on peut encaisser : vendable = disponible − quantité des lots    │
│ dont la date est passée. Le serveur le refuse (`lot_perime`), le comptoir   │
│ du web et le terminal le disent avant le ticket (`@vente-facile/core`).     │
│                                                                              │
│ `Stock.available_quantity` reste PHYSIQUE : les seuils de réassort, la      │
│ valeur du stock et les transferts parlent de ce qui est là.                  │
└──────────────────────────────────────────────────────────────────────────────┘

Un lot daté d'AUJOURD'HUI n'est pas périmé : il l'est le lendemain, au jour du
MARCHAND (`timezone.localdate()`), comme `StockBatch.is_expired`.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from apps.core.exceptions import LotPerime

ZERO = Decimal('0.000')
FENETRE_PAR_DEFAUT = 30

PERIME = 'perime'
BIENTOT = 'bientot'
OK = 'ok'
SANS_DATE = 'sans_date'
ETATS = (PERIME, BIENTOT, OK, SANS_DATE)


# ---------------------------------------------------------------------------
# La fenêtre d'alerte
# ---------------------------------------------------------------------------

def fenetre(organization) -> int:
    """« Prévenir N jours avant », réglé par l'établissement (défaut 30)."""
    from apps.settings.models import OrganizationSettings

    jours = (
        OrganizationSettings.objects.filter(
            organization_id=getattr(organization, 'id', organization),
        ).values_list('expiry_warning_days', flat=True).first()
    )
    return int(jours or FENETRE_PAR_DEFAUT)


def fenetres(organization_ids) -> dict:
    """La fenêtre de chaque établissement, en une requête."""
    from apps.settings.models import OrganizationSettings

    lues = dict(
        OrganizationSettings.objects.filter(organization_id__in=list(organization_ids))
        .values_list('organization_id', 'expiry_warning_days')
    )
    return {oid: int(lues.get(oid) or FENETRE_PAR_DEFAUT) for oid in organization_ids}


# ---------------------------------------------------------------------------
# L'état d'un lot
# ---------------------------------------------------------------------------

def etat(expiry_date, *, aujourdhui=None, jours=FENETRE_PAR_DEFAUT) -> str:
    """`perime`, `bientot`, `ok` ou `sans_date`, au jour du marchand."""
    if not expiry_date:
        return SANS_DATE
    aujourdhui = aujourdhui or timezone.localdate()
    if expiry_date < aujourdhui:
        return PERIME
    if expiry_date <= aujourdhui + timedelta(days=jours):
        return BIENTOT
    return OK


def filtre_etat(nom, *, aujourdhui, jours) -> Q:
    """Le même état, exprimé en SQL, pour borner une liste de lots."""
    if nom == PERIME:
        return Q(expiry_date__lt=aujourdhui)
    if nom == BIENTOT:
        return Q(expiry_date__gte=aujourdhui, expiry_date__lte=aujourdhui + timedelta(days=jours))
    if nom == OK:
        return Q(expiry_date__gt=aujourdhui + timedelta(days=jours))
    if nom == SANS_DATE:
        return Q(expiry_date__isnull=True)
    raise ValueError(nom)


def date_fr(jour: date) -> str:
    """« 31/12/2026 » : la date des messages et des alertes, jamais l'ISO."""
    return jour.strftime('%d/%m/%Y') if jour else ''


JOURS_MAX = 365


def lire_jours(brut, defaut: int) -> int:
    """
    Un `?days=` lu sans 500 : absent, la fenêtre de l'établissement ; illisible
    ou hors de 1 à 365, un refus nommé.
    """
    from rest_framework.exceptions import ValidationError

    if brut in (None, ''):
        return int(defaut)
    try:
        jours = int(str(brut).strip())
    except (TypeError, ValueError):
        raise ValidationError({'days': 'Nombre de jours illisible.'})
    if not 1 <= jours <= JOURS_MAX:
        raise ValidationError({'days': f'Entre 1 et {JOURS_MAX} jours.'})
    return jours


def lots_bientot(queryset, *, jours, aujourdhui=None):
    """Les lots qui portent encore une quantité et périment dans la fenêtre."""
    aujourdhui = aujourdhui or timezone.localdate()
    return queryset.filter(
        filtre_etat(BIENTOT, aujourdhui=aujourdhui, jours=jours), quantity__gt=0,
    )


def sans_date_par_paire(stocks, lots):
    """
    La part SANS DATE de chaque (article, variante, entrepôt), en deux requêtes
    groupées : Σ stock − Σ lots DATÉS qui portent une quantité. Elle couvre à
    la fois le stock qu'aucun lot ne couvre et les lots sans date.

    `stocks` et `lots` sont des querysets DÉJÀ bornés (organisation, périmètre,
    filtres de l'écran). Rend `[{product_id, variant_id, warehouse_id,
    quantite, stock}]`, les seules paires qui ont une part sans date.
    """
    totaux = {
        (l['product_id'], l['variant_id'], l['warehouse_id']): Decimal(l['total'])
        for l in stocks.filter(quantity__gt=0).order_by()
        .values('product_id', 'variant_id', 'warehouse_id')
        .annotate(total=Sum('quantity'))
    }
    if not totaux:
        return []
    produits = {p for p, _v, _w in totaux}
    dates = {
        (l['product_id'], l['variant_id'], l['warehouse_id']): Decimal(l['total'])
        for l in lots.filter(
            quantity__gt=0, expiry_date__isnull=False, product_id__in=produits,
        ).order_by()
        .values('product_id', 'variant_id', 'warehouse_id')
        .annotate(total=Sum('quantity'))
    }
    lignes = []
    for cle, total in totaux.items():
        reste = total - dates.get(cle, ZERO)
        if reste > 0:
            produit, variante, entrepot = cle
            lignes.append({
                'product_id': produit,
                'variant_id': variante,
                'warehouse_id': entrepot,
                'quantite': reste,
                'stock': total,
            })
    return lignes


# ---------------------------------------------------------------------------
# Le vendable
# ---------------------------------------------------------------------------

def quantites_perimees(organization, warehouse, cles=None) -> dict:
    """
    `{(article, variante): (quantité périmée, plus ancienne date)}` d'un
    entrepôt, en UNE requête groupée. `cles` borne aux paires demandées.
    """
    from .models import StockBatch

    qs = StockBatch.objects.filter(
        organization_id=getattr(organization, 'id', organization),
        warehouse_id=getattr(warehouse, 'id', warehouse),
        quantity__gt=0,
        expiry_date__lt=timezone.localdate(),
    )
    if cles is not None:
        produits = {p for p, _v in cles}
        if not produits:
            return {}
        qs = qs.filter(product_id__in=produits)
    from django.db.models import Min

    lignes = (
        qs.order_by()
        .values('product_id', 'variant_id')
        .annotate(quantite=Sum('quantity'), plus_ancienne=Min('expiry_date'))
    )
    return {
        (l['product_id'], l['variant_id']): (Decimal(l['quantite']), l['plus_ancienne'])
        for l in lignes
    }


def exiger_vendable(produit, demande, disponible, perime) -> None:
    """
    Refuse une demande que seuls des lots PÉRIMÉS couvriraient.

    `perime` = `(quantité, plus ancienne date)` ou `None`. Le manque de stock
    PHYSIQUE est l'affaire de l'appelant (`stock_insuffisant`), refusé AVANT :
    dire « périmé » à qui n'a simplement pas la marchandise enverrait la
    chercher dans le rayon.
    """
    if perime is None or tolere():
        return
    quantite, plus_ancienne = perime
    quantite = min(Decimal(quantite), max(Decimal(disponible), ZERO))
    if quantite <= 0:
        return
    vendable = Decimal(disponible) - quantite
    if Decimal(demande) <= vendable:
        return
    from .packaging import PackagingService

    lu_perime = PackagingService.format_base_total(produit, quantite)
    lu_vendable = PackagingService.format_base_total(produit, max(vendable, ZERO))
    raise LotPerime(
        f"{produit.name} : {lu_perime} sont périmés (depuis le {date_fr(plus_ancienne)}) "
        f"et ne se vendent pas. Vendable : {lu_vendable}."
    )


# ---------------------------------------------------------------------------
# La règle d'entrée
# ---------------------------------------------------------------------------

DATE_REQUISE = "Cet article est périssable : indiquez sa date de péremption."
DATE_PASSEE = "Cette date de péremption est déjà passée : une marchandise périmée ne s'entre pas en stock."


def refus_de_date(produit, peremption, *, jour=None):
    """
    `(message, code)` si l'entrée d'un lot viole la règle, sinon `None`.

    Un article périssable exige sa date, jamais antérieure au jour de l'acte.
    Sous la tolérance d'un ancien terminal, rien n'est exigé.
    """
    if tolere():
        return None
    if getattr(produit, 'has_expiry_date', False) and not peremption:
        return DATE_REQUISE, 'date_peremption_requise'
    if peremption:
        from apps.core.clock import maintenant

        jour = jour or timezone.localdate(maintenant())
        if peremption < jour:
            return DATE_PASSEE, 'date_peremption_passee'
    return None


# ---------------------------------------------------------------------------
# Les alertes d'un lot
# ---------------------------------------------------------------------------

def resoudre_alertes_des_lots(ids) -> int:
    """Résout les alertes de péremption ouvertes sur ces lots."""
    ids = [i for i in ids if i]
    if not ids:
        return 0
    from apps.core.bulk import bulk_update_rows
    from apps.notifications.models import Alert

    return bulk_update_rows(
        Alert.objects.filter(
            alert_type__in=[Alert.AlertType.EXPIRING_PRODUCT, Alert.AlertType.EXPIRED_PRODUCT],
            resource_type='stock_batch',
            resource_id__in=ids,
            status__in=[Alert.Status.ACTIVE, Alert.Status.ACKNOWLEDGED],
        ),
        status=Alert.Status.RESOLVED,
        resolved_at=timezone.now(),
    )


# ---------------------------------------------------------------------------
# La tolérance des anciens terminaux
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Tolerance:
    organization: object
    operation_id: object


_tolerance = ContextVar('tolerance_peremption', default=None)


@contextmanager
def tolerance_peremption(organization, *, operation_id=None):
    """
    Un acte du journal que son terminal a fait SANS appliquer la règle.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LA RÈGLE S'APPLIQUE À UN ACTE SI LE TERMINAL L'APPLIQUAIT QUAND IL L'A  │
    │ FAIT. Même forme que `assortiment.tolerance_du_terminal` : le terminal  │
    │ marque l'acte (`regle_peremption`) une fois ses lots tirés en entier.   │
    │ Sans marque, son comptoir vendait les lots périmés et son ticket est     │
    │ sorti : refuser maintenant mettrait une vente légitime en quarantaine.  │
    │ Sous cette tolérance, la vente passe (les périmés sont pris en DERNIER), │
    │ et une entrée périssable sans date ou datée du passé est acceptée.       │
    │ Chaque ligne de registre écrite le porte dans `data`.                    │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    jeton = _tolerance.set(_Tolerance(organization, operation_id))
    try:
        yield
    finally:
        _tolerance.reset(jeton)


def tolere() -> bool:
    return _tolerance.get() is not None


def trace_de_tolerance() -> dict:
    tolerance = _tolerance.get()
    if tolerance is None:
        return {}
    return {'tolere': True, 'operation_id': str(tolerance.operation_id or '')}
