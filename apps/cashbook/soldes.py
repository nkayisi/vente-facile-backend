"""
Les soldes de caisse, devise par devise, d'un seul calcul.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN SOLDE EST LA SOMME DES MOUVEMENTS, PAS LE DERNIER « SOLDE APRÈS ».       │
│                                                                              │
│ `CashMovement.balance_after` est écrit à la création, d'après le mouvement   │
│ le plus RÉCENT par date (`services._get_last_balance`). Il ment dans trois   │
│ cas, tous ordinaires :                                                       │
│                                                                              │
│  - un mouvement rejoué depuis le journal d'un terminal porte l'heure du      │
│    GESTE, donc une date antérieure au dernier mouvement enregistré : son     │
│    solde part de ce dernier, et le mouvement suivant repart du dernier par   │
│    date, qui n'est pas lui. Son montant sort de la chaîne pour toujours ;    │
│  - une annulation ne recalcule rien : le montant annulé reste dans tous les  │
│    soldes écrits après lui ;                                                 │
│  - la chaîne est celle de TOUT l'établissement : un gérant ou un caissier    │
│    lisait le tiroir des autres au moment de son dernier mouvement.           │
│                                                                              │
│ Ici, un solde est Σ entrées − Σ sorties, non annulées, dans le périmètre du  │
│ rôle. Le Solde actuel, l'ouverture des rapports et la Synthèse lisent tous   │
│ ce calcul : deux écrans ne peuvent plus annoncer deux soldes pour le même    │
│ tiroir. Le terminal calcule déjà ainsi (`data/caisse.ts::relevesCaisse`).    │
└──────────────────────────────────────────────────────────────────────────────┘

Une caisse tient des liasses distinctes : chaque devise se cumule à part.
La conversion en devise principale (`taux_du_jour`, `convertir`) ne sert qu'à
la colonne « converti » des documents, posée À CÔTÉ des colonnes par devise,
jamais à leur place.
"""
from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.utils import timezone

from apps.core.report_params import format_day, month_label

ZERO = Decimal('0.00')
CENTIME = Decimal('0.01')


def en_chaine(montant) -> str:
    """
    Un montant tel qu'il voyage : une chaîne à deux décimales.

    Les montants neufs des rapports ne passent pas par le `float` du rendu JSON
    de DRF : un tiroir en CDF à sept chiffres y perdrait ses unités.
    """
    return str(Decimal(montant or ZERO).quantize(CENTIME))


def ordre_des_devises(principale, *ensembles) -> list:
    """
    Les devises présentes, la PRINCIPALE en tête, les autres par code.

    La clé est celle de `sales/serializers.py` : l'établissement lit d'abord la
    monnaie dans laquelle il compte.
    """
    devises = set()
    for ensemble in ensembles:
        devises |= {d for d in ensemble if d}
    return sorted(devises, key=lambda d: (d != principale, d))


def _sommes(qs):
    """
    Entrées, sorties et nombre de mouvements, par devise.

    ⚠ `.order_by()` AVANT `values()` : un tri explicite (la fenêtre du jour
    trie par heure) entre dans le GROUP BY et éclaterait une devise en autant
    de lignes que de mouvements.
    """
    return qs.order_by().values('currency').annotate(
        entrees=Sum('amount', filter=Q(direction='in'), default=ZERO),
        sorties=Sum('amount', filter=Q(direction='out'), default=ZERO),
        nombre=Count('id'),
    )


def soldes(qs) -> dict:
    """Le solde de chaque devise sur tout le jeu reçu : Σ entrées − Σ sorties."""
    return {r['currency']: r['entrees'] - r['sorties'] for r in _sommes(qs)}


def debut_du_jour(jour: date) -> datetime:
    """
    Minuit, heure du marchand, du jour donné : la borne d'une journée civile.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UNE BORNE DE DATE S'ÉCRIT EN INSTANTS, JAMAIS PAR `__date`.             │
    │                                                                          │
    │ `movement_date__date__lt=jour` donne le bon résultat, mais PostgreSQL    │
    │ calcule `(movement_date AT TIME ZONE 'Africa/Kinshasa')::date` sur       │
    │ CHAQUE ligne : l'index `(organization, movement_date)` ne peut pas       │
    │ servir, et le solde d'ouverture relit tout l'historique ligne à ligne.  │
    │ Mesuré sur le plan d'exécution. Comparer à minuit local donne le même    │
    │ résultat, et l'index sert.                                               │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    zone = timezone.get_current_timezone()
    return timezone.make_aware(datetime.combine(jour, time.min), zone)


def dans_les_jours(debut: date | None = None, fin: date | None = None) -> Q:
    """
    Les mouvements du `debut` au `fin` INCLUS, en journées du marchand.

    Un intervalle semi-ouvert [minuit du début, minuit du lendemain de la fin) :
    le dernier instant de la journée y est, et rien du lendemain.
    """
    condition = Q()
    if debut is not None:
        condition &= Q(movement_date__gte=debut_du_jour(debut))
    if fin is not None:
        condition &= Q(movement_date__lt=debut_du_jour(fin + timedelta(days=1)))
    return condition


def soldes_avant(qs, borne: date) -> dict:
    """L'ouverture d'une fenêtre : le solde des mouvements STRICTEMENT antérieurs."""
    return soldes(qs.filter(movement_date__lt=debut_du_jour(borne)))


def totaux_par_devise(qs) -> dict:
    """Entrées, sorties, net et nombre, par devise, sur la fenêtre."""
    return {
        r['currency']: {
            'total_in': r['entrees'],
            'total_out': r['sorties'],
            'net': r['entrees'] - r['sorties'],
            'count': r['nombre'],
        }
        for r in _sommes(qs)
    }


def devises_du_rapport(principale, ouverture: dict, totaux: dict) -> list:
    """
    Les colonnes d'un rapport : une devise qui a un solde ou un mouvement.

    Une devise employée il y a deux ans et revenue à zéro ne garde pas une
    colonne de zéros pour toujours. Sans rien du tout, la principale reste :
    un rapport vide dit quand même dans quelle monnaie il compte.
    """
    actives = [d for d, solde in ouverture.items() if solde != ZERO]
    return ordre_des_devises(principale, actives, totaux) or [principale]


def rapport_par_devise(devises, ouverture: dict, totaux: dict) -> list:
    """Ouverture, entrées, sorties, net et clôture de chaque devise."""
    lignes = []
    for devise in devises:
        depart = ouverture.get(devise, ZERO)
        t = totaux.get(devise) or {}
        entrees = t.get('total_in', ZERO)
        sorties = t.get('total_out', ZERO)
        lignes.append({
            'currency': devise,
            'opening_balance': depart,
            'total_in': entrees,
            'total_out': sorties,
            'net': entrees - sorties,
            'closing_balance': depart + entrees - sorties,
        })
    return lignes


def cle_de_periode(borne, *, par_mois: bool) -> str:
    """
    La clé d'une période : « AAAA-MM » pour un mois, « AAAA-MM-JJ » pour un
    jour. Le détail et le net converti des documents se rejoignent par elle :
    deux formats écrits séparément ne se retrouveraient plus, en silence.
    """
    return borne.strftime('%Y-%m') if par_mois else borne.strftime('%Y-%m-%d')


def periodes(seaux, devises, ouverture: dict, *, par_mois: bool) -> list:
    """
    Le détail par jour (ou par mois), DÉJÀ pivoté : chaque devise sur chaque
    période, zéros compris, son solde reporté d'une période à l'autre.

    Les clients ne font que placer ces cellules : sans cela, chacun devait
    reporter le solde d'une devise sur les jours où elle ne bouge pas, et deux
    écrans avaient deux façons de le faire.

    Seules les périodes qui portent au moins un mouvement sont rendues.
    """
    par_borne = OrderedDict()
    for seau in seaux:
        borne = seau['month'] if par_mois else seau['day']
        if borne is None:
            continue
        cle = cle_de_periode(borne, par_mois=par_mois)
        par_borne.setdefault(cle, {})[seau['currency']] = seau

    solde = {d: ouverture.get(d, ZERO) for d in devises}
    lignes = []
    for cle in sorted(par_borne):
        cellules = {}
        for devise in devises:
            seau = par_borne[cle].get(devise) or {}
            entrees = seau.get('total_in') or ZERO
            sorties = seau.get('total_out') or ZERO
            solde[devise] = solde[devise] + entrees - sorties
            cellules[devise] = {
                'total_in': en_chaine(entrees),
                'total_out': en_chaine(sorties),
                'net': en_chaine(entrees - sorties),
                'balance': en_chaine(solde[devise]),
                'count': seau.get('count') or 0,
            }
        lignes.append({
            'key': cle,
            'label': month_label(cle) if par_mois else format_day(cle),
            'by_currency': cellules,
        })
    return lignes


def soldes_courants(mouvements, ouverture: dict) -> None:
    """
    Pose `running_balance` sur chaque mouvement : le solde de SA devise après lui.

    Les mouvements doivent arriver dans l'ordre chronologique, et TOUS ceux de
    la fenêtre : un solde courant calculé sur une page repartirait de zéro à la
    page suivante. On pagine APRÈS.
    """
    solde = dict(ouverture)
    for m in mouvements:
        depart = solde.get(m.currency, ZERO)
        delta = m.amount if m.direction == 'in' else -m.amount
        solde[m.currency] = depart + delta
        m.running_balance = solde[m.currency]


#: Le produit montant × taux garde ses décimales : on n'arrondit qu'à l'écran.
CHAMP_CONVERTI = DecimalField(max_digits=34, decimal_places=14)


def montant_converti():
    """
    L'expression SQL d'un mouvement en devise principale, AU TAUX FIGÉ.

    `exchange_rate` sur un mouvement vaut « unités de devise principale pour une
    unité de la sienne » (`CashMovement.exchange_rate`) : c'est le taux du jour
    du mouvement, et un flux passé ne se réévalue pas au cours d'aujourd'hui.
    Signée : une sortie compte en négatif.
    """
    from django.db.models import Case, Value, When

    produit = ExpressionWrapper(F('amount') * F('exchange_rate'), output_field=CHAMP_CONVERTI)
    return Case(
        When(direction='in', then=produit),
        default=ExpressionWrapper(Value(-1) * produit, output_field=CHAMP_CONVERTI),
        output_field=CHAMP_CONVERTI,
    )


def taux_du_jour(organization, devises, principale) -> dict:
    """
    Le taux ACTUEL de chaque devise vers la principale : ce que vaut une liasse
    aujourd'hui.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LES SOLDES SE CONVERTISSENT AU TAUX DU JOUR, LES FLUX AU TAUX FIGÉ.     │
    │                                                                          │
    │ Un report à nouveau ou un solde de fin est de l'argent PRÉSENT dans le   │
    │ tiroir : sa valeur en devise principale est celle d'aujourd'hui. Une     │
    │ entrée ou une sortie, elle, s'est faite à un cours : la réévaluer        │
    │ changerait un mois clos à chaque variation du taux. L'écart entre les   │
    │ deux se lit sur sa propre ligne (« Écart de conversion »), jamais caché. │
    └──────────────────────────────────────────────────────────────────────────┘

    Source : `OrganizationCurrency.exchange_rate`, devises désactivées
    comprises (un tiroir peut garder des liasses d'une monnaie qu'on n'accepte
    plus). À défaut, le taux du DERNIER mouvement de cette devise. À défaut
    encore, rien : la cellule convertie reste vide plutôt que fausse.
    """
    from apps.settings.models import OrganizationCurrency

    from .models import CashMovement

    taux = {
        oc.currency.code: oc.exchange_rate
        for oc in OrganizationCurrency.objects.filter(
            organization=organization, currency__code__in=list(devises),
        ).select_related('currency')
    }
    for devise in devises:
        if devise == principale:
            taux[devise] = Decimal('1')
        elif devise not in taux:
            dernier = CashMovement.objects.filter(
                organization=organization, currency=devise,
            ).order_by('-movement_date', '-created_at').values_list(
                'exchange_rate', flat=True,
            ).first()
            taux[devise] = dernier
    return {d: taux.get(d) for d in devises}


def convertir(montants: dict, taux: dict):
    """
    Σ montant × taux, en devise principale ; None si un taux manque pour un
    montant non nul (un total partiel se lirait comme un total complet).
    """
    total = Decimal('0')
    for devise, montant in montants.items():
        if not montant:
            continue
        t = taux.get(devise)
        if t is None:
            return None
        total += Decimal(montant) * Decimal(t)
    return total
