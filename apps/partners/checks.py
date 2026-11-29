"""
Contrôles au démarrage du module.

⚠ UN FAUX RAPPEL DE L'OPÉRATEUR VAUDRAIT DE L'ARGENT. `moko_callback` est
ouvert à tous (`AllowAny`) et ne vérifie son jeton que si `MOKO_CALLBACK_SECRET`
est posé. Tant qu'un paiement confirmé ne rapportait qu'un abonnement, c'était
une dette de sécurité ; avec le parrainage, un « paiement réussi » forgé
rapporterait une commission à un partenaire. Hors `DEBUG`, allumer le module
sans ce secret est donc une ERREUR, pas un avertissement.
"""
from django.conf import settings
from django.core.checks import Error, register

from .interrupteur import actif


@register()
def secret_du_rappel_moko(app_configs, **kwargs):
    if not actif() or settings.DEBUG:
        return []
    if getattr(settings, 'MOKO_CALLBACK_SECRET', ''):
        return []
    return [
        Error(
            'Le parrainage est allumé sans MOKO_CALLBACK_SECRET.',
            hint=(
                'Posez MOKO_CALLBACK_SECRET avant PARTNERS_ENABLED=true : sans lui, '
                'un faux rappel de paiement rapporterait une commission.'
            ),
            id='partners.E001',
        )
    ]
