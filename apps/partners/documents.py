"""
Les exports du parrainage : commissions, versements et relevé mensuel, aux trois
formats du socle.

⚠ L'ÉMETTEUR EST LA PLATEFORME (`IDENTITE_PLATEFORME`), jamais un établissement.
⚠ UN MONTANT S'ÉCRIT DANS SA DEVISE, et aucun total ne mêle deux devises : la
  synthèse ventile, et plusieurs devises retirent les totaux de colonne.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.utils import timezone

from apps.core.exports import (
    KIND_DATE, KIND_MONEY, KIND_TEXT, ReportColumn, ReportSpec, currency_decimals, format_number,
)
from apps.core.report_params import month_label
from apps.platform_admin.exports import IDENTITE_PLATEFORME, filtres_de_la_requete

from .lectures import origine_de
from .models import CommissionLine

GENRES = dict(CommissionLine.Kind.choices)
SOURCES = dict(CommissionLine.Origin.choices)


def _detail_de_ligne(ligne) -> str:
    """L'établissement d'un abonnement, ou « Matériel · VM-… · acheteur »."""
    origine = origine_de(ligne)
    if origine['sale'] is None:
        return origine['label']
    return f"Matériel · {origine['reference']} · {origine['label']}"


def _synthese(rows, champ):
    totaux = defaultdict(Decimal)
    for r in rows:
        if r.get(champ) is not None:
            totaux[r['currency']] += r[champ]
    return [
        (f'Total {devise}', format_number(totaux[devise], currency_decimals(devise)))
        for devise in sorted(totaux)
    ]


def _spec(*, title, columns, rows, champ, filters, tete, vide):
    devises = {r['currency'] for r in rows}
    return ReportSpec(
        title=title,
        organization=IDENTITE_PLATEFORME,
        columns=columns,
        rows=rows,
        subtitle=(
            f"ATTENTION : plusieurs devises ({', '.join(sorted(devises))}), les totaux ne sont pas convertis"
            if len(devises) > 1 else ''
        ),
        filters_applied=filters,
        summary=tuple(tete + _synthese(rows, champ)),
        group_totals=(champ,) if len(devises) <= 1 else (),
        currency_field='currency' if len(devises) > 1 else None,
        currency=next(iter(devises)) if len(devises) == 1 else 'USD',
        landscape_mode=True,
        empty_message=vide,
    )


def _filtres(request, **en_plus):
    return filtres_de_la_requete(request, {
        'month': ('Mois', str),
        'currency': ('Devise', str),
        **en_plus,
    })


def _ligne_commission(l) -> dict:
    origine = origine_de(l)
    return {
        'month': l.month,
        'kind': GENRES.get(l.kind, l.kind),
        'creditor': str(l.creditor_partner or l.creditor_agent),
        'debtor': str(l.debtor_partner) if l.debtor_partner_id else 'Vente Facile',
        'source': SOURCES.get(l.origin, l.origin),
        # La boutique rattachée d'un abonnement, ou l'acheteur d'un appareil.
        'organization': origine['label'],
        # La référence du paiement, ou le numéro de la vente.
        'reference': origine['reference'],
        'currency': l.currency,
        'payment_amount': l.payment_amount,
        'rate': f'{l.rate} %',
        'amount': l.amount,
    }


def commissions(request, queryset):
    rows = [_ligne_commission(l) for l in queryset]
    return _spec(
        title='Commissions de parrainage',
        columns=[
            ReportColumn(key='month', header='Mois', kind=KIND_DATE, width=20),
            ReportColumn(key='kind', header='Genre', width=22),
            ReportColumn(key='source', header='Source', width=16),
            ReportColumn(key='creditor', header='Créancier', width=36),
            ReportColumn(key='debtor', header='Débiteur', width=30),
            ReportColumn(key='organization', header='Établissement ou acheteur', width=38),
            ReportColumn(key='reference', header='Paiement', width=32),
            ReportColumn(key='currency', header='Devise', width=14),
            ReportColumn(key='payment_amount', header='Payé', kind=KIND_MONEY, width=22),
            ReportColumn(key='rate', header='Taux', kind=KIND_TEXT, width=14),
            ReportColumn(key='amount', header='Commission', kind=KIND_MONEY, width=24),
        ],
        # ⚠ La source et la nature de la ligne filtrent l'écran : le document les nomme,
        # sinon un export filtré sur le matériel se lirait comme toutes les commissions.
        rows=rows, champ='amount',
        filters=_filtres(
            request,
            origin=('Source', lambda v: SOURCES.get(v, v)),
            kind=('Nature', lambda v: GENRES.get(v, v)),
        ),
        tete=[('Lignes', str(len(rows)))],
        vide='Aucune commission ne correspond aux critères retenus.',
    )


def versements(request, queryset):
    rows = [
        {
            'paid_on': v.paid_on,
            'creditor': str(v.creditor_partner or v.creditor_agent),
            'debtor': str(v.debtor_partner) if v.debtor_partner_id else 'Vente Facile',
            'reference': v.reference or '',
            'status': 'Annulé' if v.cancelled_at else ('Pour le compte' if v.on_behalf else 'Versé'),
            'currency': v.currency,
            'amount': v.amount,
            # ⚠ Un versement annulé n'entre pas dans le total.
            'verse': None if v.cancelled_at else v.amount,
        }
        for v in queryset
    ]
    return _spec(
        title='Versements du parrainage',
        columns=[
            ReportColumn(key='paid_on', header='Date', kind=KIND_DATE, width=20),
            ReportColumn(key='creditor', header='Bénéficiaire', width=38),
            ReportColumn(key='debtor', header='Payé par', width=32),
            ReportColumn(key='reference', header='Référence', width=30),
            ReportColumn(key='status', header='État', width=22),
            ReportColumn(key='currency', header='Devise', width=14),
            ReportColumn(key='amount', header='Montant', kind=KIND_MONEY, width=24),
        ],
        rows=rows, champ='verse', filters=_filtres(request),
        tete=[('Versements', str(len(rows)))],
        vide='Aucun versement ne correspond aux critères retenus.',
    )


#: Les lignes de la synthèse d'un relevé, dans l'ordre où le mois se lit.
LIGNES_DU_RELEVE = (
    ('opening', 'Report du mois précédent'),
    ('commissions', 'Commissions du mois'),
    ('catch_up', 'Rattrapages'),
    ('reversals', 'Corrections'),
    ('payouts', 'Versements reçus'),
    ('closing', 'Reste dû en fin de mois'),
)


def releve(*, titulaire: str, mois: date, releves, lignes, versements, annules, voit_l_assiette: bool) -> ReportSpec:
    """Le relevé d'un mois CLOS, tel que la plateforme l'a photographié.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LA SYNTHÈSE VIENT DU RELEVÉ, LES LIGNES LE DÉTAILLENT.                    │
    │                                                                          │
    │ Les chiffres de tête sont ceux de `MonthlyStatement`, jamais réécrits :  │
    │ le document dit la même chose aujourd'hui et dans un an. Les lignes      │
    │ suivent EXACTEMENT `versements.chiffres_du_mois` (commissions du mois,    │
    │ versements saisis dans le mois et non annulés dans le mois, versements    │
    │ antérieurs annulés dans le mois) : le sous-total de chaque devise vaut    │
    │ donc le reste dû de fin de mois moins le report.                          │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ ``voit_l_assiette`` à faux (un agent) retire le montant payé et le taux :
    à côté de sa commission, ils lui donneraient le taux de son partenaire.
    """
    rows = []
    for l in lignes:
        ligne = {
            '_jour': timezone.localtime(l.created_at).date(),
            'mouvement': GENRES.get(l.kind, l.kind),
            'detail': _detail_de_ligne(l),
            'currency': l.currency,
            'amount': l.amount,
        }
        if voit_l_assiette:
            ligne['payment_amount'] = l.payment_amount
            ligne['rate'] = f'{l.rate} %'
        rows.append(ligne)
    for v in versements:
        rows.append({
            '_jour': v.paid_on,
            'mouvement': 'Versement reçu' + (' (pour le compte)' if v.on_behalf else ''),
            'detail': v.reference or '',
            'currency': v.currency,
            # Un versement RÉDUIT ce qui reste dû : il s'écrit en négatif.
            'amount': -v.amount,
        })
    for v in annules:
        rows.append({
            '_jour': timezone.localtime(v.cancelled_at).date(),
            'mouvement': 'Versement annulé',
            'detail': v.reference or '',
            'currency': v.currency,
            'amount': v.amount,
        })
    # Groupé par devise, puis dans l'ordre des jours : `_grouped` exige un tri
    # par la clé de groupe, sans quoi un groupe se rouvrirait.
    rows.sort(key=lambda r: (r['currency'], r['_jour']))
    for r in rows:
        r['day'] = r.pop('_jour')

    synthese = []
    for rel in sorted(releves, key=lambda r: r.currency):
        decimales = currency_decimals(rel.currency)
        for champ, libelle in LIGNES_DU_RELEVE:
            synthese.append((f'{libelle} ({rel.currency})', format_number(getattr(rel, champ), decimales)))

    colonnes = [
        ReportColumn(key='day', header='Date', kind=KIND_DATE, width=20),
        ReportColumn(key='mouvement', header='Mouvement', width=30),
        ReportColumn(key='detail', header='Boutique ou référence', width=44),
        ReportColumn(key='currency', header='Devise', width=14),
    ]
    if voit_l_assiette:
        colonnes += [
            ReportColumn(key='payment_amount', header='Payé', kind=KIND_MONEY, width=22),
            ReportColumn(key='rate', header='Taux', kind=KIND_TEXT, width=14),
        ]
    colonnes.append(ReportColumn(key='amount', header='Montant', kind=KIND_MONEY, width=24))

    devises = sorted({r.currency for r in releves})
    libelle = month_label(mois.isoformat())
    return ReportSpec(
        title=f'Relevé de parrainage, {libelle}',
        organization=IDENTITE_PLATEFORME,
        columns=colonnes,
        rows=rows,
        subtitle=titulaire,
        filters_applied=(('Bénéficiaire', titulaire), ('Mois', libelle)),
        summary=tuple(synthese),
        group_by='currency',
        group_label='Devise',
        group_totals=('amount',),
        # Sous-totaux par devise, aucun total général : il additionnerait des monnaies.
        grand_total=False,
        currency_field='currency',
        currency=devises[0] if devises else 'USD',
        landscape_mode=voit_l_assiette,
        empty_message="Aucun mouvement ce mois-ci : le reste dû est celui du mois précédent.",
    )
