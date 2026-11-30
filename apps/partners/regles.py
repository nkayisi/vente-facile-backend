"""
Les règles de commission, et rien d'autre.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE FONCTION PURE : bibliothèque standard seulement, aucune base, aucune     │
│ horloge.                                                                     │
│                                                                              │
│ Un paiement et l'état du réseau À L'INSTANT DE CE PAIEMENT entrent, un       │
│ verdict et ses lignes sortent. C'est ce qui rend le calcul déterministe : le │
│ même paiement donne le même verdict qu'on l'évalue tout de suite, au         │
│ balayage suivant, ou rétroactivement trois mois plus tard. Une prolongation  │
│ de contrat tardive ne ressuscite donc pas un paiement tombé hors contrat.    │
│ `tests/test_isolation.py` refuse tout import hors de la bibliothèque         │
│ standard dans ce fichier.                                                    │
└──────────────────────────────────────────────────────────────────────────────┘

Les décisions, telles qu'elles ont été arrêtées :

- un seul taux par partenaire, sur le montant PAYÉ ; la plateforme lui doit ce
  taux ;
- l'agent d'un partenaire touche une PART de la commission du partenaire, que
  le partenaire lui doit (20 % × 40 % = 8 % du paiement) ;
- l'agent direct de la plateforme touche un pourcentage du paiement ;
- un partenaire fermé, ou hors de son contrat (bornes INCLUSES, jour de
  Kinshasa), ne touche rien ; un agent désactivé ne touche plus rien, et son
  partenaire garde alors toute sa commission ;
- un nouveau taux vaut pour les paiements suivants : on prend les conditions
  en vigueur au paiement.

Depuis le 2026-11-29, DEUX SOURCES, chacune avec son taux (et chacun facultatif) :
les abonnements (`evaluer`, jugé au paiement) et la vente de matériel
(`evaluer_vente`, jugée au JOUR DE LA VENTE). La chaîne est la même : la
plateforme doit son taux au partenaire, le partenaire doit sa part à son agent,
l'agent direct est payé par la plateforme. Un taux vide ne rapporte rien sur
cette source ; une part d'agent vide laisse tout au partenaire.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from decimal import ROUND_HALF_UP, Decimal

#: Monté à chaque changement de règle : une évaluation garde la version qui l'a
#: produite, pour qu'on sache sous quelle règle une ligne a été calculée.
REGLES_VERSION = 2

CENT = Decimal('100')


class Issue:
    COMMISSIONNE = 'commissioned'
    HORS_CONTRAT = 'outside_contract'
    PARTENAIRE_FERME = 'partner_inactive'
    AGENT_INACTIF = 'agent_inactive'
    MONTANT_NUL = 'zero_amount'
    HORS_PERIODE = 'outside_period'
    NON_ELIGIBLE = 'not_eligible'


class Source:
    ABONNEMENT = 'subscription'
    MATERIEL = 'equipment'


@dataclass(frozen=True)
class Paiement:
    montant: Decimal
    devise: str
    decimales: int
    paye_le: datetime


@dataclass(frozen=True)
class Conditions:
    """Deux taux et un contrat, en vigueur à partir de ``depuis``.

    ⚠ ``taux_materiel`` est le DERNIER champ : les conditions se construisent
    par position, et l'ajouter ailleurs décalerait le contrat.
    """

    depuis: datetime
    taux: Decimal | None
    debut: date | None = None
    fin: date | None = None
    taux_materiel: Decimal | None = None

    def taux_de(self, source: str) -> Decimal | None:
        return self.taux_materiel if source == Source.MATERIEL else self.taux


@dataclass(frozen=True)
class Fermeture:
    debut: datetime
    fin: datetime | None = None


@dataclass(frozen=True)
class Partenaire:
    id: str
    conditions: tuple[Conditions, ...]
    fermetures: tuple[Fermeture, ...] = ()


@dataclass(frozen=True)
class Agent:
    id: str
    cree_le: datetime
    conditions: tuple[Conditions, ...]
    desactive_le: datetime | None = None


@dataclass(frozen=True)
class Periode:
    """Un rattachement : qui a amené l'établissement, et depuis quand."""

    depuis: datetime
    jusqu_a: datetime | None = None
    partenaire: Partenaire | None = None
    agent: Agent | None = None


@dataclass(frozen=True)
class Vendeur:
    """Qui a vendu un appareil : un partenaire seul, l'agent d'un partenaire
    (les deux), ou un agent direct (l'agent seul)."""

    partenaire: Partenaire | None = None
    agent: Agent | None = None


@dataclass(frozen=True)
class Ligne:
    #: ``None`` : la plateforme doit ; sinon l'identifiant du partenaire qui doit.
    debiteur: str | None
    #: ``('partner', id)`` ou ``('agent', id)``.
    creancier: tuple[str, str]
    assiette: Decimal
    taux: Decimal
    montant: Decimal


@dataclass(frozen=True)
class Verdict:
    issue: str
    lignes: tuple[Ligne, ...] = ()
    regles_version: int = field(default=REGLES_VERSION)


def arrondir(montant: Decimal, decimales: int) -> Decimal:
    """Au plus proche, demi vers le haut, aux décimales de la DEVISE.

    ⚠ Pas à deux décimales d'office : le franc congolais n'en a aucune, et une
    commission de « 1 250,50 FC » désignerait une somme qui n'existe pas.
    """
    return montant.quantize(Decimal(1).scaleb(-decimales), rounding=ROUND_HALF_UP)


def conditions_a(conditions: tuple[Conditions, ...], instant: datetime) -> Conditions | None:
    """Les conditions en vigueur à ``instant``.

    Avant la première ligne, ce sont les PREMIÈRES conditions qui valent : le cas
    ne se produit que par un rattachement rétroactif, où l'admin a voulu compter
    des paiements antérieurs à la création du partenaire. Les bornes du contrat,
    elles, s'appliquent toujours.
    """
    if not conditions:
        return None
    rangees = sorted(conditions, key=lambda c: c.depuis)
    retenue = rangees[0]
    for candidate in rangees:
        if candidate.depuis <= instant:
            retenue = candidate
    return retenue


def dans_le_contrat(conditions: Conditions, jour: date) -> bool:
    """Bornes INCLUSES : le dernier jour du contrat compte encore."""
    if conditions.debut is not None and jour < conditions.debut:
        return False
    if conditions.fin is not None and jour > conditions.fin:
        return False
    return True


def ferme_a(fermetures: tuple[Fermeture, ...], instant: datetime) -> bool:
    return any(
        f.debut <= instant and (f.fin is None or instant < f.fin) for f in fermetures
    )


def agent_actif_a(agent: Agent, instant: datetime) -> bool:
    """L'agent existait et n'était pas désactivé."""
    if instant < agent.cree_le:
        return False
    return agent.desactive_le is None or instant < agent.desactive_le


def evaluer(paiement: Paiement, periode: Periode, *, fuseau: tzinfo) -> Verdict:
    """Le verdict d'un paiement pour un rattachement, et les lignes qu'il ouvre."""
    instant = paiement.paye_le
    if instant < periode.depuis or (periode.jusqu_a is not None and instant >= periode.jusqu_a):
        return Verdict(Issue.HORS_PERIODE)
    jour = instant.astimezone(fuseau).date()

    if periode.partenaire is not None:
        return _pour_un_partenaire(paiement, periode.partenaire, periode.agent, jour, Source.ABONNEMENT)
    if periode.agent is not None:
        return _pour_un_agent_direct(paiement, periode.agent, jour, Source.ABONNEMENT)
    raise ValueError('Un rattachement désigne un partenaire ou un agent.')


def evaluer_vente(vente: Paiement, vendeur: Vendeur, *, fuseau: tzinfo) -> Verdict:
    """Le verdict d'une vente de matériel, et les lignes qu'elle ouvre.

    ``vente.paye_le`` est le JOUR DE LA VENTE (la déclaration, ou la date saisie
    par l'admin), pas l'arrivée de l'argent : c'est le travail du vendeur qui
    compte (décision du 2026-11-29). L'appelant n'évalue qu'une vente RÉGLÉE.
    L'assiette est le total de la vente, le taux celui du matériel.
    """
    jour = vente.paye_le.astimezone(fuseau).date()
    if vendeur.partenaire is not None:
        return _pour_un_partenaire(vente, vendeur.partenaire, vendeur.agent, jour, Source.MATERIEL)
    if vendeur.agent is not None:
        return _pour_un_agent_direct(vente, vendeur.agent, jour, Source.MATERIEL)
    raise ValueError('Une vente désigne un partenaire ou un agent.')


def _pour_un_partenaire(
    paiement: Paiement, partenaire: Partenaire, agent: Agent | None, jour: date, source: str,
) -> Verdict:
    instant = paiement.paye_le
    if ferme_a(partenaire.fermetures, instant):
        return Verdict(Issue.PARTENAIRE_FERME)

    conditions = conditions_a(partenaire.conditions, instant)
    if conditions is None or not dans_le_contrat(conditions, jour):
        return Verdict(Issue.HORS_CONTRAT)
    taux = conditions.taux_de(source)
    if taux is None:
        # Le partenaire ne touche rien sur cette source, donc son agent non plus :
        # la part de l'agent est une part de CE QUE le partenaire touche.
        return Verdict(Issue.NON_ELIGIBLE)

    part_partenaire = arrondir(paiement.montant * taux / CENT, paiement.decimales)
    if part_partenaire <= 0:
        return Verdict(Issue.MONTANT_NUL)

    lignes = [
        Ligne(
            debiteur=None,
            creancier=('partner', partenaire.id),
            assiette=paiement.montant,
            taux=taux,
            montant=part_partenaire,
        )
    ]

    if agent is not None and agent_actif_a(agent, instant):
        conditions_agent = conditions_a(agent.conditions, instant)
        part = conditions_agent.taux_de(source) if conditions_agent is not None else None
        if part is not None:
            # ⚠ Sur le montant DÉJÀ ARRONDI du partenaire : c'est de cette somme
            # que le partenaire paie son agent, et sa marge doit tomber juste.
            part_agent = arrondir(part_partenaire * part / CENT, paiement.decimales)
            if part_agent > 0:
                lignes.append(
                    Ligne(
                        debiteur=partenaire.id,
                        creancier=('agent', agent.id),
                        assiette=part_partenaire,
                        taux=part,
                        montant=part_agent,
                    )
                )
    return Verdict(Issue.COMMISSIONNE, tuple(lignes))


def _pour_un_agent_direct(paiement: Paiement, agent: Agent, jour: date, source: str) -> Verdict:
    instant = paiement.paye_le
    if not agent_actif_a(agent, instant):
        return Verdict(Issue.AGENT_INACTIF)

    conditions = conditions_a(agent.conditions, instant)
    if conditions is None or not dans_le_contrat(conditions, jour):
        return Verdict(Issue.HORS_CONTRAT)
    taux = conditions.taux_de(source)
    if taux is None:
        return Verdict(Issue.NON_ELIGIBLE)

    montant = arrondir(paiement.montant * taux / CENT, paiement.decimales)
    if montant <= 0:
        return Verdict(Issue.MONTANT_NUL)
    return Verdict(
        Issue.COMMISSIONNE,
        (
            Ligne(
                debiteur=None,
                creancier=('agent', agent.id),
                assiette=paiement.montant,
                taux=taux,
                montant=montant,
            ),
        ),
    )
