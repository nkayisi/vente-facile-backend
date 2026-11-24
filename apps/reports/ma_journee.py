"""
« Ma journée » côté serveur : la PORTÉE, les CHIFFRES et le DOCUMENT.

┌──────────────────────────────────────────────────────────────────────────────┐
│ PAR DÉFAUT, CHACUN VOIT SA PROPRE JOURNÉE, PROPRIÉTAIRE COMPRIS.             │
│                                                                              │
│ C'est ce qui distingue cet écran des listes, où le gérant voit d'emblée tout │
│ son entrepôt. Ici la question est « qu'ai-je fait aujourd'hui ? », et les    │
│ filtres ÉLARGISSENT :                                                        │
│                                                                              │
│   rien choisi            -> moi                                              │
│   un entrepôt            -> TOUTE la journée de cet entrepôt                 │
│   « Tous les entrepôts » -> tout ce que je peux lire                         │
│   une personne           -> sa journée (dans l'entrepôt choisi, s'il y en a) │
│   « Toute l'équipe »     -> toute l'équipe de mes entrepôts                  │
│                                                                              │
│ La même règle vit dans `@vente-facile/core` (`journee.ts`), que les deux     │
│ clients appliquent pour savoir QUOI proposer. Le serveur, lui, ne propose    │
│ rien : il TRADUIT les paramètres reçus et refuse ce qui n'est pas recevable. │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ LE CAISSIER N'A AUCUN FILTRE, QUELLES QUE SOIENT SES CASES (décision du
2026-11-22). Tout paramètre qui n'est pas lui-même rend 400
`journee_personnelle` : ses cases « Voir tout » et « Consulter tous »
continuent de valoir sur les autres écrans, pas sur celui-ci.

⚠ AUCUNE SECONDE RÈGLE DE VISIBILITÉ. La portée se traduit en FILTRE VOLONTAIRE
(le mémo `_reports_perimetre_voulu` de `StatisticsViewSet`), et ce sont les
`_scope_*` existants qui appliquent le périmètre du rôle : la journée ne peut
pas montrer ce que les rapports refusent.

Définitions, identiques sur le terminal (qui calcule sa journée hors ligne) :

- **Ventes** : du jour (`sale_date`, l'heure de l'ACTE), ni brouillon ni
  annulées, crédit COMPRIS ; « dont à crédit » est le reste dû. Total converti
  au taux figé de chaque vente.
- **Encaissé** : règlements `completed` du jour (`paid_at`), auteur
  `received_by` (repli sur le vendeur pour une ligne ancienne sans auteur),
  hors cagnotte et avance - ni l'une ni l'autre n'est de l'argent entré.
- **Dépenses** : du jour (`expense_date`), ni rejetées ni annulées.
- **Caisse** : mouvements non annulés du jour, entrées / sorties / net.
- **Mouvements de stock** : du jour, hors ventes et retours clients, qui
  doublonneraient la liste des ventes.
"""
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from django.db.models import Count, Q
from django.db.models.functions import TruncHour
from django.utils import timezone
from rest_framework.exceptions import ErrorDetail, ValidationError

from apps.cashbook.models import CashMovement, Expense
from apps.cashbook.services import primary_sum
from apps.core.clock import heure_locale
from apps.core.exports import (
    KIND_MEASURE,
    KIND_TEXT,
    ReportColumn,
    ReportSpec,
    currency_decimals,
    format_number,
)
from apps.core.report_params import format_day
from apps.core.warehouse_scope import (
    LECTURE,
    assert_user_allowed_for_membership,
    borner_visibilite,
    etendue_de_la_requete,
    exiger_entrepot_lisible,
    permissions_effectives,
)
from apps.inventory.models import StockMovement, Warehouse
from apps.inventory.packaging import PackagingService
from apps.organizations.models import OrganizationMembership
from apps.sales.models import Payment, PaymentMethod, Sale
from apps.settings.services import CurrencyService

ZERO = Decimal('0')

#: Le refus du caissier. Un seul littéral : la vue et les tests le partagent.
JOURNEE_PERSONNELLE = (
    "Ma journée d'un caissier ne montre que ses propres opérations : "
    "elle ne se filtre pas."
)

#: Ni la cagnotte ni l'avance ne sont de l'argent entré ce jour-là.
MOYENS_HORS_ENCAISSE = (
    PaymentMethod.MethodType.LOYALTY,
    PaymentMethod.MethodType.ADVANCE,
)

#: Ces mouvements doublonneraient la liste des ventes du jour.
MOUVEMENTS_DES_VENTES = (
    StockMovement.MovementType.SALE,
    StockMovement.MovementType.RETURN_IN,
)

#: Ce que la réponse liste au plus. Au-delà, `truncated` le dit.
LIGNES_VENTES_MAX = 500
LIGNES_STOCK_MAX = 50

_VRAI = frozenset({'1', 'true', 'oui', 'yes', 'on'})


def _drapeau(valeur) -> bool:
    return str(valeur or '').strip().lower() in _VRAI


def _sou(montant) -> Decimal:
    """Un montant converti est le produit d'une somme par un taux à douze décimales."""
    return (montant or ZERO).quantize(Decimal('0.01'))


# ─── La portée ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PorteeJournee:
    """Ce que la journée regarde : QUI (auteur) et OÙ (entrepôt)."""

    #: `moi`, `equipe` ou `membre` : les trois formes de `core/journee.ts`.
    kind: str
    #: L'auteur retenu ; `None` = tous les auteurs du périmètre.
    utilisateur: Optional[str]
    #: Un entrepôt précis, ou `None`.
    entrepot: Optional[str]
    #: « Tous les entrepôts » (propriétaire, case « Consulter tous »).
    tous_les_entrepots: bool
    #: Ce qu'on lit sous le titre et en tête du rapport.
    libelle: str

    def en_json(self) -> dict:
        return {
            'kind': self.kind,
            'label': self.libelle,
            'user': self.utilisateur,
            'warehouse': self.entrepot,
            'all_warehouses': self.tous_les_entrepots,
        }


def _lit_tous_les_entrepots(membership) -> bool:
    return (
        membership.role == OrganizationMembership.Role.OWNER
        or bool(getattr(membership, 'consult_all_warehouses', False))
    )


def _identifiant(valeur, champ: str) -> str:
    try:
        return str(valeur if isinstance(valeur, UUID) else UUID(str(valeur)))
    except (TypeError, ValueError):
        raise ValidationError({champ: 'Identifiant illisible.'})


def _nom_entrepot(org, wid) -> str:
    nom = (
        Warehouse.objects.filter(id=wid, organization=org)
        .values_list('name', flat=True).first()
    )
    return nom or 'Entrepôt'


def _nom_membre(cible) -> str:
    user = cible.user
    return (f"{user.first_name} {user.last_name}".strip() or user.email)


def portee_de_la_requete(request, membership) -> PorteeJournee:
    """
    Les paramètres reçus traduits en portée, après en avoir refusé ce qui n'est
    pas recevable. Lève `ValidationError` (400) : JAMAIS un ensemble vide.
    """
    params = request.query_params
    moi = str(membership.user_id)
    wid = (params.get('warehouse') or '').strip() or None
    uid = (params.get('user') or '').strip() or None
    tous_e = _drapeau(params.get('all_warehouses'))
    tous_u = _drapeau(params.get('all_users'))
    if uid:
        uid = _identifiant(uid, 'user')

    if membership.role == OrganizationMembership.Role.CASHIER:
        if wid or tous_e or tous_u or (uid and uid != moi):
            raise ValidationError({'user': ErrorDetail(
                JOURNEE_PERSONNELLE, code='journee_personnelle',
            )})
        return PorteeJournee('moi', moi, None, False, 'Mes opérations')

    org = membership.organization
    if wid:
        wid = _identifiant(wid, 'warehouse')
        exiger_entrepot_lisible(membership, wid)
        # Un entrepôt précis l'emporte sur « Tous les entrepôts ».
        tous_e = False
    elif tous_e and not _lit_tous_les_entrepots(membership):
        raise ValidationError({'warehouse': ErrorDetail(
            'Vous ne consultez que vos entrepôts.', code='consultation_seule',
        )})

    nom_lieu = (
        _nom_entrepot(org, wid) if wid
        else ('Tous les entrepôts' if tous_e else None)
    )

    if uid:
        if uid == moi:
            qui = 'Mes opérations'
        else:
            cible = OrganizationMembership.objects.filter(
                organization=org, user_id=uid, is_active=True,
            ).select_related('user').first()
            # Un membre introuvable est REFUSÉ ici, là où le filtre des listes le
            # tolère : une journée vide se lirait « il n'a rien fait ».
            if cible is None:
                raise ValidationError({'user': 'Utilisateur inconnu.'})
            assert_user_allowed_for_membership(membership, uid)
            qui = _nom_membre(cible)
        libelle = f'{qui} · {nom_lieu}' if nom_lieu else qui
        return PorteeJournee('membre', uid, wid, tous_e, libelle)

    if wid or tous_e or tous_u:
        if tous_e or (not wid and membership.role == OrganizationMembership.Role.OWNER):
            libelle = "Tout l'établissement"
        elif wid:
            libelle = f"{nom_lieu} · toute l'équipe"
        else:
            libelle = "Toute l'équipe de mes entrepôts"
        return PorteeJournee('equipe', None, wid, tous_e, libelle)

    return PorteeJournee('moi', moi, None, False, 'Mes opérations')


def poser_la_portee(request, portee: PorteeJournee) -> None:
    """
    La portée devient le FILTRE VOLONTAIRE des rapports.

    On pose le MÉMO de `StatisticsViewSet._perimetre_voulu` plutôt que d'ajouter
    un mécanisme : le périmètre du RÔLE, lui, reste appliqué avant le voulu dans
    chaque `_scope_*`.
    """
    request._reports_perimetre_voulu = (portee.entrepot, portee.utilisateur)


# ─── Les chiffres ─────────────────────────────────────────────────────────────

def paiements_encaisses(request, membership, qs, *, entrepot, auteur):
    """
    Les règlements ENCAISSÉS, bornés au périmètre de lecture, par leur RECEVEUR.

    ⚠ L'AUTEUR D'UN ENCAISSEMENT EST CELUI QUI A REÇU L'ARGENT, pas le vendeur.
    Un caissier qui encaisse la dette d'une vente faite par un collègue a ces
    billets dans SON tiroir : les compter au vendeur fausserait les deux
    journées. Une ligne ancienne sans receveur retombe sur le vendeur.

    Le périmètre du rôle passe par l'ENTREPÔT de la vente seulement : l'auteur
    est décidé ici, et un caissier n'arrive jamais sans être lui-même l'auteur
    (`portee_de_la_requete` l'impose).
    """
    qs = borner_visibilite(
        qs, membership, nature=LECTURE, etendue=etendue_de_la_requete(request),
        warehouse_field='sale__warehouse_id', author_field=None,
        include_null_warehouse=True,
    )
    if entrepot:
        qs = qs.filter(sale__warehouse_id=entrepot)
    if auteur:
        qs = qs.filter(
            Q(received_by_id=auteur)
            | Q(received_by__isnull=True, sale__sold_by_id=auteur)
        )
    return qs


def ventes_du_jour(viewset, request, org, jour):
    """Les ventes de la journée, dans la portée : ni brouillon ni annulées."""
    return viewset._scope_sales(
        Sale.objects.filter(organization=org, sale_date__date=jour)
        .exclude(status__in=[Sale.Status.DRAFT, Sale.Status.CANCELLED]),
        request,
    )


def mouvements_du_jour(viewset, request, org, jour):
    """Les mouvements de stock de la journée, hors ventes et retours clients."""
    return viewset._scope_stock_movements(
        StockMovement.objects.filter(organization=org, created_at__date=jour)
        .exclude(movement_type__in=MOUVEMENTS_DES_VENTES),
        request,
    ).select_related(
        'product', 'product__unit', 'product__packaging_unit',
        'warehouse', 'created_by',
    )


def ligne_de_mouvement(m, libelles) -> dict:
    """Un mouvement de stock, lisible, tel que l'écran et le document le montrent."""
    return {
        'id': str(m.id),
        'time': heure_locale(m.created_at).strftime('%H:%M'),
        'product': m.product.name if m.product_id else '',
        'type': m.movement_type,
        'label': libelles.get(m.movement_type, m.movement_type),
        'quantity': PackagingService.format_movement_quantity(m),
        'direction': 'in' if (m.quantity or ZERO) >= 0 else 'out',
        'warehouse': m.warehouse.name if m.warehouse_id else None,
        'author': (
            (m.created_by.full_name or m.created_by.email)
            if m.created_by_id else None
        ),
    }


def _seaux_horaires(ventes, jour) -> list:
    """
    Les ventes heure par heure, seaux VIDES compris, de la première heure
    d'activité à l'heure courante - et aucun au-delà : un écran ouvert à 9 h ne
    dessine pas quinze heures à venir, qui se liraient comme un effondrement.
    """
    lignes = (
        ventes.annotate(h=TruncHour('sale_date'))
        .values('h')
        .annotate(count=Count('id'), total=primary_sum('total'))
        .order_by('h')
    )
    par_heure = {}
    for ligne in lignes:
        if ligne['h'] is None:
            continue
        heure = timezone.localtime(ligne['h']).hour
        cumul = par_heure.setdefault(heure, [0, ZERO])
        cumul[0] += ligne['count']
        cumul[1] += ligne['total'] or ZERO
    if not par_heure:
        return []
    derniere = max(par_heure)
    if jour == timezone.localdate():
        derniere = max(derniere, timezone.localtime().hour)
    return [
        {
            'hour': f'{h:02d}',
            'count': par_heure.get(h, [0, ZERO])[0],
            'total': _sou(par_heure.get(h, [0, ZERO])[1]),
        }
        for h in range(min(par_heure), derniere + 1)
    ]


def donnees_de_la_journee(viewset, request, org, membership, portee, jour=None) -> dict:
    """La journée entière, déjà quantifiée. L'action et le document la lisent."""
    jour = jour or timezone.localdate()
    perms = permissions_effectives(membership)
    voit_ventes = 'sales.view' in perms
    voit_stock = 'stock_movements.view' in perms

    # --- Ventes ---------------------------------------------------------------
    ventes = ventes_du_jour(viewset, request, org, jour)
    agg = ventes.aggregate(
        count=Count('id'),
        total=primary_sum('total'),
        due=primary_sum('amount_due'),
        credit_count=Count('id', filter=Q(amount_due__gt=0)),
    )

    lignes_ventes = None
    ventes_tronquees = False
    if voit_ventes:
        recentes = list(
            ventes.select_related('customer', 'sold_by')
            .order_by('-sale_date')[:LIGNES_VENTES_MAX + 1]
        )
        ventes_tronquees = len(recentes) > LIGNES_VENTES_MAX
        recentes = list(reversed(recentes[:LIGNES_VENTES_MAX]))
        lignes_ventes = [
            {
                'id': str(v.id),
                'reference': v.reference,
                'time': heure_locale(v.sale_date).strftime('%H:%M'),
                'customer': v.customer.name if v.customer_id else None,
                'seller': (
                    (v.sold_by.full_name or v.sold_by.email) if v.sold_by_id else None
                ),
                'status': v.status,
                'currency': v.currency,
                'total': v.total,
                'amount_due': v.amount_due,
            }
            for v in recentes
        ]

    # --- Encaissé -------------------------------------------------------------
    paiements = paiements_encaisses(
        request, membership,
        Payment.objects.filter(
            organization=org, status=Payment.Status.COMPLETED, paid_at__date=jour,
        ).exclude(payment_method__method_type__in=MOYENS_HORS_ENCAISSE),
        entrepot=portee.entrepot, auteur=portee.utilisateur,
    )
    par_moyen = (
        paiements.values('payment_method__name')
        .annotate(
            count=Count('id'),
            total=primary_sum('amount', rate='sale__exchange_rate'),
        )
        .order_by('-total')
    )
    moyens = [
        {
            'method': ligne['payment_method__name'] or 'Autre',
            'count': ligne['count'],
            'total': _sou(ligne['total']),
        }
        for ligne in par_moyen
    ]

    # --- Dépenses -------------------------------------------------------------
    depenses = viewset._scope_expenses(
        Expense.objects.filter(organization=org, expense_date=jour)
        .exclude(status__in=[Expense.Status.REJECTED, Expense.Status.CANCELLED]),
        request,
    )
    dep = depenses.aggregate(
        count=Count('id'),
        total=primary_sum('amount'),
        paid=primary_sum('amount', filter=Q(status=Expense.Status.PAID)),
    )

    # --- Caisse ---------------------------------------------------------------
    caisse = viewset._scope_cash_movements(
        CashMovement.objects.filter(
            organization=org, is_cancelled=False, movement_date__date=jour,
        ),
        request,
    ).aggregate(
        entrees=primary_sum('amount', filter=Q(direction='in')),
        sorties=primary_sum('amount', filter=Q(direction='out')),
        monnaie=primary_sum(
            'amount', filter=Q(movement_type=CashMovement.MovementType.CHANGE),
        ),
    )
    entrees, sorties = caisse['entrees'] or ZERO, caisse['sorties'] or ZERO
    # ┌──────────────────────────────────────────────────────────────────────┐
    # │ UN RÈGLEMENT COMPTE LES BILLETS REMIS, LA MONNAIE SORT DE LA CAISSE. │
    # │                                                                      │
    # │ Vu au navigateur : 25 500 000 FC remis pour une vente de 11 049,2 $   │
    # │ affichaient « Encaissé 11 086,96 $ », plus que la vente, et le        │
    # │ caissier y lit une erreur. Le NET (remis moins monnaie rendue) est ce │
    # │ qui reste au tiroir ; le détail par moyen garde le remis, et la       │
    # │ monnaie s'écrit à part pour que les deux se rapprochent à l'œil.      │
    # └──────────────────────────────────────────────────────────────────────┘
    monnaie = caisse['monnaie'] or ZERO

    # --- Mouvements de stock --------------------------------------------------
    stock = None
    if voit_stock:
        mouvements = mouvements_du_jour(viewset, request, org, jour)
        libelles = dict(StockMovement.MovementType.choices)
        par_type = list(
            mouvements.select_related(None).values('movement_type')
            .annotate(count=Count('id'))
            .order_by('-count', 'movement_type')
        )
        derniers = list(mouvements.order_by('-created_at')[:LIGNES_STOCK_MAX + 1])
        stock = {
            'count': sum(t['count'] for t in par_type),
            'by_type': [
                {
                    'type': t['movement_type'],
                    'label': libelles.get(t['movement_type'], t['movement_type']),
                    'count': t['count'],
                }
                for t in par_type
            ],
            'lines': [
                ligne_de_mouvement(m, libelles)
                for m in derniers[:LIGNES_STOCK_MAX]
            ],
            'truncated': len(derniers) > LIGNES_STOCK_MAX,
        }

    return {
        'date': jour.strftime('%Y-%m-%d'),
        'as_of': timezone.localtime().strftime('%H:%M'),
        'currency': CurrencyService.primary_code(org),
        'scope': portee.en_json(),
        'can_list_sales': voit_ventes,
        'sales': {
            'count': agg['count'],
            'total': _sou(agg['total']),
            'on_credit': _sou(agg['due']),
            'on_credit_count': agg['credit_count'],
            'lines': lignes_ventes,
            'truncated': ventes_tronquees,
        },
        'payments': {
            'count': sum(m['count'] for m in moyens),
            'total': _sou(sum((m['total'] for m in moyens), ZERO)),
            'change': _sou(monnaie),
            'net': _sou(sum((m['total'] for m in moyens), ZERO) - monnaie),
            'by_method': moyens,
        },
        'expenses': {
            'count': dep['count'],
            'total': _sou(dep['total']),
            'paid': _sou(dep['paid']),
        },
        'cash': {
            'cash_in': _sou(entrees),
            'cash_out': _sou(sorties),
            'net': _sou(entrees - sorties),
        },
        'hours': _seaux_horaires(ventes, jour),
        'stock': stock,
    }


# ─── Le document ──────────────────────────────────────────────────────────────

STOCK_COLUMNS = (
    ReportColumn(key='time', header='Heure', kind=KIND_TEXT, width=16),
    ReportColumn(key='product', header='Article', kind=KIND_TEXT, width=60),
    ReportColumn(key='label', header='Type', kind=KIND_TEXT, width=34),
    ReportColumn(key='quantity', header='Quantité', kind=KIND_MEASURE, width=40),
    ReportColumn(key='warehouse', header='Entrepôt', kind=KIND_TEXT, width=36),
    ReportColumn(key='author', header='Par', kind=KIND_TEXT, width=34),
)


def build_day_spec(viewset, request, org, data: dict, portee: PorteeJournee) -> ReportSpec:
    """
    « Rapport de la journée » : la synthèse en tête, puis les ventes du jour
    (ou, pour qui ne lit pas les ventes, ses mouvements de stock).

    ⚠ LA PORTÉE EST ÉCRITE, JAMAIS TUE : un papier voyage seul, et « Mes
    opérations » imprimé au-dessus d'un total n'a pas le même sens que « Tout
    l'établissement ».
    """
    from apps.sales.reports import build_sales_report

    code = data['currency']
    decimales = currency_decimals(code)

    def argent(montant) -> str:
        return format_number(montant or ZERO, decimales)

    jour_lu = format_day(data['date'])
    filtres = [
        ('Journée', jour_lu),
        ('Arrêtée à', data['as_of']),
        ('Portée', portee.libelle),
    ]

    synthese = [
        ('Ventes', str(data['sales']['count'])),
        (f'Facturé ({code})', argent(data['sales']['total'])),
    ]
    if data['sales']['on_credit'] > ZERO:
        synthese.append((f'dont à crédit ({code})', argent(data['sales']['on_credit'])))
    synthese.append((f'Encaissé net ({code})', argent(data['payments']['net'])))
    for moyen in data['payments']['by_method']:
        synthese.append((f"  {moyen['method']}", argent(moyen['total'])))
    if data['payments']['change'] > ZERO:
        synthese.append(('  Monnaie rendue', '-' + argent(data['payments']['change'])))
    synthese += [
        (f"Dépenses ({data['expenses']['count']})", argent(data['expenses']['total'])),
        ('Entrées de caisse', argent(data['cash']['cash_in'])),
        ('Sorties de caisse', argent(data['cash']['cash_out'])),
        ('Solde net de caisse', argent(data['cash']['net'])),
    ]
    if data['stock'] is not None:
        synthese.append(('Mouvements de stock', str(data['stock']['count'])))
        for t in data['stock']['by_type']:
            synthese.append((f"  {t['label']}", str(t['count'])))

    sous_titre = f'Journée du {jour_lu} · arrêtée à {data["as_of"]}'

    if data['can_list_sales']:
        ventes = ventes_du_jour(
            viewset, request, org, date.fromisoformat(data['date']),
        ).annotate(
            _items_count=Count('items'),
        )
        spec = build_sales_report(
            ventes, org, currency=code, filters_applied=filtres,
        )
        # La synthèse par devise du journal des ventes suit la nôtre, sans
        # répéter le nombre de ventes.
        par_devise = [ligne for ligne in spec.summary if ligne[0] != 'Ventes']
        avertissement = spec.subtitle.replace('Journal des ventes', '').strip(' -')
        return replace(
            spec,
            title='Rapport de la journée',
            subtitle=f'{sous_titre} - {avertissement}' if avertissement else sous_titre,
            summary=tuple(synthese + par_devise),
            empty_message="Aucune vente sur cette journée.",
        )

    # Le document porte la journée ENTIÈRE, là où l'écran s'arrête aux cinquante
    # derniers mouvements : c'est lui que l'écran désigne pour la suite.
    libelles = dict(StockMovement.MovementType.choices)
    lignes = [
        ligne_de_mouvement(m, libelles)
        for m in mouvements_du_jour(
            viewset, request, org, date.fromisoformat(data['date']),
        ).order_by('created_at')
    ] if data['stock'] is not None else []
    return ReportSpec(
        title='Rapport de la journée',
        organization=org,
        columns=STOCK_COLUMNS,
        rows=lignes,
        subtitle=sous_titre,
        filters_applied=filtres,
        summary=tuple(synthese),
        currency=code,
        landscape_mode=True,
        signatures=('Établi par', 'Vérifié par'),
        empty_message='Aucun mouvement de stock sur cette journée.',
    )
