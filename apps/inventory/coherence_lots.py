"""
Les deux invariants des lots, mesurés en base (lecture seule).

1. Σ registre d'un lot = sa quantité.
2. Σ lots (article, variante, entrepôt) ≤ Σ `Stock.quantity` de la paire.

Lus par `reparer_lots` (qui répare), `verifier_deploiement` et
`check_stock_consistency` (qui signalent). Une seule mesure, trois lecteurs :
deux comptes écrits séparément finiraient par ne plus compter la même chose.
"""
from decimal import Decimal

from django.db.models import DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Stock, StockBatch, StockBatchEntry

ZERO = Decimal('0.000')
_DECIMAL = DecimalField(max_digits=15, decimal_places=3)


def lots_au_dela_du_stock(organization_id=None) -> list:
    """`[{organization_id, product_id, variant_id, warehouse_id, lots, stock}]`."""
    lots = StockBatch.objects.filter(quantity__gt=0)
    stocks = Stock.objects.all()
    if organization_id:
        lots = lots.filter(organization_id=organization_id)
        stocks = stocks.filter(organization_id=organization_id)
    par_lots = {
        (l['organization_id'], l['product_id'], l['variant_id'], l['warehouse_id']): l['total']
        for l in lots.order_by()
        .values('organization_id', 'product_id', 'variant_id', 'warehouse_id')
        .annotate(total=Sum('quantity'))
    }
    if not par_lots:
        return []
    par_stock = {
        (l['organization_id'], l['product_id'], l['variant_id'], l['warehouse_id']): l['total']
        for l in stocks.filter(product_id__in={c[1] for c in par_lots}).order_by()
        .values('organization_id', 'product_id', 'variant_id', 'warehouse_id')
        .annotate(total=Sum('quantity'))
    }
    derives = []
    for cle, total_lots in par_lots.items():
        stock = max(ZERO, Decimal(par_stock.get(cle) or ZERO))
        if Decimal(total_lots) > stock:
            org, produit, variante, entrepot = cle
            derives.append({
                'organization_id': org, 'product_id': produit,
                'variant_id': variante, 'warehouse_id': entrepot,
                'lots': Decimal(total_lots), 'stock': stock,
            })
    return derives


def registres_faux(organization_id=None):
    """Les lots dont Σ registre ≠ quantité (queryset annoté `registre`)."""
    somme = (
        StockBatchEntry.objects.filter(batch_id=OuterRef('pk')).order_by()
        .values('batch_id').annotate(total=Sum('quantity')).values('total')
    )
    qs = StockBatch.objects.annotate(
        registre=Coalesce(Subquery(somme, output_field=_DECIMAL), Value(ZERO), output_field=_DECIMAL),
    )
    if organization_id:
        qs = qs.filter(organization_id=organization_id)
    return qs.exclude(registre=F('quantity'))


def lots_perimes_porteurs(organization_id=None):
    """Les lots périmés qui portent encore une quantité (à retirer du rayon)."""
    qs = StockBatch.objects.filter(quantity__gt=0, expiry_date__lt=timezone.localdate())
    if organization_id:
        qs = qs.filter(organization_id=organization_id)
    return qs
