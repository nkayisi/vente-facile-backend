"""
Les versements et les relevés mensuels.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN VERSEMENT SOLDE UNE DETTE ENTRE DEUX PARTIES NOMMÉES, DANS UNE DEVISE.    │
│                                                                              │
│ La plateforme doit au partenaire et à l'agent direct ; le partenaire doit à  │
│ ses agents. Le reste dû se calcule PAR DÉBITEUR : ce que la plateforme a     │
│ versé à un agent ne réduit pas ce que son partenaire lui doit. Un versement  │
│ au-delà du reste dû est refusé (décision du 2026-11-26) : on ne fabrique pas │
│ une avance que personne n'a décidée.                                         │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ PAR DEVISE, JAMAIS SOMMÉ. Un franc et un dollar ne s'additionnent pas, et un
versement en dollars ne solde pas une commission en francs.

⚠ UN MOIS CLOS NE CHANGE JAMAIS. Une commission tombe dans le mois où elle est
ENREGISTRÉE, un versement dans le mois où il est saisi, et l'annulation d'un
versement dans le mois où elle a lieu : la photo d'un mois clos reste juste.
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.core.exports import currency_decimals

from .evaluation import mois_de
from .evenements import signaler
from .journal import Acte, Role, consigner
from .models import MONTANT, CommissionLine, FieldAgent, MonthlyStatement, Partner, PartnerEvent, Payout
from .refus import Refus

ZERO = Decimal('0')


def _filtre_creancier(partenaire, agent):
    return {'creditor_partner': partenaire} if partenaire is not None else {'creditor_agent': agent}


def du_par(*, partenaire=None, agent=None, debiteur=None, devise) -> Decimal:
    """Ce que ``debiteur`` (``None`` = la plateforme) doit encore au créancier, dans une devise."""
    filtre = _filtre_creancier(partenaire, agent)
    gagne = CommissionLine.objects.filter(
        debtor_partner=debiteur, currency=devise, **filtre,
    ).aggregate(t=Sum('amount'))['t'] or ZERO
    verse = Payout.objects.filter(
        debtor_partner=debiteur, currency=devise, cancelled_at__isnull=True, **filtre,
    ).aggregate(t=Sum('amount'))['t'] or ZERO
    return gagne - verse


def debiteur_de(*, partenaire=None, agent=None):
    """Qui doit à ce créancier : la plateforme (``None``), ou le partenaire de l'agent."""
    if agent is not None and agent.partner_id:
        return agent.partner
    return None


#: Le premier montant que la colonne ne porte plus : 14 chiffres dont 2 décimales.
PLAFOND_MONTANT = Decimal(10) ** (MONTANT['max_digits'] - MONTANT['decimal_places'])


def lire_montant(saisie, devise) -> Decimal:
    try:
        montant = Decimal(str(saisie).replace(' ', '').replace(' ', '').replace(',', '.'))
    except (InvalidOperation, ValueError):
        raise Refus('Montant illisible.', 'montant_illisible') from None
    if not montant.is_finite() or montant <= 0:
        raise Refus('Le montant doit être positif.', 'montant_illisible')
    if montant >= PLAFOND_MONTANT:
        # La colonne (`models.MONTANT`) n'en porte pas plus : au-delà, la base
        # refusait l'écriture par une erreur 500 au lieu d'un refus nommé.
        raise Refus('Ce montant est trop grand : vérifiez la saisie.', 'montant_illisible')
    decimales = currency_decimals(devise)
    if montant != montant.quantize(Decimal(1).scaleb(-decimales)):
        raise Refus(_phrase_decimales(devise, decimales), 'montant_illisible')
    return montant


def _phrase_decimales(devise, decimales):
    if decimales == 0:
        return f"Un montant en {devise} n'a pas de décimale."
    if decimales == 1:
        return f'Un montant en {devise} porte au plus une décimale.'
    return f'Un montant en {devise} porte au plus {decimales} décimales.'


def en_devise(montant: Decimal, devise) -> str:
    """Un montant écrit aux décimales de sa devise (12500, et non 12500.00 en CDF)."""
    return str(montant.quantize(Decimal(1).scaleb(-currency_decimals(devise))))


@transaction.atomic
def enregistrer_versement(
    *, partenaire=None, agent=None, montant, devise, paye_le: date, moyen='', reference='',
    note='', par, role, request=None,
):
    """Enregistre un versement à UN créancier ; refuse au-delà du reste dû.

    - l'administration verse au partenaire et à l'agent direct ;
    - le partenaire verse à SES agents ;
    - l'administration verse à l'agent d'un partenaire FERMÉ, pour son compte.
    """
    if (partenaire is None) == (agent is None):
        raise Refus('Désignez un partenaire OU un agent.', 'creancier_invalide')
    devise = (devise or '').upper()
    if not devise:
        raise Refus('Indiquez la devise du versement.', 'devise_requise')
    montant = lire_montant(montant, devise)
    if paye_le > timezone.localdate():
        raise Refus('La date du versement ne peut pas être dans le futur.', 'date_future')

    # Le verrou sur le créancier sérialise deux versements concurrents : sinon
    # chacun lirait le même reste dû et les deux passeraient.
    if partenaire is not None:
        partenaire = Partner.objects.select_for_update().get(pk=partenaire.pk)
    else:
        agent = FieldAgent.objects.select_for_update(of=('self',)).select_related('partner').get(pk=agent.pk)

    debiteur = debiteur_de(partenaire=partenaire, agent=agent)
    pour_le_compte = False
    if role == Role.ADMIN:
        if debiteur is not None:
            if debiteur.closed_at is None:
                raise Refus(
                    "C'est à son partenaire de verser à cet agent : il est encore actif.",
                    'versement_du_partenaire',
                )
            pour_le_compte = True
    elif role == Role.PARTENAIRE:
        partenaire_acteur = getattr(par, 'partner_profile', None)
        if agent is None or debiteur is None or partenaire_acteur is None or debiteur.pk != partenaire_acteur.pk:
            raise Refus('Vous ne versez qu’à vos propres agents.', 'versement_interdit', statut=403)
    else:
        raise Refus('Ce rôle ne verse rien.', 'versement_interdit', statut=403)

    reste = du_par(partenaire=partenaire, agent=agent, debiteur=debiteur, devise=devise)
    if montant > reste:
        raise Refus(
            f'Le reste dû est de {en_devise(reste, devise)} {devise} : un versement ne peut pas le dépasser.',
            'versement_superieur_au_du', reste=en_devise(reste, devise),
        )

    versement = Payout.objects.create(
        creditor_partner=partenaire, creditor_agent=agent, debtor_partner=debiteur,
        amount=montant, currency=devise, paid_on=paye_le, method=moyen or '',
        reference=reference or '', note=note or '', month=mois_de(timezone.now()),
        on_behalf=pour_le_compte, recorded_by=par,
    )
    consigner(
        acteur=par, role=role, action=Acte.VERSEMENT, cible_type='payout', cible=versement,
        apres={
            'creancier': str(partenaire or agent), 'montant': str(montant), 'devise': devise,
            'paye_le': paye_le.isoformat(), 'pour_le_compte': pour_le_compte,
        },
        request=request,
    )
    beneficiaire = (partenaire or agent).user
    signaler(
        beneficiaire, PartnerEvent.Kind.PAYOUT_RECEIVED, versement.pk,
        amount=str(montant), currency=devise, paid_on=paye_le.isoformat(),
    )
    return versement


@transaction.atomic
def annuler_versement(versement, *, motif, par, role, request=None):
    """Annule un versement saisi par erreur. L'annulation compte dans le mois courant."""
    versement = Payout.objects.select_for_update().get(pk=versement.pk)
    if versement.cancelled_at is not None:
        raise Refus('Ce versement est déjà annulé.', 'deja_annule')
    if role == Role.PARTENAIRE:
        partenaire_acteur = getattr(par, 'partner_profile', None)
        if partenaire_acteur is None or versement.debtor_partner_id != partenaire_acteur.pk:
            raise Refus('Vous n’annulez que vos propres versements.', 'versement_interdit', statut=403)
    elif role != Role.ADMIN:
        raise Refus('Ce rôle n’annule rien.', 'versement_interdit', statut=403)
    versement.cancelled_at = timezone.now()
    versement.cancelled_by = par
    versement.cancel_reason = motif
    versement.save(update_fields=['cancelled_at', 'cancelled_by', 'cancel_reason', 'updated_at'])
    consigner(
        acteur=par, role=role, action=Acte.VERSEMENT_ANNULE, cible_type='payout', cible=versement,
        avant={'montant': str(versement.amount), 'devise': versement.currency},
        motif=motif, request=request,
    )
    return versement


# =============================================================================
# RELEVÉS MENSUELS
# =============================================================================

def _mois_suivant(mois: date) -> date:
    return date(mois.year + (mois.month == 12), 1 if mois.month == 12 else mois.month + 1, 1)


def _bornes(mois: date):
    fuseau = timezone.get_default_timezone()
    debut = timezone.make_aware(datetime.combine(mois, time.min), fuseau)
    fin = timezone.make_aware(
        datetime.combine(_mois_suivant(mois), time.min), fuseau,
    )
    return debut, fin


def mouvements_du_mois(*, partenaire=None, agent=None, devises, mois: date):
    """Ce qui fait bouger le reste dû d'un créancier pendant un mois.

    Rend ``(lignes, versements_saisis, versements_annules_plus_tard)``. C'est la
    SEULE définition : le relevé (`chiffres_du_mois`) et son document
    (`documents.releve`) la lisent tous les deux, sans quoi le détail imprimé
    pourrait ne plus tomber sur la synthèse.
    """
    filtre = _filtre_creancier(partenaire, agent)
    debut, fin = _bornes(mois)
    lignes = CommissionLine.objects.filter(currency__in=devises, month=mois, **filtre)
    saisis = Payout.objects.filter(currency__in=devises, month=mois, **filtre).filter(
        Q(cancelled_at__isnull=True) | Q(cancelled_at__gte=fin),
    )
    annules = Payout.objects.filter(
        currency__in=devises, month__lt=mois, cancelled_at__gte=debut, cancelled_at__lt=fin, **filtre,
    )
    return lignes, saisis, annules


def chiffres_du_mois(*, partenaire=None, agent=None, devise, mois: date) -> dict:
    """Les mouvements d'un mois, pour un créancier et une devise.

    ``payouts`` est le NET du mois : versements saisis dans le mois et non
    annulés DANS le mois, moins les versements des mois antérieurs annulés dans
    le mois. Ainsi la photo d'un mois clos ne change jamais.
    """
    lignes, saisis, annules_plus_tard = mouvements_du_mois(
        partenaire=partenaire, agent=agent, devises=[devise], mois=mois,
    )

    def somme(qs):
        return qs.aggregate(t=Sum('amount'))['t'] or ZERO

    return {
        'commissions': somme(lignes.filter(kind=CommissionLine.Kind.NORMAL)),
        'catch_up': somme(lignes.filter(kind=CommissionLine.Kind.CATCH_UP)),
        'reversals': somme(lignes.filter(kind=CommissionLine.Kind.REVERSAL)),
        'payouts': somme(saisis) - somme(annules_plus_tard),
    }


def _creanciers_et_devises(mois: date):
    """Les couples (créancier, devise) qui ont bougé ce mois ou portent un solde."""
    couples = set()
    for rangee in CommissionLine.objects.filter(month__lte=mois).values(
        'creditor_partner_id', 'creditor_agent_id', 'currency',
    ).distinct():
        couples.add((rangee['creditor_partner_id'], rangee['creditor_agent_id'], rangee['currency']))
    for rangee in Payout.objects.filter(month__lte=mois).values(
        'creditor_partner_id', 'creditor_agent_id', 'currency',
    ).distinct():
        couples.add((rangee['creditor_partner_id'], rangee['creditor_agent_id'], rangee['currency']))
    return couples


@transaction.atomic
def clore_le_mois(mois: date, *, maintenant=None) -> int:
    """Photographie un mois ; idempotent (un relevé existant n'est jamais réécrit)."""
    maintenant = maintenant or timezone.now()
    if mois >= mois_de(maintenant):
        raise ValueError("On ne clôt qu'un mois révolu.")
    crees = 0
    for partenaire_id, agent_id, devise in _creanciers_et_devises(mois):
        filtre = (
            {'creditor_partner_id': partenaire_id} if partenaire_id else {'creditor_agent_id': agent_id}
        )
        if MonthlyStatement.objects.filter(month=mois, currency=devise, **filtre).exists():
            continue
        precedent = (
            MonthlyStatement.objects.filter(month__lt=mois, currency=devise, **filtre)
            .order_by('-month').first()
        )
        if precedent is not None:
            ouverture = precedent.closing
            depuis = _mois_suivant(precedent.month)
        else:
            ouverture = ZERO
            depuis = None
        # Les mois sans relevé entre le précédent et celui-ci (un créancier
        # sans mouvement n'a pas de relevé) entrent dans l'ouverture.
        creancier = (
            {'partenaire': Partner(pk=partenaire_id)} if partenaire_id
            else {'agent': FieldAgent(pk=agent_id)}
        )
        curseur = depuis or _premier_mois(devise=devise, **filtre)
        while curseur is not None and curseur < mois:
            c = chiffres_du_mois(devise=devise, mois=curseur, **creancier)
            ouverture += c['commissions'] + c['catch_up'] + c['reversals'] - c['payouts']
            curseur = _mois_suivant(curseur)
        c = chiffres_du_mois(devise=devise, mois=mois, **creancier)
        cloture = ouverture + c['commissions'] + c['catch_up'] + c['reversals'] - c['payouts']
        if not any(c.values()) and ouverture == ZERO:
            continue
        MonthlyStatement.objects.create(
            month=mois, currency=devise, opening=ouverture, closing=cloture, closed_at=maintenant,
            **c, **filtre,
        )
        crees += 1
    return crees


def _premier_mois(*, devise, **filtre):
    lignes = CommissionLine.objects.filter(currency=devise, **filtre).order_by('month').values_list('month', flat=True).first()
    versements = Payout.objects.filter(currency=devise, **filtre).order_by('month').values_list('month', flat=True).first()
    candidats = [m for m in (lignes, versements) if m is not None]
    return min(candidats) if candidats else None


def clore_les_mois_revolus(*, maintenant=None) -> int:
    """Clôt tout mois révolu qui ne l'est pas encore (rattrape un battement manqué)."""
    maintenant = maintenant or timezone.now()
    courant = mois_de(maintenant)
    premiers = [
        m for m in (
            CommissionLine.objects.order_by('month').values_list('month', flat=True).first(),
            Payout.objects.order_by('month').values_list('month', flat=True).first(),
        ) if m is not None
    ]
    if not premiers:
        return 0
    mois = min(premiers)
    crees = 0
    while mois < courant:
        crees += clore_le_mois(mois, maintenant=maintenant)
        mois = _mois_suivant(mois)
    return crees
