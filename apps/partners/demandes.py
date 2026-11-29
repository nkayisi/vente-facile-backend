"""
Les demandes de versement : un créancier demande ce qui lui est dû, son débiteur
le règle (ou refuse, en le disant).

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE DEMANDE N'EST PAS UN DÛ.                                                 │
│                                                                              │
│ Elle ne change aucun solde. Seul le versement qui la règle en change un, et  │
│ il passe par `versements.enregistrer_versement`, qui refuse TOUJOURS au-delà │
│ du reste dû. Une demande devenue trop grosse (une commission contrepassée    │
│ entre-temps) reste en attente : le refus du versement l'annule en entier.    │
└──────────────────────────────────────────────────────────────────────────────┘

Qui règle quoi : le partenaire règle les demandes de SES agents ;
l'administration règle celles des partenaires, des agents directs, et des
agents d'un partenaire FERMÉ (pour son compte, comme un versement).

Une seule demande en attente par créancier et par devise : la seconde
dirait la même chose, et la régler deux fois serait payer deux fois.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.core.exports import currency_decimals

from .evenements import signaler
from .journal import Acte, Role, consigner
from .models import CommissionLine, FieldAgent, Partner, PartnerEvent, Payout, PayoutRequest
from .refus import Refus
from .versements import debiteur_de, du_par, en_devise, enregistrer_versement, lire_montant


def _creancier(membre):
    from .permissions_espace import PARTENAIRE

    if membre.role == PARTENAIRE:
        return Partner.objects.select_for_update().get(pk=membre.partenaire.pk), None
    agent = FieldAgent.objects.select_for_update(of=('self',)).select_related('partner__user').get(pk=membre.agent.pk)
    return None, agent


@transaction.atomic
def demander(*, membre, devise, montant=None, note='', par, role, request=None) -> PayoutRequest:
    """Le créancier demande un versement ; sans montant, tout ce qui lui est dû."""
    devise = (devise or '').upper()
    if not devise:
        raise Refus('Indiquez la devise.', 'devise_requise')
    partenaire, agent = _creancier(membre)
    debiteur = debiteur_de(partenaire=partenaire, agent=agent)
    du = du_par(partenaire=partenaire, agent=agent, debiteur=debiteur, devise=devise)
    if du <= 0:
        raise Refus(f'Rien ne vous est dû en {devise}.', 'rien_a_demander')
    montant = du if montant in (None, '') else lire_montant(montant, devise)
    if montant > du:
        raise Refus(
            f'Il vous est dû {en_devise(du, devise)} {devise} : une demande ne peut pas le dépasser.',
            'demande_superieure_au_du', reste=en_devise(du, devise),
        )
    if PayoutRequest.objects.filter(
        status=PayoutRequest.Status.PENDING, currency=devise,
        **({'creditor_partner': partenaire} if partenaire else {'creditor_agent': agent}),
    ).exists():
        raise Refus(f'Une demande en {devise} attend déjà sa réponse.', 'demande_en_attente')
    try:
        with transaction.atomic():
            demande = PayoutRequest.objects.create(
                creditor_partner=partenaire, creditor_agent=agent, debtor_partner=debiteur,
                amount=montant, currency=devise, note=note or '', requested_by=par,
            )
    except IntegrityError:
        # Deux demandes simultanées : la contrainte en base a tranché.
        raise Refus(f'Une demande en {devise} attend déjà sa réponse.', 'demande_en_attente') from None
    consigner(
        acteur=par, role=role, action=Acte.DEMANDE_VERSEMENT, cible_type='payout_request', cible=demande,
        apres={'creancier': str(partenaire or agent), 'montant': str(montant), 'devise': devise}, request=request,
    )
    # Un partenaire OUVERT est prévenu ; une demande à la plateforme (ou à un
    # partenaire fermé) arrive dans la file de l'administration.
    if debiteur is not None and debiteur.closed_at is None:
        signaler(
            debiteur.user, PartnerEvent.Kind.PAYOUT_REQUESTED, demande.pk,
            amount=str(montant), currency=devise, agent=str(agent), agent_id=str(agent.pk),
        )
    return demande


def _verrouiller(demande) -> PayoutRequest:
    demande = PayoutRequest.objects.select_for_update(of=('self',)).select_related(
        'creditor_partner', 'creditor_agent__partner', 'debtor_partner',
    ).get(pk=demande.pk)
    if demande.status != PayoutRequest.Status.PENDING:
        raise Refus('Cette demande a déjà sa réponse.', 'demande_close')
    return demande


def _peut_decider(demande, *, par, role):
    """Le partenaire décide pour SES agents ; l'administration pour la plateforme et les partenaires fermés."""
    debiteur = demande.debtor_partner
    if role == Role.ADMIN:
        if debiteur is not None and debiteur.closed_at is None:
            raise Refus(
                "C'est à son partenaire de répondre : il est encore actif.", 'demande_du_partenaire',
            )
        return
    if role == Role.PARTENAIRE:
        acteur = getattr(par, 'partner_profile', None)
        if debiteur is None or acteur is None or debiteur.pk != acteur.pk:
            raise Refus('Vous ne répondez qu’aux demandes de vos agents.', 'demande_interdite', statut=403)
        return
    raise Refus('Ce rôle ne répond à aucune demande.', 'demande_interdite', statut=403)


@transaction.atomic
def annuler_demande(demande, *, membre, par, role, request=None) -> PayoutRequest:
    demande = _verrouiller(demande)
    mien = (
        demande.creditor_partner_id == getattr(membre.partenaire, 'pk', None)
        if demande.creditor_partner_id else demande.creditor_agent_id == getattr(membre.agent, 'pk', None)
    )
    if not mien:
        raise Refus('Demande introuvable.', 'introuvable', statut=404)
    demande.status = PayoutRequest.Status.CANCELLED
    demande.decided_at = timezone.now()
    demande.decided_by = par
    demande.save(update_fields=['status', 'decided_at', 'decided_by', 'updated_at'])
    consigner(acteur=par, role=role, action=Acte.DEMANDE_ANNULEE, cible_type='payout_request', cible=demande, request=request)
    return demande


@transaction.atomic
def regler(
    demande, *, par, role, paye_le: date, montant=None, moyen='', reference='', note='', request=None,
) -> PayoutRequest:
    """Règle une demande par un versement, au plus du montant demandé."""
    demande = _verrouiller(demande)
    _peut_decider(demande, par=par, role=role)
    montant = demande.amount if montant in (None, '') else lire_montant(montant, demande.currency)
    if montant > demande.amount:
        raise Refus(
            f'La demande porte sur {en_devise(demande.amount, demande.currency)} {demande.currency} : '
            'on ne règle pas davantage que ce qui est demandé.',
            'reglement_superieur_a_la_demande',
        )
    # ⚠ Refuse au-delà du reste dû : la demande reste alors en attente (tout est annulé).
    versement = enregistrer_versement(
        partenaire=demande.creditor_partner, agent=demande.creditor_agent, montant=montant,
        devise=demande.currency, paye_le=paye_le, moyen=moyen, reference=reference,
        note=note or demande.note, par=par, role=role, request=request,
    )
    demande.status = PayoutRequest.Status.SETTLED
    demande.payout = versement
    demande.decided_at = timezone.now()
    demande.decided_by = par
    demande.save(update_fields=['status', 'payout', 'decided_at', 'decided_by', 'updated_at'])
    consigner(
        acteur=par, role=role, action=Acte.DEMANDE_REGLEE, cible_type='payout_request', cible=demande,
        apres={'versement': str(versement.pk), 'montant': str(montant)}, request=request,
    )
    return demande


@transaction.atomic
def refuser(demande, *, motif, par, role, request=None) -> PayoutRequest:
    motif = (motif or '').strip()
    if len(motif) < 3:
        raise Refus('Dites pourquoi : le créancier lira ce motif.', 'motif_requis', field='reason')
    demande = _verrouiller(demande)
    _peut_decider(demande, par=par, role=role)
    demande.status = PayoutRequest.Status.REFUSED
    demande.decided_at = timezone.now()
    demande.decided_by = par
    demande.decision_reason = motif
    demande.save(update_fields=['status', 'decided_at', 'decided_by', 'decision_reason', 'updated_at'])
    consigner(
        acteur=par, role=role, action=Acte.DEMANDE_REFUSEE, cible_type='payout_request', cible=demande,
        motif=motif, request=request,
    )
    beneficiaire = (demande.creditor_partner or demande.creditor_agent).user
    signaler(
        beneficiaire, PartnerEvent.Kind.PAYOUT_REFUSED, demande.pk,
        amount=str(demande.amount), currency=demande.currency, reason=motif,
    )
    return demande


def dus_en_lot(demandes) -> dict[str, str]:
    """Le reste dû AUJOURD'HUI derrière chaque demande d'une page. Deux requêtes."""
    demandes = list(demandes)
    if not demandes:
        return {}
    partenaires = {d.creditor_partner_id for d in demandes if d.creditor_partner_id}
    agents = {d.creditor_agent_id for d in demandes if d.creditor_agent_id}
    portee = Q(creditor_partner_id__in=partenaires) | Q(creditor_agent_id__in=agents)
    cles = ('creditor_partner_id', 'creditor_agent_id', 'debtor_partner_id', 'currency')
    soldes: dict = defaultdict(Decimal)
    for r in CommissionLine.objects.filter(portee).values(*cles).annotate(t=Sum('amount')).order_by():
        soldes[tuple(r[c] for c in cles)] += r['t'] or 0
    for r in Payout.objects.filter(portee, cancelled_at__isnull=True).values(*cles).annotate(t=Sum('amount')).order_by():
        soldes[tuple(r[c] for c in cles)] -= r['t'] or 0
    # Une lecture de décimales par DEVISE, pas par demande : `en_devise` interroge la table.
    quanta = {
        devise: Decimal(1).scaleb(-currency_decimals(devise)) for devise in {d.currency for d in demandes}
    }
    return {
        str(d.pk): str(
            soldes[(d.creditor_partner_id, d.creditor_agent_id, d.debtor_partner_id, d.currency)].quantize(
                quanta[d.currency],
            ),
        )
        for d in demandes
    }


def ligne(d: PayoutRequest, du_maintenant: str | None) -> dict:
    creancier = d.creditor_partner or d.creditor_agent
    return {
        'id': str(d.pk),
        'creditor': {
            'type': 'partner' if d.creditor_partner_id else 'agent', 'id': str(creancier.pk), 'name': str(creancier),
        },
        'debtor': (
            {'id': str(d.debtor_partner_id), 'name': str(d.debtor_partner), 'is_open': d.debtor_partner.closed_at is None}
            if d.debtor_partner_id else None
        ),
        'amount': str(d.amount),
        'currency': d.currency,
        'note': d.note,
        'status': d.status,
        'created_at': d.created_at,
        'decided_at': d.decided_at,
        'decision_reason': d.decision_reason,
        'payout': str(d.payout_id) if d.payout_id else None,
        'due_now': du_maintenant,
    }


def lignes(demandes) -> list[dict]:
    demandes = list(demandes)
    dus = dus_en_lot(demandes)
    return [ligne(d, dus.get(str(d.pk))) for d in demandes]


TRIS = {'cree': ('created_at',), 'montant': ('amount',)}
TRI_DEFAUT = ('-created_at',)
