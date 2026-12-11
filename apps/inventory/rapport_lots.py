"""
Le document des lots (page « Péremptions ») : les lots d'un état, ou la part
sans date de chaque article, tels que l'écran les montre.

Rendu par le registre d'exports serveur, comme tous les documents A4 : le PDF,
le classeur et le CSV d'un même export ne peuvent pas diverger.
"""
from apps.core.exports import (
    KIND_DATE,
    KIND_MEASURE,
    KIND_NUMBER,
    KIND_TEXT,
    ReportColumn,
    ReportSpec,
)

from . import peremption
from .packaging import PackagingService

LIBELLES_ETAT = {
    peremption.PERIME: 'Périmé',
    peremption.BIENTOT: 'Bientôt périmé',
    peremption.OK: 'En date',
    peremption.SANS_DATE: 'Sans date',
}

TITRES = {
    peremption.PERIME: 'Lots périmés',
    peremption.BIENTOT: 'Lots bientôt périmés',
    peremption.OK: 'Lots en date',
    peremption.SANS_DATE: 'Marchandise sans date',
    None: 'Lots',
}

COLONNES_LOTS = (
    ReportColumn(key='batch_number', header='Lot', kind=KIND_TEXT, width=30),
    ReportColumn(key='product', header='Article', kind=KIND_TEXT, width=60),
    ReportColumn(key='warehouse', header='Entrepôt', kind=KIND_TEXT, width=34),
    ReportColumn(key='expiry_date', header='Péremption', kind=KIND_DATE, width=24),
    ReportColumn(key='days', header='Jours', kind=KIND_NUMBER, width=16),
    ReportColumn(key='etat', header='État', kind=KIND_TEXT, width=24),
    ReportColumn(key='quantity', header='Quantité', kind=KIND_MEASURE, width=34),
)

COLONNES_SANS_DATE = (
    ReportColumn(key='product', header='Article', kind=KIND_TEXT, width=70),
    ReportColumn(key='sku', header='Code', kind=KIND_TEXT, width=28),
    ReportColumn(key='warehouse', header='Entrepôt', kind=KIND_TEXT, width=40),
    ReportColumn(key='quantity', header='Sans date', kind=KIND_MEASURE, width=40),
    ReportColumn(key='stock', header='Stock', kind=KIND_MEASURE, width=40),
)


def build_lots_report(lots, organization, *, etat, jours, aujourdhui, filters_applied=()):
    """Les lots du périmètre filtré, dans l'ordre de l'écran."""
    lignes = []
    for lot in lots:
        etat_du_lot = peremption.etat(lot.expiry_date, aujourdhui=aujourdhui, jours=jours)
        lignes.append({
            'batch_number': lot.batch_number,
            'product': lot.product.name,
            'warehouse': lot.warehouse.name,
            'expiry_date': lot.expiry_date,
            'days': (lot.expiry_date - aujourdhui).days if lot.expiry_date else None,
            'etat': LIBELLES_ETAT[etat_du_lot],
            'quantity': PackagingService.format_base_total(lot.product, lot.quantity),
        })
    return ReportSpec(
        title=TITRES.get(etat, 'Lots'),
        organization=organization,
        columns=COLONNES_LOTS,
        rows=lignes,
        subtitle=f"Alerte {jours} jours avant la péremption",
        filters_applied=filters_applied,
        summary=(('Lots', str(len(lignes))),),
        landscape_mode=True,
        empty_message='Aucun lot ne correspond aux critères retenus.',
    )


def build_sans_date_report(paires, organization, *, filters_applied=()):
    """`paires` : les lignes de `sans_date` déjà résolues (article, entrepôt)."""
    lignes = [
        {
            'product': p['produit'].name,
            'sku': p['produit'].sku or '',
            'warehouse': p['entrepot'].name,
            'quantity': PackagingService.format_base_total(p['produit'], p['quantite']),
            'stock': PackagingService.format_base_total(p['produit'], p['stock']),
        }
        for p in paires
    ]
    return ReportSpec(
        title=TITRES[peremption.SANS_DATE],
        organization=organization,
        columns=COLONNES_SANS_DATE,
        rows=lignes,
        subtitle='Articles périssables dont une partie du stock n\'a pas de date',
        filters_applied=filters_applied,
        summary=(('Articles', str(len(lignes))),),
        landscape_mode=True,
        empty_message='Toute la marchandise périssable porte une date.',
    )
