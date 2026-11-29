"""
Le rattachement d'un établissement à celui qui l'a amené.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN CODE SE JUGE AU MÊME ENDROIT, QU'ON LE VÉRIFIE OU QU'ON L'EMPLOIE.        │
│                                                                              │
│ Le champ du formulaire le vérifie pendant la saisie ; l'inscription          │
│ l'emploie. Une seule fonction (`juger_code`) dit s'il est accepté et        │
│ pourquoi : deux jugements séparés finiraient par afficher « Code de : Jean   │
│ M. » sous un code que l'inscription refuse ensuite.                          │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from . import codes as regles_codes
from .evenements import destinataires, signaler
from .models import Anomaly, Attribution, PartnerEvent, PartnersSettings, ReferralCode

logger = logging.getLogger(__name__)

INCONNU = "Ce code n'existe pas. Vérifiez-le ou laissez le champ vide."
PLUS_ACCEPTE = "Ce code n'est plus accepté. Laissez le champ vide ou demandez un autre code."
FERME = 'Les parrainages sont fermés pour le moment : laissez le champ vide.'
COMPTE_DU_RESEAU = "Un compte partenaire ou agent ne peut pas tenir d'établissement."

#: Les sources qu'un appelant peut demander ; toute autre vaut une inscription.
SOURCES_DE_L_ESPACE = {
    Attribution.Source.AGENT_REGISTRATION,
    Attribution.Source.PARTNER_REGISTRATION,
}


@dataclass(frozen=True)
class Jugement:
    accepte: bool
    message: str = ''
    motif: str = ''
    code: ReferralCode | None = None

    @property
    def titulaire(self) -> str:
        """« Jean M. » : le prénom et l'initiale, jamais le nom entier."""
        if self.code is None:
            return ''
        compte = (self.code.agent or self.code.partner).user
        initiale = f' {compte.last_name[:1].upper()}.' if compte.last_name else ''
        return f'{compte.first_name}{initiale}'.strip()


def juger_code(saisie: str, *, verrouiller: bool = False) -> Jugement:
    """Le code est-il accepté pour un NOUVEAU rattachement ?

    Accepté : il existe, n'a pas été remplacé, et son titulaire (comme le
    partenaire de cet agent) n'est ni fermé ni désactivé. ⚠ Un contrat ÉCHU ne
    le refuse pas (décision du 2026-11-26) : le rattachement est noté, sans
    commission.
    """
    cle = regles_codes.cle(saisie)
    if not cle:
        return Jugement(False, INCONNU, 'code_inconnu')
    qs = ReferralCode.objects.select_related('partner__user', 'agent__user', 'agent__partner')
    if verrouiller:
        qs = qs.select_for_update(of=('self',))
    code = qs.filter(key=cle).first()
    if code is None:
        return Jugement(False, INCONNU, 'code_inconnu')
    if code.retired_at is not None:
        return Jugement(False, PLUS_ACCEPTE, 'code_retire')
    if code.partner_id is not None and code.partner.closed_at is not None:
        return Jugement(False, PLUS_ACCEPTE, 'titulaire_ferme')
    if code.agent_id is not None:
        agent = code.agent
        if agent.deactivated_at is not None or agent.suspended_with_partner:
            return Jugement(False, PLUS_ACCEPTE, 'titulaire_ferme')
        if agent.partner_id is not None and agent.partner.closed_at is not None:
            return Jugement(False, PLUS_ACCEPTE, 'titulaire_ferme')
    return Jugement(True, code=code)


def est_compte_du_reseau(compte) -> bool:
    from .models import FieldAgent, Partner

    if compte is None or not getattr(compte, 'pk', None):
        return False
    return (
        Partner.objects.filter(user=compte).exists()
        or FieldAgent.objects.filter(user=compte).exists()
    )


def rattacher_a_la_creation(*, organization, user, extension, source):
    """Le récepteur de `etablissement_cree`, sous sa forme testable.

    1. Un compte du réseau ne tient pas d'établissement : REFUS.
    2. Pas de code, ou parrainages fermés : rien.
    3. Code refusé : REFUS sous le champ (toute l'inscription est annulée).
    4. Sinon : le code est figé, le rattachement et les événements écrits.

    Un défaut imprévu des étapes 4 laisse une `Anomaly` et laisse passer la
    création : l'inscription prime.
    """
    if est_compte_du_reseau(user):
        raise serializers.ValidationError(COMPTE_DU_RESEAU)

    saisie = str((extension or {}).get('referral_code') or '').strip()
    if not saisie:
        return None
    if not PartnersSettings.courants().new_referrals_open:
        # Le champ est masqué quand la saisie est fermée : un code qui arrive
        # vient d'un client ancien. On ne bloque pas l'inscription pour lui.
        return None

    jugement = juger_code(saisie, verrouiller=True)
    if not jugement.accepte:
        raise serializers.ValidationError({'referral_code': jugement.message})

    try:
        with transaction.atomic():
            return _ecrire(organization, jugement.code, source)
    except serializers.ValidationError:
        raise
    except Exception as exc:  # noqa: BLE001 - l'inscription prime
        logger.exception('Rattachement impossible pour %s.', organization.pk)
        Anomaly.objects.create(
            kind=Anomaly.Kind.ATTRIBUTION_FAILED,
            payload={
                'organization_id': str(organization.pk),
                'organization': organization.name,
                'code': saisie,
                'erreur': repr(exc)[:500],
            },
        )
        return None


def _ecrire(organization, code: ReferralCode, source: str) -> Attribution:
    maintenant = timezone.now()
    if code.first_used_at is None:
        code.first_used_at = maintenant
        code.save(update_fields=['first_used_at', 'updated_at'])

    agent = code.agent
    partenaire = code.partner if code.partner_id else (agent.partner if agent else None)
    attribution = Attribution.objects.create(
        organization=organization,
        partner=partenaire,
        agent=agent,
        code=code,
        source=source if source in SOURCES_DE_L_ESPACE else Attribution.Source.REGISTRATION,
        valid_from=maintenant,
    )
    for compte in destinataires(partenaire=partenaire, agent=agent):
        signaler(
            compte, PartnerEvent.Kind.SHOP_REGISTERED, organization.pk,
            organization_id=str(organization.pk), organization=organization.name,
            agent=agent.user.full_name if agent else None,
        )
    return attribution


# =============================================================================
# GESTES DE L'ADMINISTRATION : RATTACHER, PRÉVOIR, CORRIGER
# =============================================================================

def _titulaire(partenaire=None, agent=None):
    """Vérifie le titulaire choisi par l'administration ; rend (partenaire, agent)."""
    from .refus import Refus

    if (partenaire is None) == (agent is None):
        raise Refus('Désignez un partenaire OU un agent.', 'titulaire_invalide')
    if agent is not None:
        if agent.deactivated_at is not None or agent.suspended_with_partner:
            raise Refus('Cet agent est désactivé.', 'agent_desactive')
        partenaire = agent.partner if agent.partner_id else None
    if partenaire is not None and partenaire.closed_at is not None:
        raise Refus('Ce partenaire est fermé.', 'partenaire_ferme')
    return partenaire, agent


def apercu_du_rattachement(*, organization, partenaire=None, agent=None, depuis):
    """Ce que rapporteraient les paiements déjà faits, SANS rien écrire.

    L'administration rattache rétroactivement depuis une date qu'elle choisit :
    elle doit voir, avant de valider, quels paiements passés deviendraient des
    commissions, et lesquels tombent hors contrat.
    """
    from .evaluation import juger, paiements_operateur

    partenaire, agent = _titulaire(partenaire, agent)
    hypothese = Attribution(
        organization=organization, partner=partenaire, agent=agent, valid_from=depuis,
        source=Attribution.Source.ADMIN_ATTACH,
    )
    lignes = []
    for paiement in paiements_operateur().filter(organization=organization, paid_at__gte=depuis).order_by('paid_at'):
        verdict = juger(paiement, hypothese)
        lignes.append({
            'payment_id': str(paiement.pk),
            'reference': paiement.reference,
            'paid_at': paiement.paid_at,
            'amount': str(paiement.amount),
            'currency': paiement.currency,
            'outcome': verdict.issue,
            'lines': [
                {'creditor': c[0], 'creditor_id': c[1], 'amount': str(ligne.montant)}
                for ligne in verdict.lignes for c in [ligne.creancier]
            ],
        })
    return lignes


@transaction.atomic
def rattacher_par_l_admin(*, organization, partenaire=None, agent=None, depuis, motif, par, request=None):
    """Rattache un établissement déjà inscrit, depuis ``depuis`` (passé ou présent).

    Les paiements confirmés depuis cette date sont évalués tout de suite, sous
    les règles en vigueur À CHACUN de ces paiements.
    """
    from .evaluation import candidats, evaluer_paiement
    from .journal import Acte, Role, consigner
    from .refus import Refus

    if Attribution.objects.select_for_update().filter(organization=organization, valid_to__isnull=True).exists():
        raise Refus('Cet établissement est déjà rattaché : corrigez le rattachement.', 'deja_rattache')
    if depuis > timezone.now():
        raise Refus('La date de prise en compte ne peut pas être dans le futur.', 'date_future')
    if est_compte_du_reseau(_proprietaire(organization)):
        raise Refus(COMPTE_DU_RESEAU, 'compte_du_reseau')
    partenaire, agent = _titulaire(partenaire, agent)

    attribution = Attribution.objects.create(
        organization=organization, partner=partenaire, agent=agent,
        source=Attribution.Source.ADMIN_ATTACH, valid_from=depuis, reason=motif, created_by=par,
    )
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.RATTACHEMENT, cible_type='attribution',
        cible=attribution,
        apres={
            'organization': organization.name, 'partner': str(partenaire) if partenaire else None,
            'agent': str(agent) if agent else None, 'depuis': depuis.isoformat(),
        },
        motif=motif, request=request,
    )
    for paiement in list(candidats(None, organization_id=organization.pk)):
        evaluer_paiement(paiement.pk)
    return attribution


@transaction.atomic
def corriger_par_l_admin(
    attribution, *, partenaire=None, agent=None, a_partir_de=None, motif, par, request=None,
):
    """Ferme le rattachement à ``a_partir_de`` et, si un titulaire est donné,
    en ouvre un nouveau à cet instant.

    Les commissions des paiements faits depuis ``a_partir_de`` sont
    CONTREPASSÉES dans le mois courant (les mois clos ne bougent pas), puis ces
    paiements sont réévalués sous le nouveau rattachement. Sans
    ``a_partir_de``, la correction est complète : depuis le premier jour.
    """
    from .evaluation import candidats, evaluer_paiement, mois_de
    from .journal import Acte, Role, consigner
    from .models import CommissionLine
    from .refus import Refus

    attribution = Attribution.objects.select_for_update().get(pk=attribution.pk)
    if attribution.valid_to is not None:
        raise Refus('Ce rattachement est déjà clos.', 'rattachement_clos')
    maintenant = timezone.now()
    instant = a_partir_de or attribution.valid_from
    if instant < attribution.valid_from or instant > maintenant:
        raise Refus(
            'La correction prend effet entre le début du rattachement et maintenant.',
            'date_hors_periode',
        )
    nouveau_titulaire = partenaire is not None or agent is not None
    if nouveau_titulaire:
        partenaire, agent = _titulaire(partenaire, agent)

    attribution.valid_to = instant
    attribution.save(update_fields=['valid_to', 'updated_at'])

    mois = mois_de(maintenant)
    contrepassees = 0
    for evaluation in attribution.evaluations.select_for_update().filter(
        paid_at__gte=instant, reversed_at__isnull=True,
    ):
        evaluation.reversed_at = maintenant
        evaluation.reversal_reason = motif
        evaluation.save(update_fields=['reversed_at', 'reversal_reason', 'updated_at'])
        for ligne in evaluation.lines.exclude(kind=CommissionLine.Kind.REVERSAL):
            CommissionLine.objects.create(
                evaluation=evaluation, debtor_partner=ligne.debtor_partner,
                creditor_partner=ligne.creditor_partner, creditor_agent=ligne.creditor_agent,
                payment_amount=ligne.payment_amount, basis=ligne.basis, rate=ligne.rate,
                amount=-ligne.amount, currency=ligne.currency, decimals=ligne.decimals,
                month=mois, kind=CommissionLine.Kind.REVERSAL, reverses=ligne,
            )
            contrepassees += 1

    nouvelle = None
    if nouveau_titulaire:
        nouvelle = Attribution.objects.create(
            organization=attribution.organization, partner=partenaire, agent=agent,
            source=Attribution.Source.ADMIN_CORRECTION, valid_from=instant,
            reason=motif, created_by=par, replaces=attribution,
        )
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.CORRECTION, cible_type='attribution',
        cible=attribution,
        avant={'partner': str(attribution.partner or ''), 'agent': str(attribution.agent or '')},
        apres={
            'a_partir_de': instant.isoformat(), 'lignes_contrepassees': contrepassees,
            'partner': str(partenaire) if partenaire else None, 'agent': str(agent) if agent else None,
        },
        motif=motif, request=request,
    )
    for paiement in list(candidats(None, organization_id=attribution.organization_id)):
        evaluer_paiement(paiement.pk)
    return nouvelle or attribution


def _proprietaire(organization):
    from apps.organizations.models import OrganizationMembership

    adhesion = (
        OrganizationMembership.objects.filter(
            organization=organization, role=OrganizationMembership.Role.OWNER,
        )
        .select_related('user')
        .first()
    )
    return adhesion.user if adhesion else None
