"""
Les documents du comptage de caisse : la fiche d'un comptage, le journal.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LE TICKET ET LA FICHE NE DISENT PAS LA MÊME CHOSE, ET LES DEUX SERVENT.      │
│                                                                              │
│ Le ticket thermique (`core/src/receipt/documents/cash-count.ts`) sort au     │
│ comptoir, sous le numéro définitif, et se remet ou se classe à côté du       │
│ tiroir. La fiche A4 se range dans un dossier et s'envoie : c'est elle qui    │
│ porte l'identité complète de l'établissement, et c'est le SERVEUR qui la     │
│ rend, comme tout document A4 du produit depuis la session du 2026-09-04.     │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ UNE DEVISE NON COMPTÉE S'ÉCRIT « non compté », JAMAIS ZÉRO. C'est la règle du
  produit appliquée à l'argent : un zéro AFFIRME un tiroir vide, quand le
  compteur ne l'a simplement pas regardé. Elle vaut pour l'écran, pour le
  ticket et pour ce document - et sur celui-ci elle décide d'une colonne.
"""
from apps.core.exports import (
    KIND_DATETIME,
    KIND_MONEY,
    KIND_TEXT,
    ReportColumn,
    ReportSpec,
)

#: Ce que le nom du fichier porte, à côté de la référence du comptage.
BASENAME_FICHE = 'comptage_de_caisse'
BASENAME_JOURNAL = 'comptages_de_caisse'

#: Une devise que le compteur n'a pas regardée.
NON_COMPTE = 'non compté'


def _depots(comptage):
    """Les dépôts comptés, ou l'établissement quand il n'y en a aucun."""
    noms = [w.name for w in comptage.warehouses.all()]
    return ', '.join(sorted(noms)) if noms else "Tout l'établissement"


def build_cash_count_sheet(comptage, lignes, organization):
    """
    La fiche d'UN comptage : attendu, compté, écart, par devise.

    ⚠ AUCUN TOTAL GÉNÉRAL (`grand_total=False`) : les devises d'un tiroir ne
      s'additionnent pas, et une somme de francs et de dollars rendrait un
      nombre qui n'existe pas. C'est la règle du bilan de caisse, reprise ici.

    ⚠ `currency_field` NOMME LA DEVISE DE CHAQUE LIGNE : sans lui, les trois
      colonnes prendraient les décimales de l'établissement, et un écart de
      120,75 USD sortirait « 121 » sur un document tenu en francs.
    """
    rows = [
        {
            'currency': ligne.currency,
            'expected': ligne.expected,
            'counted': NON_COMPTE if ligne.counted is None else ligne.counted,
            'difference': NON_COMPTE if ligne.difference is None else ligne.difference,
        }
        for ligne in lignes
    ]

    resume = [
        ('Comptage', comptage.reference),
        ('Compté par', getattr(comptage.counted_by, 'full_name', '') or '-'),
        ('Périmètre', _depots(comptage)),
    ]
    if comptage.adjusted:
        # L'état de l'écart est la première chose qu'on vient relire sur un
        # comptage classé : constaté seulement, ou inscrit en caisse.
        resume.append(('Écart', 'inscrit en caisse'))

    return ReportSpec(
        title='Comptage de caisse',
        subtitle=comptage.reference,
        organization=organization,
        columns=[
            ReportColumn('currency', 'Devise', width=22),
            ReportColumn('expected', 'Attendu', width=34, kind=KIND_MONEY),
            # ⚠ `KIND_TEXT` ET NON `KIND_MONEY` : ces deux colonnes portent
            #   « non compté » sur une devise que personne n'a regardée, et un
            #   moteur qui les formaterait en argent écrirait zéro à sa place.
            #   Elles sont alignées à droite comme leurs voisines.
            ReportColumn('counted', 'Compté', width=34, kind=KIND_TEXT, align='right'),
            ReportColumn('difference', 'Écart', width=34, kind=KIND_TEXT, align='right'),
        ],
        rows=rows,
        summary=resume,
        filters_applied=(
            ('Compté le', comptage.counted_at),
            ('Note', comptage.notes or '-'),
        ),
        currency_field='currency',
        grand_total=False,
    )


def build_cash_count_journal(queryset, organization):
    """
    Le journal des comptages : qui a compté quoi, quand, et avec quel écart.

    ⚠ L'ÉCART D'UN COMPTAGE MULTI-DEVISE NE SE RÉSUME PAS EN UN NOMBRE, et
      c'est pourquoi la colonne est du TEXTE : « -100 CDF, +2 USD » se lit,
      une somme ne voudrait rien dire. Le détail devise par devise vit sur la
      fiche, que cette ligne désigne par sa référence.
    """
    rows = []
    for comptage in queryset:
        ecarts = [
            f"{ligne.difference:+} {ligne.currency}"
            for ligne in comptage.currencies.all()
            if ligne.difference not in (None,) and ligne.difference != 0
        ]
        rows.append({
            'reference': comptage.reference,
            'counted_at': comptage.counted_at,
            'counted_by': getattr(comptage.counted_by, 'full_name', '') or '-',
            'warehouses': _depots(comptage),
            'difference': ', '.join(ecarts) if ecarts else 'aucun',
            'adjusted': 'oui' if comptage.adjusted else 'non',
        })

    return ReportSpec(
        title='Comptages de caisse',
        organization=organization,
        columns=[
            ReportColumn('reference', 'Comptage', width=38),
            ReportColumn('counted_at', 'Compté le', width=34, kind=KIND_DATETIME),
            ReportColumn('counted_by', 'Compté par', width=38),
            ReportColumn('warehouses', 'Périmètre', width=46),
            ReportColumn('difference', 'Écart', width=40, align='right'),
            ReportColumn('adjusted', 'Inscrit', width=20, align='center'),
        ],
        rows=rows,
        grand_total=False,
    )
