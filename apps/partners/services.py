"""
Les gestes sur le réseau : partenaires, agents, codes, conditions, fermetures.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN SEUL CORPS PAR GESTE, QUEL QUE SOIT L'APPELANT.                           │
│                                                                              │
│ L'administration et l'espace du partenaire créent tous deux des agents, et   │
│ fixent tous deux des codes. Les règles vivent ici, et les vues n'en          │
│ recopient aucune : deux écritures de la même règle finissent par dire deux   │
│ choses différentes.                                                          │
└──────────────────────────────────────────────────────────────────────────────┘

Chaque geste est atomique, refuse par `Refus` (une phrase et un code), et
écrit sa ligne de journal dans sa propre transaction.
"""
from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Prefetch
from django.utils import timezone

from . import codes as regles_codes
from .comptes import creer_compte_du_reseau, fermer_compte, rouvrir_compte
from .journal import Acte, Role, consigner, ecart
from .models import (
    AgentTerms,
    FieldAgent,
    Partner,
    PartnerClosure,
    PartnersSettings,
    PartnerTerms,
    ReferralCode,
)
from .refus import Refus

User = get_user_model()

CHAMPS_COMPTE = ('first_name', 'last_name', 'phone')
CHAMPS_VERSEMENT = (
    'payout_method', 'mm_number', 'mm_operator', 'bank_name', 'bank_account', 'account_holder',
)
CHAMPS_FICHE_PARTENAIRE = ('zone', 'id_number', *CHAMPS_VERSEMENT)
CHAMPS_FICHE_AGENT = ('zone', *CHAMPS_VERSEMENT)

CENT = Decimal('100')


# =============================================================================
# LECTURES PARTAGÉES
# =============================================================================

def conditions_courantes(titulaire):
    """Les dernières conditions d'un partenaire ou d'un agent (jamais antidatées)."""
    return titulaire.terms.order_by('-valid_from').first()


def code_vivant(*, partenaire=None, agent=None):
    filtre = {'partner': partenaire} if partenaire is not None else {'agent': agent}
    return ReferralCode.objects.filter(retired_at__isnull=True, **filtre).first()


def precharger_codes_et_conditions(qs, modele_conditions):
    """Une liste de partenaires ou d'agents, avec leur code vivant et leurs
    conditions PRÉCHARGÉS : une requête par relation, quel que soit le nombre de
    lignes. Sans cela, chaque ligne interrogeait son code et ses conditions."""
    return qs.prefetch_related(
        Prefetch('codes', queryset=ReferralCode.objects.filter(retired_at__isnull=True), to_attr='codes_vivants'),
        Prefetch('terms', queryset=modele_conditions.objects.order_by('-valid_from'), to_attr='conditions_triees'),
    )


def code_lu(titulaire, *, partenaire=None, agent=None):
    """Le code vivant, préchargé s'il l'a été, interrogé sinon (une fiche)."""
    vivants = getattr(titulaire, 'codes_vivants', None)
    if vivants is not None:
        return vivants[0] if vivants else None
    return code_vivant(partenaire=partenaire, agent=agent)


def conditions_lues(titulaire):
    """Les conditions courantes, préchargées s'il l'a été, interrogées une fois sinon."""
    triees = getattr(titulaire, 'conditions_triees', None)
    if triees is not None:
        return triees[0] if triees else None
    if not hasattr(titulaire, '_conditions_lues'):
        titulaire._conditions_lues = conditions_courantes(titulaire)
    return titulaire._conditions_lues


def contrat_termine(partenaire, jour=None) -> bool:
    """Le contrat du partenaire est-il échu ? Bornes incluses, jour de Kinshasa.

    ⚠ Un contrat sans date de fin (durée indéterminée) n'est JAMAIS échu.
    """
    conditions = conditions_courantes(partenaire)
    if conditions is None or conditions.contract_end is None:
        return False
    return (jour or timezone.localdate()) > conditions.contract_end


# =============================================================================
# CONTRÔLES
# =============================================================================

def _email_libre(email: str) -> None:
    if User.objects.filter(email__iexact=(email or '').strip()).exists():
        raise Refus(
            'Un compte existe déjà avec cet e-mail. Un compte de parrainage est dédié : '
            'employez une autre adresse.',
            'email_pris',
        )


#: « Ne touchez pas à ce taux » : une clé ABSENTE d'une demande garde la valeur
#: en vigueur, un ``None`` explicite la retire. Chaque changement crée une ligne
#: de conditions COMPLÈTE : sans cette distinction, un formulaire ou un client
#: qui n'envoie que le taux des abonnements effacerait le taux du matériel, sans
#: un mot, et la commission du matériel s'arrêterait.
GARDER = object()


def _verifier_taux(taux) -> None:
    if taux is not None and not (Decimal('0') < Decimal(taux) <= CENT):
        raise Refus('Le taux se donne en pourcentage, supérieur à 0 et au plus 100.', 'taux_invalide')


def _verifier_conditions(taux, taux_materiel, debut, fin, *, debut_requis: bool, un_taux_requis: bool) -> None:
    """Les deux taux, et le contrat d'un partenaire ou d'un agent direct.

    Chaque taux est vide (rien sur cette source) ou dans ]0, 100] ; un partenaire
    et un agent direct en ont au moins un. Le DÉBUT est obligatoire ; la FIN ne
    l'est pas : sans elle, le contrat est à durée indéterminée.
    """
    _verifier_taux(taux)
    _verifier_taux(taux_materiel)
    if un_taux_requis and taux is None and taux_materiel is None:
        raise Refus(
            'Fixez au moins un taux : sur les abonnements, sur le matériel, ou les deux.', 'aucun_taux',
        )
    if debut_requis and debut is None:
        raise Refus('La date de début du contrat est obligatoire.', 'contrat_incomplet')
    if debut is not None and fin is not None and fin < debut:
        raise Refus('La fin du contrat précède son début.', 'contrat_inverse')


#: Le refus d'une part sans taux du partenaire, par champ de taux : (phrase, code).
_SOURCES_DE_PART = {
    'rate': (
        "Vous ne touchez pas de commission sur les abonnements : vous ne pouvez pas en donner une part.",
        'sans_taux_abonnement',
    ),
    'equipment_rate': (
        "Vous ne touchez pas de commission sur le matériel : vous ne pouvez pas en donner une part.",
        'sans_taux_materiel',
    ),
}


def _part_permise(partenaire: Partner, part, *, source: str) -> None:
    """Une part n'a de sens que si le partenaire touche sur CETTE source.

    La part de l'agent est un pourcentage de ce que touche SON partenaire : sans
    taux du partenaire sur la source, elle ne rapporterait rien, et l'afficher
    laisserait croire le contraire à l'agent. Les deux sources suivent la même
    règle : depuis que chacun des deux taux est facultatif, un partenaire peut
    ne toucher que sur le matériel.
    """
    if part is None:
        return
    phrase, code = _SOURCES_DE_PART[source]
    courantes = conditions_courantes(partenaire)
    if courantes is None or getattr(courantes, source) is None:
        raise Refus(phrase, code)


def _partenaire_ouvert(partenaire: Partner) -> None:
    if partenaire.closed_at is not None:
        raise Refus('Ce partenaire est fermé.', 'partenaire_ferme')


def _agent_actif(agent: FieldAgent) -> None:
    if agent.deactivated_at is not None:
        raise Refus('Cet agent est désactivé : sa fiche ne change plus.', 'agent_desactive')


def _texte_ou_rien(valeur):
    return None if valeur is None else str(valeur)


def _resoudre(valeur, actuelle):
    """Une valeur demandée, ou celle en vigueur si la clé était absente."""
    return actuelle if valeur is GARDER else valeur


def _memes_taux(a, b) -> bool:
    return (a is None and b is None) or (a is not None and b is not None and Decimal(a) == Decimal(b))


def _instantane_conditions(conditions):
    if conditions is None:
        return None
    return {
        'rate': _texte_ou_rien(conditions.rate),
        'equipment_rate': _texte_ou_rien(conditions.equipment_rate),
        'contract_start': conditions.contract_start.isoformat() if conditions.contract_start else None,
        'contract_end': conditions.contract_end.isoformat() if conditions.contract_end else None,
    }


# =============================================================================
# CODES
# =============================================================================

@transaction.atomic
def poser_code(*, partenaire=None, agent=None, saisie='', par, role, request=None) -> ReferralCode:
    """Donne un code (choisi, ou tiré si ``saisie`` est vide) à un titulaire.

    ⚠ Un code qui a servi est DÉFINITIF : on refuse de le remplacer. Un code
    remplacé avant d'avoir servi est RETIRÉ, jamais supprimé : sa clé reste
    prise, donc il ne sera jamais réattribué à quelqu'un d'autre.
    """
    filtre = {'partner': partenaire} if partenaire is not None else {'agent': agent}
    actuel = (
        ReferralCode.objects.select_for_update()
        .filter(retired_at__isnull=True, **filtre)
        .first()
    )
    if actuel is not None and actuel.first_used_at is not None:
        raise Refus(
            'Ce code a déjà servi à inscrire un établissement : il est définitif.', 'code_fige',
        )

    saisie = (saisie or '').strip()
    if saisie:
        try:
            forme = regles_codes.valider_choisi(saisie)
        except regles_codes.CodeInvalide as exc:
            raise Refus(str(exc), 'code_invalide') from exc
        cle = regles_codes.cle(forme)
        if actuel is not None and actuel.key == cle:
            return actuel
        if ReferralCode.objects.filter(key=cle).exists():
            raise Refus('Ce code est déjà pris. Choisissez-en un autre.', 'code_pris')
        personnalise = True
    else:
        forme = regles_codes.tirer(lambda c: ReferralCode.objects.filter(key=c).exists())
        cle = regles_codes.cle(forme)
        personnalise = False

    if actuel is not None:
        actuel.retired_at = timezone.now()
        actuel.save(update_fields=['retired_at', 'updated_at'])
    try:
        with transaction.atomic():
            nouveau = ReferralCode.objects.create(
                code=forme, key=cle, is_custom=personnalise, created_by=par, **filtre,
            )
    except IntegrityError as exc:
        # Deux personnes ont choisi le même code au même instant.
        raise Refus('Ce code est déjà pris. Choisissez-en un autre.', 'code_pris') from exc

    consigner(
        acteur=par, role=role, action=Acte.CODE_POSE, cible_type='code', cible=nouveau,
        avant={'code': actuel.code} if actuel is not None else None,
        apres={'code': forme, 'titulaire': str(partenaire or agent)},
        request=request,
    )
    return nouveau


# =============================================================================
# PARTENAIRES
# =============================================================================

@transaction.atomic
def creer_partenaire(
    *, par, request=None, email, first_name, last_name, phone='', zone='', id_number='',
    rate, contract_start, contract_end, code='', versement=None, equipment_rate=None,
):
    """Crée le compte, la fiche, le contrat et le code ; rend (partenaire, mot de passe).

    Le mot de passe est PROVISOIRE et rendu une seule fois : il n'est écrit
    nulle part, journal compris.
    """
    _email_libre(email)
    _verifier_conditions(
        rate, equipment_rate, contract_start, contract_end, debut_requis=True, un_taux_requis=True,
    )

    compte, mot_de_passe = creer_compte_du_reseau(
        email=email, first_name=first_name, last_name=last_name, phone=phone,
    )
    partenaire = Partner.objects.create(
        user=compte, zone=zone, id_number=id_number, created_by=par, **(versement or {}),
    )
    conditions = PartnerTerms.objects.create(
        partner=partenaire, valid_from=timezone.now(), rate=rate, equipment_rate=equipment_rate,
        contract_start=contract_start, contract_end=contract_end,
        reason='Contrat initial', recorded_by=par,
    )
    poser_code(partenaire=partenaire, saisie=code, par=par, role=Role.ADMIN, request=request)
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.PARTENAIRE_CREE, cible_type='partner',
        cible=partenaire, apres={'email': compte.email, **_instantane_conditions(conditions)},
        request=request,
    )
    return partenaire, mot_de_passe


@transaction.atomic
def modifier_partenaire(partenaire: Partner, donnees: dict, *, par, request=None) -> Partner:
    partenaire = Partner.objects.select_for_update().select_related('user').get(pk=partenaire.pk)
    compte = partenaire.user
    avant = {c: getattr(compte, c) for c in CHAMPS_COMPTE if c in donnees}
    avant.update({c: getattr(partenaire, c) for c in CHAMPS_FICHE_PARTENAIRE if c in donnees})

    champs_compte = [c for c in CHAMPS_COMPTE if c in donnees]
    for champ in champs_compte:
        setattr(compte, champ, donnees[champ])
    if champs_compte:
        compte.save(update_fields=[*champs_compte, 'updated_at'])
    champs_fiche = [c for c in CHAMPS_FICHE_PARTENAIRE if c in donnees]
    for champ in champs_fiche:
        setattr(partenaire, champ, donnees[champ])
    if champs_fiche:
        partenaire.save(update_fields=[*champs_fiche, 'updated_at'])

    a, b = ecart(avant, {c: donnees[c] for c in avant})
    if b:
        consigner(
            acteur=par, role=Role.ADMIN, action=Acte.PARTENAIRE_MODIFIE, cible_type='partner',
            cible=partenaire, avant=a, apres=b, request=request,
        )
    return partenaire


@transaction.atomic
def nouvelles_conditions_partenaire(
    partenaire: Partner, *, rate=GARDER, equipment_rate=GARDER, contract_start, contract_end, motif='',
    par, request=None,
) -> PartnerTerms:
    """De nouveaux taux ou une prolongation, valables pour les paiements SUIVANTS.

    Un taux non transmis (``GARDER``) reste celui en vigueur.
    """
    partenaire = Partner.objects.select_for_update().get(pk=partenaire.pk)
    actuelles = conditions_courantes(partenaire)
    rate = _resoudre(rate, actuelles.rate if actuelles else None)
    equipment_rate = _resoudre(equipment_rate, actuelles.equipment_rate if actuelles else None)
    _verifier_conditions(
        rate, equipment_rate, contract_start, contract_end, debut_requis=True, un_taux_requis=True,
    )
    if actuelles is not None and (
        _memes_taux(actuelles.rate, rate)
        and _memes_taux(actuelles.equipment_rate, equipment_rate)
        and actuelles.contract_start == contract_start
        and actuelles.contract_end == contract_end
    ):
        return actuelles
    nouvelles = PartnerTerms.objects.create(
        partner=partenaire, valid_from=timezone.now(), rate=rate, equipment_rate=equipment_rate,
        contract_start=contract_start, contract_end=contract_end,
        reason=motif, recorded_by=par,
    )
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.PARTENAIRE_CONDITIONS, cible_type='partner',
        cible=partenaire, avant=_instantane_conditions(actuelles),
        apres=_instantane_conditions(nouvelles), motif=motif, request=request,
    )
    return nouvelles


@transaction.atomic
def fermer_partenaire(partenaire: Partner, *, motif, par, request=None) -> Partner:
    """Ferme le partenaire ET les comptes de ses agents actifs.

    Plus de connexion, codes refusés, plus de commission ; ce qui était dû
    avant reste dû. Les agents fermés ICI sont marqués : ils rouvriront avec lui.
    Ceux déjà désactivés le restent.
    """
    partenaire = Partner.objects.select_for_update().select_related('user').get(pk=partenaire.pk)
    if partenaire.closed_at is not None:
        raise Refus('Ce partenaire est déjà fermé.', 'deja_ferme')
    maintenant = timezone.now()
    PartnerClosure.objects.create(
        partner=partenaire, closed_at=maintenant, closed_by=par, close_reason=motif,
    )
    partenaire.closed_at = maintenant
    partenaire.save(update_fields=['closed_at', 'updated_at'])

    agents = list(
        partenaire.agents.select_for_update()
        .select_related('user')
        .filter(deactivated_at__isnull=True, suspended_with_partner=False)
    )
    for agent in agents:
        agent.suspended_with_partner = True
        agent.save(update_fields=['suspended_with_partner', 'updated_at'])
        fermer_compte(agent.user)
    fermer_compte(partenaire.user)

    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.PARTENAIRE_FERME, cible_type='partner',
        cible=partenaire, apres={'agents_fermes': len(agents)}, motif=motif, request=request,
    )
    return partenaire


@transaction.atomic
def rouvrir_partenaire(partenaire: Partner, *, motif, par, request=None) -> Partner:
    """Rouvre le partenaire et les agents fermés AVEC lui. Rien n'est rattrapé :
    les paiements faits pendant la fermeture ne donnent aucune commission."""
    partenaire = Partner.objects.select_for_update().select_related('user').get(pk=partenaire.pk)
    if partenaire.closed_at is None:
        raise Refus("Ce partenaire n'est pas fermé.", 'deja_ouvert')
    maintenant = timezone.now()
    fermeture = partenaire.closures.select_for_update().get(reopened_at__isnull=True)
    fermeture.reopened_at = maintenant
    fermeture.reopened_by = par
    fermeture.reopen_reason = motif
    fermeture.save(update_fields=['reopened_at', 'reopened_by', 'reopen_reason', 'updated_at'])
    partenaire.closed_at = None
    partenaire.save(update_fields=['closed_at', 'updated_at'])

    agents = list(
        partenaire.agents.select_for_update().select_related('user').filter(suspended_with_partner=True)
    )
    for agent in agents:
        agent.suspended_with_partner = False
        agent.save(update_fields=['suspended_with_partner', 'updated_at'])
        if agent.deactivated_at is None:
            rouvrir_compte(agent.user)
    rouvrir_compte(partenaire.user)

    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.PARTENAIRE_ROUVERT, cible_type='partner',
        cible=partenaire, apres={'agents_rouverts': len(agents)}, motif=motif, request=request,
    )
    return partenaire


# =============================================================================
# AGENTS
# =============================================================================

@transaction.atomic
def creer_agent(
    *, partenaire=None, par, role, request=None, email, first_name, last_name, phone='',
    zone='', rate, contract_start=None, contract_end=None, code='', versement=None,
    equipment_rate=None,
):
    """Un agent d'un partenaire (``rate`` / ``equipment_rate`` = PARTS de sa
    commission) ou un agent direct de la plateforme (``partenaire=None``, taux =
    % du paiement ou de la vente, et début de contrat obligatoire ; sans fin, le
    contrat est à durée indéterminée)."""
    direct = partenaire is None
    if not direct:
        partenaire = Partner.objects.select_for_update().get(pk=partenaire.pk)
        _partenaire_ouvert(partenaire)
        contract_start = contract_end = None
        _part_permise(partenaire, rate, source='rate')
        _part_permise(partenaire, equipment_rate, source='equipment_rate')
    _email_libre(email)
    _verifier_conditions(
        rate, equipment_rate, contract_start, contract_end, debut_requis=direct, un_taux_requis=direct,
    )

    compte, mot_de_passe = creer_compte_du_reseau(
        email=email, first_name=first_name, last_name=last_name, phone=phone,
    )
    agent = FieldAgent.objects.create(
        user=compte, partner=partenaire, zone=zone, created_by=par, **(versement or {}),
    )
    conditions = AgentTerms.objects.create(
        agent=agent, valid_from=timezone.now(), rate=rate, equipment_rate=equipment_rate,
        contract_start=contract_start, contract_end=contract_end,
        reason='Conditions initiales', recorded_by=par,
    )
    poser_code(agent=agent, saisie=code, par=par, role=role, request=request)
    consigner(
        acteur=par, role=role, action=Acte.AGENT_CREE, cible_type='agent', cible=agent,
        apres={
            'email': compte.email,
            'partenaire': str(partenaire) if partenaire else None,
            **_instantane_conditions(conditions),
        },
        request=request,
    )
    return agent, mot_de_passe


@transaction.atomic
def modifier_agent(agent: FieldAgent, donnees: dict, *, par, role, request=None) -> FieldAgent:
    agent = FieldAgent.objects.select_for_update().select_related('user').get(pk=agent.pk)
    _agent_actif(agent)
    compte = agent.user
    avant = {c: getattr(compte, c) for c in CHAMPS_COMPTE if c in donnees}
    avant.update({c: getattr(agent, c) for c in CHAMPS_FICHE_AGENT if c in donnees})

    champs_compte = [c for c in CHAMPS_COMPTE if c in donnees]
    for champ in champs_compte:
        setattr(compte, champ, donnees[champ])
    if champs_compte:
        compte.save(update_fields=[*champs_compte, 'updated_at'])
    champs_fiche = [c for c in CHAMPS_FICHE_AGENT if c in donnees]
    for champ in champs_fiche:
        setattr(agent, champ, donnees[champ])
    if champs_fiche:
        agent.save(update_fields=[*champs_fiche, 'updated_at'])

    a, b = ecart(avant, {c: donnees[c] for c in avant})
    if b:
        consigner(
            acteur=par, role=role, action=Acte.AGENT_MODIFIE, cible_type='agent', cible=agent,
            avant=a, apres=b, request=request,
        )
    return agent


@transaction.atomic
def nouvelles_conditions_agent(
    agent: FieldAgent, *, rate=GARDER, equipment_rate=GARDER, contract_start=None, contract_end=None,
    motif='', par, role, request=None,
) -> AgentTerms:
    """De nouveaux taux (ou de nouvelles parts) ; un taux non transmis reste en vigueur."""
    agent = FieldAgent.objects.select_for_update(of=('self',)).select_related('partner').get(pk=agent.pk)
    _agent_actif(agent)
    if not agent.is_direct:
        contract_start = contract_end = None
    actuelles = conditions_courantes(agent)
    rate = _resoudre(rate, actuelles.rate if actuelles else None)
    equipment_rate = _resoudre(equipment_rate, actuelles.equipment_rate if actuelles else None)
    if not agent.is_direct:
        # Seule une part qui CHANGE se vérifie : celle qu'on garde a été acceptée
        # quand le partenaire touchait encore sur cette source.
        if actuelles is None or not _memes_taux(actuelles.rate, rate):
            _part_permise(agent.partner, rate, source='rate')
        if actuelles is None or not _memes_taux(actuelles.equipment_rate, equipment_rate):
            _part_permise(agent.partner, equipment_rate, source='equipment_rate')
    _verifier_conditions(
        rate, equipment_rate, contract_start, contract_end,
        debut_requis=agent.is_direct, un_taux_requis=agent.is_direct,
    )
    if actuelles is not None and (
        _memes_taux(actuelles.rate, rate)
        and _memes_taux(actuelles.equipment_rate, equipment_rate)
        and actuelles.contract_start == contract_start
        and actuelles.contract_end == contract_end
    ):
        return actuelles
    nouvelles = AgentTerms.objects.create(
        agent=agent, valid_from=timezone.now(), rate=rate, equipment_rate=equipment_rate,
        contract_start=contract_start, contract_end=contract_end,
        reason=motif, recorded_by=par,
    )
    consigner(
        acteur=par, role=role, action=Acte.AGENT_CONDITIONS, cible_type='agent', cible=agent,
        avant=_instantane_conditions(actuelles), apres=_instantane_conditions(nouvelles),
        motif=motif, request=request,
    )
    return nouvelles


@transaction.atomic
def desactiver_agent(agent: FieldAgent, *, motif, par, role, request=None) -> FieldAgent:
    """Désactivation DÉFINITIVE : sa part s'arrête, son partenaire garde tout."""
    agent = FieldAgent.objects.select_for_update().select_related('user').get(pk=agent.pk)
    if agent.deactivated_at is not None:
        raise Refus('Cet agent est déjà désactivé.', 'deja_desactive')
    agent.deactivated_at = timezone.now()
    agent.deactivated_by = par
    agent.deactivated_by_role = (
        FieldAgent.Role.ADMIN if role == Role.ADMIN else FieldAgent.Role.PARTNER
    )
    agent.deactivation_reason = motif
    agent.save(update_fields=[
        'deactivated_at', 'deactivated_by', 'deactivated_by_role', 'deactivation_reason', 'updated_at',
    ])
    fermer_compte(agent.user)
    consigner(
        acteur=par, role=role, action=Acte.AGENT_DESACTIVE, cible_type='agent', cible=agent,
        motif=motif, request=request,
    )
    return agent


# =============================================================================
# RÉGLAGES À CHAUD
# =============================================================================

@transaction.atomic
def modifier_reglages(*, new_referrals_open: bool, par, request=None) -> PartnersSettings:
    reglages = PartnersSettings.courants()
    reglages = PartnersSettings.objects.select_for_update().get(pk=reglages.pk)
    if reglages.new_referrals_open == new_referrals_open:
        return reglages
    avant = reglages.new_referrals_open
    reglages.new_referrals_open = new_referrals_open
    reglages.updated_by = par
    reglages.save(update_fields=['new_referrals_open', 'updated_by', 'updated_at'])
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.REGLAGES, cible_type='settings',
        avant={'new_referrals_open': avant}, apres={'new_referrals_open': new_referrals_open},
        request=request,
    )
    return reglages
