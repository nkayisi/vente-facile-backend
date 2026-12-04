"""
Les rapports de caisse, décrits pour l'export : les quatre rapports de
mouvements (jour, mois, année, période) et les trois vues du bilan (Actif,
Passif, Synthèse).

┌──────────────────────────────────────────────────────────────────────────────┐
│ ILS ÉTAIENT DESSINÉS DANS LE NAVIGATEUR.                                    │
│                                                                              │
│ `cashbook/reports/page.tsx` montait quatre PDF en jsPDF (`printDailyReport`, │
│ `printMonthlyReport`, `printAnnualReport`, `printCustomReport`), avec ses    │
│ propres styles et son propre bandeau. PDF seul, aucun classeur, aucun CSV,   │
│ et une marque tenue en phase à la main avec celle du serveur.                │
│                                                                              │
│ ⚠ Et le journalier ne mettait dans son tableau que la PAGE affichée          │
│ (`movements.results` est paginé), sous une synthèse qui annonçait toute la   │
│ journée : le document mentait sur son propre contenu, comme les huit onglets │
│ le faisaient avant leur reprise.                                             │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE COLONNE PAR DEVISE.                                                      │
│                                                                              │
│ Ces documents montraient une ligne par devise, avec une colonne « Devise »   │
│ et un sous-total par monnaie : le journal du jour était découpé en autant de │
│ blocs que de devises, et perdait sa chronologie. Chaque devise a désormais   │
│ ses colonnes (`ReportColumn.currency`) : le journal se lit dans l'ordre des  │
│ heures, et un total de colonne est légitime puisqu'il ne mêle rien.          │
└──────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────────────────┐
│ ET UNE COLONNE CONVERTIE À CÔTÉ, DÈS DEUX DEVISES.                           │
│                                                                              │
│ « Net converti » (les quatre rapports) et « Total converti » (le bilan)      │
│ portent la ligne en devise principale : les flux au taux FIGÉ de chaque      │
│ mouvement, les soldes au taux DU JOUR. À une seule devise, la colonne        │
│ répéterait celle de la devise : elle n'existe pas.                           │
└──────────────────────────────────────────────────────────────────────────────┘

Un seul endpoint sert les sept documents : ils ne diffèrent que par leur pas de
temps et leur vue. Sept actions donneraient sept fois la même plomberie, et
c'est là que les écarts naissent.
"""
from decimal import Decimal

from apps.core.clock import heure_locale
from apps.core.exports import (
    KIND_MONEY,
    KIND_NUMBER,
    KIND_TEXT,
    STYLE_GRAND_TOTAL,
    STYLE_TOTAL,
    ReportColumn,
    ReportSpec,
    currency_decimals,
    format_number,
)

from .soldes import convertir

ZERO = Decimal('0.00')

#: Les intitulés des quatre portées, tels que les onglets de l'écran les nomment.
SCOPE_TITLES = {
    'daily': 'Rapport journalier de caisse',
    'monthly': 'Rapport mensuel de caisse',
    'annual': 'Rapport annuel de caisse',
    'custom': 'Rapport de caisse personnalisé',
}

SCOPE_BASENAMES = {
    'daily': 'rapport_journalier_caisse',
    'monthly': 'rapport_mensuel_caisse',
    'annual': 'rapport_annuel_caisse',
    'custom': 'rapport_caisse_personnalise',
}

#: Les vues d'un document de caisse. `mouvements` est le rapport historique.
VUES_DOCUMENT = ('mouvements', 'actif', 'passif', 'synthese')

VUE_TITLES = {
    'actif': 'Actif de caisse',
    'passif': 'Passif de caisse',
    'synthese': 'Synthèse de caisse',
}

_SUFFIXES = {
    'daily': 'journalier', 'monthly': 'mensuel',
    'annual': 'annuel', 'custom': 'personnalise',
}


def basename(scope, vue='mouvements') -> str:
    """Le nom du fichier téléchargé : la vue, puis la portée."""
    if vue == 'mouvements':
        return SCOPE_BASENAMES[scope]
    return f"{vue}_caisse_{_SUFFIXES[scope]}"


def colonnes_par_devise(devises, gabarit, largeur) -> list:
    """
    Les colonnes d'argent d'un tableau : pour chaque devise, celles du gabarit.

    `gabarit` est une suite de `(cle, intitule)` : `[('in', 'Entrée')]` donne
    une colonne « Entrée USD », clé `in:USD`, liée à sa devise.
    """
    return [
        ReportColumn(f'{cle}:{devise}', f'{intitule} {devise}', largeur, KIND_MONEY,
                     currency=devise)
        for devise in devises
        for cle, intitule in gabarit
    ]


def _synthese_par_devise(by_currency) -> list:
    """
    Ouverture, entrées, sorties et clôture, DEVISE PAR DEVISE, pour le cartouche.

    Chaque case porte son code et ses PROPRES décimales : le CDF n'en a aucune,
    le dollar en a deux.
    """
    lignes = []
    for row in by_currency:
        code = row['currency']
        d = currency_decimals(code)
        for cle, libelle in (
            ('opening_balance', 'Ouverture'),
            ('total_in', 'Entrées'),
            ('total_out', 'Sorties'),
            ('closing_balance', 'Clôture'),
        ):
            lignes.append((f"{code} · {libelle}", format_number(row.get(cle) or ZERO, d)))
    return lignes


def _synthese_du_bilan(bilan) -> list:
    """
    Le cartouche d'un document du bilan : report, actif, passif et solde de fin,
    devise par devise, LUS DANS LE BILAN.

    ⚠ Pas les entrées et les sorties brutes du rapport : la monnaie rendue est
    une SORTIE de caisse que le bilan déduit des ventes. Le cartouche brut
    écrivait « Sorties 742,20 » au-dessus d'un « Total du passif » de 81,00, et
    le lecteur ne pouvait pas savoir lequel croire.
    """
    lignes = []
    for code in bilan['currencies']:
        d = currency_decimals(code)
        for cle, libelle in (
            ('opening', 'Report à nouveau'),
            ('total_in', 'Actif'),
            ('total_out', 'Passif'),
            ('closing', 'Solde de fin'),
        ):
            valeur = bilan[cle]['amounts'].get(code) or ZERO
            lignes.append((f"{code} · {libelle}", format_number(valeur, d)))
    return lignes


def _soldes_convertis(by_currency, devises, taux, principale) -> list:
    """
    L'ouverture et la clôture en devise principale, au taux DU JOUR : ce que
    valent aujourd'hui les liasses du tiroir. Seulement dès deux devises.
    """
    if len(devises) < 2:
        return []
    d = currency_decimals(principale)
    lignes = []
    for cle, libelle in (('opening_balance', 'Ouverture'), ('closing_balance', 'Clôture')):
        valeur = convertir(_soldes(by_currency, cle), taux)
        lignes.append((
            f"{libelle} convertie ({principale}, taux du jour)",
            '-' if valeur is None else format_number(valeur, d),
        ))
    return lignes


def _colonne_convertie(devises, principale, cle, intitule, largeur) -> list:
    """La colonne convertie d'un tableau, dès deux devises."""
    if len(devises) < 2:
        return []
    return [ReportColumn(cle, f'{intitule} ({principale})', largeur, KIND_MONEY,
                         currency=principale)]


def _soldes(by_currency, cle) -> dict:
    return {r['currency']: r[cle] for r in by_currency}


def _rang_de_solde(cle_libelle, libelle, montants, devises, style, *, colonne='balance'):
    """Une ligne de report ou de clôture : le solde dans la colonne de chaque devise."""
    rang = {cle_libelle: libelle, 'style': style}
    for d in devises:
        rang[f'{colonne}:{d}'] = montants.get(d, ZERO)
    return rang


def _rang_de_totaux(cle_libelle, by_currency, devises):
    rang = {cle_libelle: 'Total', 'style': STYLE_TOTAL}
    totaux = {r['currency']: r for r in by_currency}
    for d in devises:
        rang[f'in:{d}'] = totaux.get(d, {}).get('total_in', ZERO)
        rang[f'out:{d}'] = totaux.get(d, {}).get('total_out', ZERO)
    return rang


def _largeurs_du_journal(nombre_de_devises):
    """
    Heure, type, description, et la largeur d'une colonne d'argent.

    Mesuré : un montant comme « 1 234 567,89 » demande environ 18 mm à 7,5 pt.
    La description cède à mesure que les devises s'ajoutent ; jusqu'à trois
    devises (neuf colonnes, plus le net converti), aucune colonne d'argent ne
    passe sous 18 mm une fois le tableau ramené à la largeur de la page.
    Au-delà, une cellule se replie sur deux lignes : c'est accepté, rien n'est
    rogné.
    """
    surplus = max(0, nombre_de_devises - 2)
    return 14, max(22, 28 - 3 * surplus), max(30, 46 - 8 * surplus), 22


def build_daily_cash_report(
    organization, *, libelle, movements, devises, by_currency, currency, taux,
) -> ReportSpec:
    """
    Le journal du jour, mouvement par mouvement, sur la JOURNÉE ENTIÈRE.

    `movements` arrive dans l'ordre chronologique, chacun portant son
    `running_balance` (`soldes.soldes_courants`) : le solde de SA devise après
    lui. Il remplace le `balance_after` stocké, qui ment après une vente faite
    hors ligne, une annulation, ou pour un rôle borné.
    """
    heure, type_, description, montant = _largeurs_du_journal(len(devises))
    columns = [
        ReportColumn('time', 'Heure', heure, KIND_TEXT),
        ReportColumn('type', 'Type', type_, KIND_TEXT),
        ReportColumn('description', 'Description', description, KIND_TEXT),
        *colonnes_par_devise(
            devises, [('in', 'Entrée'), ('out', 'Sortie'), ('balance', 'Solde')], montant,
        ),
        *_colonne_convertie(devises, currency, 'net_conv', 'Net converti', montant),
    ]
    rows = [_rang_de_solde(
        'description', 'Report à nouveau', _soldes(by_currency, 'opening_balance'),
        devises, STYLE_TOTAL,
    )]
    net_converti = Decimal('0')
    for m in movements:
        # Le mouvement en devise principale, au taux FIGÉ sur lui.
        converti = m.amount * m.exchange_rate * (1 if m.direction == 'in' else -1)
        net_converti += converti
        rows.append({
            'time': heure_locale(m.movement_date).strftime('%H:%M') if m.movement_date else '',
            'type': m.get_movement_type_display(),
            'description': m.description or m.reference or '-',
            # Seules les colonnes de SA devise sont remplies : les autres
            # restent vides, pas à zéro - ce mouvement ne les concerne pas.
            f'in:{m.currency}': m.amount if m.direction == 'in' else None,
            f'out:{m.currency}': m.amount if m.direction == 'out' else None,
            f'balance:{m.currency}': getattr(m, 'running_balance', None),
            'net_conv': converti,
        })
    total = _rang_de_totaux('description', by_currency, devises)
    total['net_conv'] = net_converti
    rows.append(total)
    rows.append(_rang_de_solde(
        'description', 'Solde de clôture', _soldes(by_currency, 'closing_balance'),
        devises, STYLE_GRAND_TOTAL,
    ))
    return _spec(
        organization, SCOPE_TITLES['daily'], libelle, columns, rows, by_currency,
        currency, paysage=True,
        releves_en_plus=_soldes_convertis(by_currency, devises, taux, currency),
    )


def build_period_cash_report(
    organization, *, scope, libelle, periodes, devises, by_currency, currency,
    nets_convertis, taux,
) -> ReportSpec:
    """
    Le cumul par jour (mensuel, personnalisé) ou par mois (annuel).

    `periodes` vient de `soldes.periodes`, la MÊME liste que l'écran reçoit :
    chaque devise sur chaque période, son solde reporté. `nets_convertis`
    porte le net de chaque période en devise principale, au taux figé.
    """
    columns = [
        ReportColumn('period', 'Période', 30, KIND_TEXT),
        *colonnes_par_devise(
            devises, [('in', 'Entrées'), ('out', 'Sorties'), ('balance', 'Solde')], 24,
        ),
        *_colonne_convertie(devises, currency, 'net_conv', 'Net converti', 24),
    ]
    rows = [_rang_de_solde(
        'period', 'Report à nouveau', _soldes(by_currency, 'opening_balance'),
        devises, STYLE_TOTAL,
    )]
    for p in periodes:
        rang = {'period': p['label'], 'net_conv': nets_convertis.get(p['key'])}
        for d in devises:
            cellule = p['by_currency'].get(d) or {}
            entree = Decimal(cellule.get('total_in') or '0')
            sortie = Decimal(cellule.get('total_out') or '0')
            # Une devise immobile ce jour-là garde son solde, sans montant.
            rang[f'in:{d}'] = entree or None
            rang[f'out:{d}'] = sortie or None
            rang[f'balance:{d}'] = Decimal(cellule['balance']) if cellule else None
        rows.append(rang)
    total = _rang_de_totaux('period', by_currency, devises)
    total['net_conv'] = sum(nets_convertis.values(), Decimal('0'))
    rows.append(total)
    rows.append(_rang_de_solde(
        'period', 'Solde de clôture', _soldes(by_currency, 'closing_balance'),
        devises, STYLE_GRAND_TOTAL,
    ))
    return _spec(
        organization, SCOPE_TITLES[scope], libelle, columns, rows, by_currency,
        currency, paysage=True,
        releves_en_plus=_soldes_convertis(by_currency, devises, taux, currency),
    )


def build_bilan_cash_report(
    organization, *, scope, vue, bilan, by_currency, currency,
) -> ReportSpec:
    """
    L'Actif, le Passif ou la Synthèse : un motif par ligne, son nombre de
    mouvements, une colonne par devise, et le total converti dès deux devises.

    Les lignes sont celles de `bilan.lignes_de_vue`, les MÊMES que la fenêtre
    « Bilan de caisse » reçoit dans `vues`, DANS LE MÊME TRI : le document ne
    peut pas dire autre chose qu'elle.
    """
    from apps.cashbook.bilan import STYLE_LIGNE, lignes_de_vue

    devises = bilan['currencies']
    principale = bilan['converted_currency']
    columns = [
        ReportColumn('label', 'Motif', 64, KIND_TEXT),
        ReportColumn('count', 'Nombre', 16, KIND_NUMBER),
    ] + [
        ReportColumn(f'montant:{d}', d, 28, KIND_MONEY, currency=d) for d in devises
    ]
    if bilan['show_converted']:
        columns.append(ReportColumn(
            'converted', f'Total converti ({principale})', 32, KIND_MONEY, currency=principale,
        ))
    rows = []
    for rang in lignes_de_vue(bilan, vue):
        ligne = {'label': rang['label'], 'count': rang['count']}
        if rang['style'] != STYLE_LIGNE:
            ligne['style'] = rang['style']
        for d in devises:
            ligne[f'montant:{d}'] = (rang['amounts'] or {}).get(d)
        if bilan['show_converted']:
            ligne['converted'] = rang['converted']
        rows.append(ligne)
    filtres = [('Période', bilan['label']), ('Tri', bilan['tri_label'])]
    if bilan['show_converted']:
        filtres.append((
            'Conversion',
            f"en {principale} : flux au taux de chaque mouvement, soldes au taux du jour",
        ))
    return _spec(
        organization, VUE_TITLES[vue], bilan['label'], columns, rows, by_currency,
        currency, paysage=len(columns) > 5, filtres=filtres,
        synthese=_synthese_du_bilan(bilan),
    )


def _spec(organization, titre, libelle, columns, rows, by_currency, currency, *,
          paysage, filtres=None, releves_en_plus=(), synthese=None):
    """Assemble le document, dans les termes des écrans."""
    return ReportSpec(
        title=titre,
        organization=organization,
        columns=columns,
        rows=rows,
        subtitle=libelle,
        filters_applied=filtres or [('Période', libelle)],
        summary=tuple(
            synthese if synthese is not None else _synthese_par_devise(by_currency)
        ) + tuple(releves_en_plus),
        currency=currency,
        # Les intertitres, le report, les totaux et la clôture sont posés par
        # le constructeur : en relief, hors de tout cumul de colonne.
        style_field='style',
        grand_total=False,
        landscape_mode=paysage,
        signatures=('Caissier', 'Responsable'),
        empty_message='Aucun mouvement de caisse sur cette période.',
    )
