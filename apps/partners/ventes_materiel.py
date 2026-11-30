"""
Les ventes de matériel : déclarer, encaisser, enregistrer, annuler.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE VENTE NE PORTE QUE DES APPAREILS DÉTENUS, AU PRIX DU CATALOGUE.          │
│                                                                              │
│ Le vendeur choisit des ARTICLES et des NOMBRES d'appareils ; il ne saisit    │
│ jamais un prix. Le total vient du catalogue, chaque ligne le FIGE, et le     │
│ stock sort DÈS LA DÉCLARATION : un appareil déclaré vendu ne peut plus être  │
│ ni revendu, ni transféré, ni repris.                                         │
└──────────────────────────────────────────────────────────────────────────────┘

Deux chemins pour l'argent, et ils se rejoignent dans `confirmer` :

- l'administration ENCAISSE les espèces que le vendeur rapporte (une vente déjà
  déclarée), ou ENREGISTRE d'un geste une vente faite hors de l'espace ;
- le vendeur ou son partenaire la RÈGLE par Mobile Money depuis l'espace
  (`paiements_materiel`).

⚠ L'ARGENT ENCAISSÉ PRIME : une confirmation n'est jamais refusée par une
commission impossible à calculer (voir `evaluation_materiel`).

⚠ Une vente annulée REND le stock au vendeur (``sale_cancel``). Une vente
CONFIRMÉE ne s'annule que par l'administration, motif à l'appui : c'est un
remboursement, ses commissions sont contrepassées dans le mois courant.
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import catalogue, stock
from .evaluation_materiel import contrepasser, evaluer_sans_risque
from .journal import Acte, Role, consigner
from .models import (
    Attribution, EquipmentItem, EquipmentPayment, EquipmentSale, EquipmentSaleLine, EquipmentSequence,
    EquipmentStockMovement,
)
from .refus import Refus

ROLES_VENDEUR = (Role.PARTENAIRE, Role.AGENT)


# ----------------------------------------------------------------------------- numéros


def numero_suivant() -> str:
    """``VM-2026-00042`` : un compteur par année du jour de Kinshasa, sous verrou."""
    annee = timezone.localdate().year
    try:
        with transaction.atomic():
            EquipmentSequence.objects.get_or_create(year=annee)
    except IntegrityError:
        pass  # né à l'instant dans une autre transaction : on le verrouille ci-dessous
    compteur = EquipmentSequence.objects.select_for_update().get(year=annee)
    compteur.last_value += 1
    compteur.save(update_fields=['last_value'])
    return f'VM-{annee}-{compteur.last_value:05d}'


# ----------------------------------------------------------------------------- lectures


def _vendeur(*, partenaire=None, agent=None):
    if (partenaire is None) == (agent is None):
        raise Refus('Désignez le partenaire OU l\'agent qui a vendu.', 'vendeur_invalide')
    partenaire, agent = stock.verrouiller_detenteur(partenaire=partenaire, agent=agent)
    return partenaire, agent


def _acheteur(*, partenaire, agent, organisation_id, nom, telephone):
    """Une boutique du vendeur, ou un client libre (nom ET téléphone).

    ⚠ Le vendeur ne choisit jamais une boutique hors des siennes : il ne voit pas
    les établissements de la plateforme. L'administration lie l'acheteur ensuite.
    """
    if organisation_id:
        siennes = Attribution.objects.filter(valid_to__isnull=True, organization_id=organisation_id)
        siennes = siennes.filter(partner=partenaire) if partenaire is not None else siennes.filter(agent=agent)
        rattachement = siennes.select_related('organization').first()
        if rattachement is None:
            raise Refus("Cette boutique n'est pas l'une des vôtres.", 'boutique_etrangere')
        return rattachement.organization, '', ''
    nom = (nom or '').strip()
    telephone = (telephone or '').strip()
    if not nom:
        raise Refus("Indiquez le nom de l'acheteur, ou choisissez l'une de vos boutiques.", 'acheteur_requis')
    if sum(c.isdigit() for c in telephone) < 8:
        raise Refus("Indiquez le téléphone de l'acheteur.", 'telephone_requis')
    return None, nom[:255], telephone[:30]


def _lignes(demandees, devise):
    """``[{'item': id, 'units': n}]`` → ``[(article, unités, prix)]``, au prix du catalogue."""
    if not demandees:
        raise Refus('Ajoutez au moins un article.', 'aucun_article')
    par_article = {}
    for demande in demandees:
        identifiant = str(demande.get('item') or '')
        if identifiant in par_article:
            raise Refus('Un même article figure deux fois : regroupez ses appareils.', 'article_en_double')
        par_article[identifiant] = stock.entier(demande.get('units'))
    articles = {str(a.pk): a for a in EquipmentItem.objects.filter(pk__in=list(par_article))}
    if len(articles) != len(par_article):
        raise Refus("Un article demandé n'existe pas.", 'article_inconnu')
    prix = catalogue.prix_par_article(list(articles.values()), devise)
    lignes = []
    for identifiant, unites in par_article.items():
        article = articles[identifiant]
        if article.pk not in prix:
            raise Refus(
                f"« {article.name} » n'a pas de prix en {devise} : il ne se vend pas dans cette devise.",
                'sans_prix', item=identifiant,
            )
        lignes.append((article, unites, prix[article.pk]))
    return sorted(lignes, key=lambda l: l[0].name)


def _total(lignes, quantum) -> Decimal:
    """Le total d'une vente : la somme des lignes, aux décimales de la devise.
    Le seul calcul, pour l'aperçu comme pour la vente."""
    return sum((Decimal(unites) * prix for _, unites, prix in lignes), Decimal('0')).quantize(quantum)


def _decimales(devise):
    from apps.core.exports import currency_decimals

    return currency_decimals(devise)


def _instantane(vente: EquipmentSale) -> dict:
    return {
        'number': vente.number,
        'status': vente.status,
        'currency': vente.currency,
        'total': str(vente.total),
        'lines': [
            {'item': l.item.name, 'units': l.units, 'unit_price': str(l.unit_price)}
            for l in vente.lines.select_related('item')
        ],
        'buyer': vente.buyer_organization.name if vente.buyer_organization_id else vente.buyer_name,
    }


def _creer(
    *, partenaire, agent, lignes, devise, organisation_id, nom, telephone, note, vendu_le,
    par, role,
) -> EquipmentSale:
    """La vente, ses lignes à prix figé, et la sortie du stock. Vendeur verrouillé."""
    devise = catalogue._devise(devise)
    acheteur, nom, telephone = _acheteur(
        partenaire=partenaire, agent=agent, organisation_id=organisation_id, nom=nom, telephone=telephone,
    )
    lignes = _lignes(lignes, devise)
    decimales = _decimales(devise)
    quantum = Decimal(1).scaleb(-decimales)
    total = _total(lignes, quantum)
    vente = EquipmentSale.objects.create(
        number=numero_suivant(), seller_partner=partenaire, seller_agent=agent,
        buyer_organization=acheteur, buyer_name=nom, buyer_phone=telephone,
        currency=devise, decimals=decimales, total=total, sold_at=vendu_le,
        declared_by=par, declared_by_role=role, note=(note or '').strip(),
    )
    for article, unites, prix in lignes:
        EquipmentSaleLine.objects.create(
            sale=vente, item=article, units=unites, unit_price=prix,
            line_total=(Decimal(unites) * prix).quantize(quantum),
        )
        stock.mouvementer(
            article=article, partenaire=partenaire, agent=agent, unites=-unites,
            genre=EquipmentStockMovement.Kind.SALE, par=par, role=role, vente=vente,
        )
    return vente


def _actif(partenaire, agent):
    if partenaire is not None and partenaire.closed_at is not None:
        raise Refus('Ce partenaire est fermé : il ne vend plus.', 'compte_ferme')
    if agent is not None and not agent.is_active:
        raise Refus('Cet agent est désactivé : il ne vend plus.', 'compte_ferme')


# ----------------------------------------------------------------------------- gestes


@transaction.atomic
def declarer(
    *, partenaire=None, agent=None, lignes, devise, organisation_id=None, nom='', telephone='',
    note='', par, role, request=None,
) -> EquipmentSale:
    """Le vendeur déclare une vente depuis son espace ; l'argent reste à régler.

    ⚠ L'instant jugé est posé par le SERVEUR : un vendeur ne date pas sa vente,
    sinon il choisirait le jour où son taux était le plus haut.
    """
    if role not in ROLES_VENDEUR:
        raise Refus('Seul le vendeur déclare une vente.', 'role_invalide', statut=403)
    partenaire, agent = _vendeur(partenaire=partenaire, agent=agent)
    _actif(partenaire, agent)
    vente = _creer(
        partenaire=partenaire, agent=agent, lignes=lignes, devise=devise, organisation_id=organisation_id,
        nom=nom, telephone=telephone, note=note, vendu_le=timezone.now(), par=par, role=role,
    )
    consigner(
        acteur=par, role=role, action=Acte.VENTE_DECLAREE, cible_type='equipment_sale', cible=vente,
        apres=_instantane(vente), request=request,
    )
    return vente


def _paiement_en_attente(vente: EquipmentSale) -> bool:
    return EquipmentPayment.objects.filter(sale=vente, status=EquipmentPayment.Status.PENDING).exists()


def confirmer(vente: EquipmentSale, *, canal, par=None, reference='', maintenant=None) -> EquipmentSale:
    """L'argent est arrivé : la vente est réglée, sa commission s'écrit.

    ⚠ À appeler sous le verrou de la vente, statut déjà vérifié. L'évaluation
    vit dans un point de sauvegarde : son échec ne défait PAS la confirmation.
    """
    vente.status = EquipmentSale.Status.CONFIRMED
    vente.channel = canal
    vente.confirmed_at = maintenant or timezone.now()
    vente.confirmed_by = par if getattr(par, 'pk', None) else None
    vente.cash_reference = (reference or '').strip()[:100]
    vente.save(update_fields=[
        'status', 'channel', 'confirmed_at', 'confirmed_by', 'cash_reference', 'updated_at',
    ])
    evaluer_sans_risque(vente.pk)
    vente.refresh_from_db()
    return vente


def verrouiller(vente) -> EquipmentSale:
    return (
        EquipmentSale.objects.select_for_update(of=('self',))
        .select_related('seller_partner__user', 'seller_agent__user', 'seller_agent__partner__user')
        .get(pk=getattr(vente, 'pk', vente))
    )


@transaction.atomic
def encaisser(vente, *, reference='', note='', par, request=None) -> EquipmentSale:
    """L'administration reçoit les espèces d'une vente DÉCLARÉE."""
    vente = verrouiller(vente)
    if vente.status == EquipmentSale.Status.CONFIRMED:
        raise Refus('Cette vente est déjà réglée.', 'vente_deja_reglee')
    if vente.status == EquipmentSale.Status.CANCELLED:
        raise Refus('Cette vente est annulée.', 'vente_annulee')
    if _paiement_en_attente(vente):
        raise Refus(
            "Un paiement Mobile Money est en cours pour cette vente : attendez sa réponse avant d'encaisser.",
            'paiement_en_cours',
        )
    if note:
        vente.note = '\n'.join(filter(None, [vente.note, note.strip()]))
        vente.save(update_fields=['note', 'updated_at'])
    vente = confirmer(vente, canal=EquipmentSale.Channel.ADMIN_CASH, par=par, reference=reference)
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.VENTE_ENCAISSEE, cible_type='equipment_sale', cible=vente,
        apres={'number': vente.number, 'total': str(vente.total), 'currency': vente.currency,
               'reference': vente.cash_reference},
        request=request,
    )
    return vente


def _instant_de_vente(jour: date | None, vendeur) -> datetime:
    """La date saisie par l'administration, ramenée à un instant.

    Aujourd'hui (ou rien) : maintenant. Un jour passé : midi à Kinshasa, jamais
    avant la création du vendeur. Le JOUR seul compte pour le jugement.
    """
    maintenant = timezone.now()
    aujourd_hui = timezone.localdate()
    if jour is None or jour == aujourd_hui:
        return maintenant
    if jour > aujourd_hui:
        raise Refus('La date de vente ne peut pas être dans le futur.', 'date_future')
    if jour < timezone.localtime(vendeur.created_at).date():
        raise Refus("Le vendeur n'existait pas encore à cette date.", 'date_avant_vendeur')
    instant = timezone.make_aware(datetime.combine(jour, time(12, 0)))
    return max(instant, vendeur.created_at)


@transaction.atomic
def enregistrer(
    *, partenaire=None, agent=None, lignes, devise, organisation_id=None, nom='', telephone='',
    vendu_le: date | None = None, reference='', note='', par, request=None,
) -> EquipmentSale:
    """L'administration enregistre d'un geste une vente faite hors de l'espace,
    dont elle reçoit l'argent. Les appareils doivent être DÉTENUS par le vendeur.

    ⚠ Un vendeur fermé ou désactivé peut encore voir enregistrer une vente faite
    AVANT : c'est le jour de la vente qui juge s'il touche, pas celui-ci.
    """
    partenaire, agent = _vendeur(partenaire=partenaire, agent=agent)
    vendeur = partenaire if partenaire is not None else agent
    instant = _instant_de_vente(vendu_le, vendeur)
    vente = _creer(
        partenaire=partenaire, agent=agent, lignes=lignes, devise=devise, organisation_id=organisation_id,
        nom=nom, telephone=telephone, note=note, vendu_le=instant, par=par, role=Role.ADMIN,
    )
    vente = confirmer(vente, canal=EquipmentSale.Channel.ADMIN_CASH, par=par, reference=reference)
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.VENTE_ENREGISTREE, cible_type='equipment_sale', cible=vente,
        apres={**_instantane(vente), 'sold_on': timezone.localtime(vente.sold_at).date().isoformat(),
               'reference': vente.cash_reference},
        request=request,
    )
    return vente


def du_reseau_du_vendeur(vente: EquipmentSale, *, partenaire=None, agent=None) -> bool:
    """Le vendeur lui-même, ou le partenaire de l'agent qui a vendu.

    ⚠ LE SEUL ÉNONCÉ de cette règle : annuler et régler une vente s'y adossent
    tous deux, et deux copies finiraient par ne plus désigner les mêmes ventes.
    """
    if agent is not None:
        return vente.seller_agent_id == agent.pk
    if partenaire is not None:
        return vente.seller_partner_id == partenaire.pk or (
            vente.seller_agent_id is not None and vente.seller_agent.partner_id == partenaire.pk
        )
    return False


def peut_annuler(vente: EquipmentSale, *, role, partenaire=None, agent=None) -> bool:
    """Le vendeur, son partenaire, ou l'administration ; une vente RÉGLÉE,
    l'administration seule."""
    if vente.status == EquipmentSale.Status.CANCELLED:
        return False
    if role == Role.ADMIN:
        return True
    if vente.status != EquipmentSale.Status.AWAITING_PAYMENT:
        return False
    return du_reseau_du_vendeur(vente, partenaire=partenaire, agent=agent)


@transaction.atomic
def annuler(vente, *, motif, par, role, partenaire=None, agent=None, request=None) -> EquipmentSale:
    """Annule une vente et REND ses appareils au vendeur.

    Une vente RÉGLÉE (un remboursement) : l'administration seule, et ses
    commissions sont contrepassées dans le mois courant.
    """
    motif = (motif or '').strip()
    if len(motif) < 5:
        raise Refus("Dites pourquoi la vente est annulée : la raison ne se devine pas.", 'motif_requis')
    vente = verrouiller(vente)
    if vente.status == EquipmentSale.Status.CANCELLED:
        raise Refus('Cette vente est déjà annulée.', 'vente_annulee')
    if vente.status == EquipmentSale.Status.CONFIRMED and role != Role.ADMIN:
        raise Refus(
            "Cette vente est réglée : seule l'administration peut l'annuler.", 'vente_deja_reglee', statut=403,
        )
    if not peut_annuler(vente, role=role, partenaire=partenaire, agent=agent):
        raise Refus("Cette vente n'est pas l'une des vôtres.", 'vente_etrangere', statut=404)
    if _paiement_en_attente(vente):
        raise Refus(
            "Un paiement Mobile Money est en cours pour cette vente : attendez sa réponse avant de l'annuler.",
            'paiement_en_cours',
        )
    etait_reglee = vente.status == EquipmentSale.Status.CONFIRMED
    # Le vendeur d'abord (puis son partenaire), dans l'ordre de `stock`.
    stock.verrouiller_detenteur(partenaire=vente.seller_partner, agent=vente.seller_agent)
    for ligne in vente.lines.select_related('item'):
        stock.mouvementer(
            article=ligne.item, partenaire=vente.seller_partner, agent=vente.seller_agent, unites=ligne.units,
            genre=EquipmentStockMovement.Kind.SALE_CANCEL, par=par, role=role, vente=vente, motif=motif,
        )
    contrepassees = contrepasser(vente) if etait_reglee else 0
    vente.status = EquipmentSale.Status.CANCELLED
    vente.cancelled_at = timezone.now()
    vente.cancelled_by = par if getattr(par, 'pk', None) else None
    vente.cancelled_by_role = role
    vente.cancel_reason = motif
    vente.save(update_fields=[
        'status', 'cancelled_at', 'cancelled_by', 'cancelled_by_role', 'cancel_reason', 'updated_at',
    ])
    consigner(
        acteur=par, role=role, action=Acte.VENTE_ANNULEE, cible_type='equipment_sale', cible=vente,
        apres={'number': vente.number, 'was_settled': etait_reglee, 'reversed_lines': contrepassees},
        motif=motif, request=request,
    )
    return vente


@transaction.atomic
def lier_acheteur(vente, *, organisation, par, request=None) -> EquipmentSale:
    """L'administration rattache l'acheteur à un établissement de la plateforme.

    Ne change rien aux commissions : c'est le VENDEUR qui touche.
    """
    vente = verrouiller(vente)
    if organisation is None and not vente.buyer_name:
        # Une vente faite à l'une des boutiques du vendeur n'a pas d'autre acheteur :
        # retirer le lien la laisserait sans personne (et la base le refuserait).
        raise Refus("Cette vente n'a pas d'autre acheteur que cet établissement : liez-en un autre.", 'acheteur_requis')
    avant = vente.buyer_organization.name if vente.buyer_organization_id else vente.buyer_name
    vente.buyer_organization = organisation
    vente.save(update_fields=['buyer_organization', 'updated_at'])
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.VENTE_ACHETEUR, cible_type='equipment_sale', cible=vente,
        avant={'buyer': avant}, apres={'buyer': organisation.name if organisation else None}, request=request,
    )
    return vente


def apercu(*, partenaire=None, agent=None, lignes, devise, vendu_le: date | None = None):
    """Ce qu'une vente rapporterait, SANS rien écrire : l'administration le lit
    avant d'enregistrer. Rend ``(total, verdict)``."""
    from .evaluation_materiel import juger

    if (partenaire is None) == (agent is None):
        raise Refus('Désignez le partenaire OU l\'agent qui a vendu.', 'vendeur_invalide')
    devise = catalogue._devise(devise)
    lignes = _lignes(lignes, devise)
    decimales = _decimales(devise)
    total = _total(lignes, Decimal(1).scaleb(-decimales))
    vendeur = partenaire if partenaire is not None else agent
    fictive = EquipmentSale(
        seller_partner=partenaire, seller_agent=agent, currency=devise, decimals=decimales, total=total,
        sold_at=_instant_de_vente(vendu_le, vendeur),
    )
    return total, juger(fictive)

