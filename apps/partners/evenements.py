"""
Les événements montrés dans l'espace d'un partenaire ou d'un agent.

Rien n'est envoyé hors de la plateforme (décision du 2026-11-26) : une liste et
une pastille dans l'espace. Une clé de dédoublonnage par événement : une tâche
qui repasse, ou un rattrapage, ne fait pas sonner deux fois.
"""
from .models import PartnerEvent


def signaler(destinataire, genre, cle, **charge) -> bool:
    """Crée l'événement s'il n'existe pas encore ; rend vrai s'il vient de naître."""
    if destinataire is None:
        return False
    _, cree = PartnerEvent.objects.get_or_create(
        recipient=destinataire, kind=genre, dedup_key=str(cle)[:100],
        defaults={'payload': charge},
    )
    return cree


def destinataires(*, partenaire=None, agent=None):
    """Le titulaire du code et, pour l'agent d'un partenaire, ce partenaire."""
    comptes = []
    if agent is not None:
        comptes.append(agent.user)
        if agent.partner_id is not None:
            comptes.append(agent.partner.user)
    elif partenaire is not None:
        comptes.append(partenaire.user)
    return comptes


def essais_qui_expirent(*, jours=3, maintenant=None) -> int:
    """Prévient le réseau d'un essai qui se termine sous ``jours`` jours.

    Une seule fois par essai (la date de fin est dans la clé) : un essai
    prolongé par l'administration est un nouvel essai, et se signale à nouveau.
    """
    from datetime import timedelta

    from django.utils import timezone

    from apps.subscriptions.models import Subscription

    from .models import Attribution

    maintenant = maintenant or timezone.now()
    ouvertes = Attribution.objects.filter(valid_to__isnull=True).select_related(
        'partner__user', 'agent__user', 'agent__partner__user',
    )
    par_organisation = {a.organization_id: a for a in ouvertes}
    if not par_organisation:
        return 0
    essais = Subscription.objects.filter(
        organization_id__in=par_organisation,
        status=Subscription.Status.TRIAL,
        trial_end__gt=maintenant,
        trial_end__lte=maintenant + timedelta(days=jours),
    ).select_related('organization')
    signales = 0
    for essai in essais:
        attribution = par_organisation[essai.organization_id]
        cle = f'{essai.organization_id}:{timezone.localtime(essai.trial_end).date().isoformat()}'
        for compte in destinataires(partenaire=attribution.partner, agent=attribution.agent):
            cree = signaler(
                compte, PartnerEvent.Kind.TRIAL_EXPIRING, cle,
                organization_id=str(essai.organization_id), organization=essai.organization.name,
                trial_end=timezone.localtime(essai.trial_end).date().isoformat(),
            )
            signales += int(cree)
    return signales
