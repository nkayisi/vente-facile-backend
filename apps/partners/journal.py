"""
Le journal du module : écrit DANS la transaction de l'acte.

⚠ Jamais par signal : un acte refusé n'écrit rien. Et un acte qui réussit
écrit toujours sa ligne, puisqu'elle vit dans la même transaction que lui.
"""
from apps.core.adresse import adresse_client

from .models import JournalEntry


class Role:
    ADMIN = 'admin'
    PARTENAIRE = 'partenaire'
    AGENT = 'agent'
    SYSTEME = 'systeme'


class Acte:
    PARTENAIRE_CREE = 'partner_create'
    PARTENAIRE_MODIFIE = 'partner_edit'
    PARTENAIRE_CONDITIONS = 'partner_terms'
    PARTENAIRE_FERME = 'partner_close'
    PARTENAIRE_ROUVERT = 'partner_reopen'
    PIECE_DEPOSEE = 'document_upload'
    PIECE_CONSULTEE = 'document_view'
    AGENT_CREE = 'agent_create'
    AGENT_MODIFIE = 'agent_edit'
    AGENT_CONDITIONS = 'agent_terms'
    AGENT_DESACTIVE = 'agent_deactivate'
    CODE_POSE = 'code_set'
    REGLAGES = 'settings_edit'
    RATTACHEMENT = 'attribution_create'
    CORRECTION = 'attribution_correct'
    VERSEMENT = 'payout_create'
    VERSEMENT_ANNULE = 'payout_cancel'
    ANOMALIE_RESOLUE = 'anomaly_resolve'
    INSCRIPTION_VENDEUR = 'vendor_register'
    OBJECTIF = 'objective_set'
    PROSPECT_CREE = 'prospect_create'
    PROSPECT_MODIFIE = 'prospect_edit'
    PROSPECT_CONVERTI = 'prospect_convert'
    DEMANDE_VERSEMENT = 'payout_request'
    DEMANDE_ANNULEE = 'payout_request_cancel'
    DEMANDE_REGLEE = 'payout_request_settle'
    DEMANDE_REFUSEE = 'payout_request_refuse'
    MATERIEL_CREE = 'equipment_item_create'
    MATERIEL_MODIFIE = 'equipment_item_edit'
    MATERIEL_PRIX = 'equipment_price_set'
    STOCK_REMIS = 'equipment_stock_issue'
    STOCK_REPRIS = 'equipment_stock_return'
    STOCK_TRANSFERE = 'equipment_stock_transfer'
    STOCK_AJUSTE = 'equipment_stock_adjust'
    VENTE_DECLAREE = 'equipment_sale_declare'
    VENTE_ENREGISTREE = 'equipment_sale_record'
    VENTE_ENCAISSEE = 'equipment_sale_collect'
    VENTE_ANNULEE = 'equipment_sale_cancel'
    VENTE_ACHETEUR = 'equipment_sale_buyer'
    PAIEMENT_MATERIEL = 'equipment_payment_initiate'


def consigner(
    *, acteur, role, action, cible_type, cible=None, avant=None, apres=None,
    motif='', request=None,
):
    return JournalEntry.objects.create(
        actor=acteur if getattr(acteur, 'pk', None) else None,
        actor_email=getattr(acteur, 'email', '') or '',
        actor_role=role,
        action=action,
        target_type=cible_type,
        target_id=str(cible.pk) if cible is not None else '',
        target_repr=str(cible)[:255] if cible is not None else '',
        before=avant,
        after=apres,
        reason=motif or '',
        ip_address=adresse_client(request) if request is not None else None,
    )


def ecart(avant: dict, apres: dict):
    """`(avant, après)` pour les seuls champs qui changent, en texte."""
    a, b = {}, {}
    for cle, valeur in apres.items():
        ancienne = avant.get(cle)
        if ancienne != valeur:
            a[cle] = None if ancienne is None else str(ancienne)
            b[cle] = None if valeur is None else str(valeur)
    return a, b
