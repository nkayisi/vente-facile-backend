"""
Qui entre dans l'espace du réseau, et ce que chaque rôle y fait.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN RÔLE PAR ACTION, DÉCLARÉ, ET UNE ACTION NON DÉCLARÉE EST REFUSÉE.         │
│                                                                              │
│ C'est la règle de `HasPermission` des marchands, transposée : chaque vue de  │
│ l'espace déclare `roles_par_action` ({'list': {'partenaire', 'agent'}}), et  │
│ `tests/test_contrat_espace.py` exige qu'aucune action routée n'y manque.     │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ APRÈS LA FIN DU CONTRAT, L'ESPACE EST EN LECTURE SEULE (décision du
2026-11-26), sauf les versements d'un partenaire à ses agents : ce qu'il leur
doit reste dû. Une action d'écriture qui doit rester ouverte le déclare dans
`ecriture_apres_contrat`.
"""
from __future__ import annotations

from dataclasses import dataclass

from rest_framework.permissions import SAFE_METHODS, BasePermission

from .models import FieldAgent, Partner
from .refus import Refus

PARTENAIRE = 'partenaire'
AGENT = 'agent'
TOUS = frozenset({PARTENAIRE, AGENT})


@dataclass(frozen=True)
class Membre:
    role: str
    partenaire: Partner | None
    agent: FieldAgent | None

    @property
    def titulaire(self):
        return self.partenaire if self.role == PARTENAIRE else self.agent

    @property
    def partenaire_de_rattachement(self):
        """Le partenaire dont dépend ce membre : lui-même, ou celui de l'agent."""
        if self.role == PARTENAIRE:
            return self.partenaire
        return self.agent.partner if self.agent.partner_id else None


def membre_de(compte) -> Membre | None:
    if compte is None or not getattr(compte, 'is_authenticated', False):
        return None
    partenaire = Partner.objects.select_related('user').filter(user=compte).first()
    if partenaire is not None:
        return Membre(PARTENAIRE, partenaire, None) if partenaire.closed_at is None else None
    agent = FieldAgent.objects.select_related('user', 'partner__user').filter(user=compte).first()
    if agent is None or agent.deactivated_at is not None or agent.suspended_with_partner:
        return None
    if agent.partner_id and agent.partner.closed_at is not None:
        return None
    return Membre(AGENT, None, agent)


def contrat_echu(membre: Membre) -> bool:
    from .services import conditions_courantes, contrat_termine

    if membre.partenaire_de_rattachement is not None:
        return contrat_termine(membre.partenaire_de_rattachement)
    conditions = conditions_courantes(membre.agent)
    if conditions is None or conditions.contract_end is None:
        return False
    from django.utils import timezone

    return conditions.contract_end < timezone.localdate()


class MembreDuReseau(BasePermission):
    """Un partenaire ouvert ou un agent actif ; pose ``request.membre``."""

    message = "Cet espace est réservé aux partenaires et aux agents de Vente Facile."

    def has_permission(self, request, view):
        membre = membre_de(request.user)
        if membre is None:
            return False
        request.membre = membre
        action = getattr(view, 'action', None) or request.method.lower()
        roles = (getattr(view, 'roles_par_action', {}) or {}).get(action)
        if not roles or membre.role not in roles:
            return False
        if request.method not in SAFE_METHODS and action not in getattr(view, 'ecriture_apres_contrat', ()):
            if contrat_echu(membre):
                raise Refus(
                    'Votre contrat est arrivé à son terme : votre espace est en lecture seule. '
                    'Contactez Vente Facile pour le prolonger.',
                    'contrat_termine', statut=403,
                )
        return True
