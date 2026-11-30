"""
Le stock CONFIÉ : quels appareils chaque partenaire et chaque agent détient.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UNE VENTE NE PORTE QUE DES APPAREILS DÉTENUS, ET LE STOCK N'EST JAMAIS       │
│ NÉGATIF.                                                                     │
│                                                                              │
│ C'est le second verrou contre la fraude, avec le prix figé du catalogue :    │
│ personne ne déclare vendu un appareil qu'on ne lui a pas remis. Le solde     │
│ (`EquipmentHolding`) se tient dans la MÊME transaction que chaque ligne du   │
│ grand livre (`EquipmentStockMovement`), et c'est la BASE qui refuse un solde │
│ négatif (CHECK). Le refus nommé d'ici n'en est que la phrase.                │
└──────────────────────────────────────────────────────────────────────────────┘

Deux niveaux, comme les commissions :

- l'administration REMET et REPREND aux partenaires et aux agents directs ;
- le partenaire REDISTRIBUE à ses agents et les REPREND, depuis son espace.

⚠ L'administration ne remet jamais directement à l'agent d'un partenaire : c'est
le partenaire qui répond de ce qu'il confie. Elle ne le reprend à sa place que
« pour le compte » (``on_behalf``), quand le partenaire est fermé ou l'agent
désactivé : sans cela, les appareils d'un agent parti resteraient bloqués.

⚠ VERROUS : le partenaire PUIS l'agent, l'ordre de `services.fermer_partenaire`.
Deux ordres différents sur les mêmes lignes, c'est un interblocage.
"""
from __future__ import annotations

import uuid

from django.db import transaction

from .journal import Acte, Role, consigner
from .models import EquipmentHolding, EquipmentItem, EquipmentStockMovement, FieldAgent, Partner
from .refus import Refus


def _filtre(partenaire=None, agent=None) -> dict:
    if (partenaire is None) == (agent is None):
        raise Refus('Désignez un partenaire OU un agent.', 'detenteur_invalide')
    return {'holder_partner': partenaire} if partenaire is not None else {'holder_agent': agent}


#: Au-delà, une faute de frappe plus qu'un geste réel. ⚠ Le miroir de
#: `MAXIMUM` dans `frontend/lib/parrainage/materiel.ts` : sans borne, « 10 »
#: tapé « 10000000000 » dépassait la colonne entière, et le total d'une vente
#: ses quatorze chiffres, d'où une erreur 500 au lieu d'un refus nommé.
MAXIMUM = 100_000


def entier(saisie, *, signe=False) -> int:
    """Un nombre d'appareils : un ENTIER, jamais une fraction d'appareil.

    ⚠ ``"1.5"`` et ``"2,0"`` sont refusés, pas arrondis : deviner ferait sortir
    du stock un nombre que personne n'a demandé.
    """
    if isinstance(saisie, bool):
        saisie = None
    if isinstance(saisie, int):
        valeur = saisie
    else:
        texte = str(saisie if saisie is not None else '').strip()
        corps = texte[1:] if signe and texte.startswith('-') else texte
        if not (corps.isascii() and corps.isdigit()):
            raise Refus("Indiquez un nombre entier d'appareils.", 'nombre_illisible')
        valeur = int(texte)
    if not signe and valeur <= 0:
        raise Refus("Le nombre d'appareils doit être positif.", 'nombre_illisible')
    if abs(valeur) > MAXIMUM:
        raise Refus('Ce nombre paraît trop grand : vérifiez la saisie.', 'nombre_illisible')
    return valeur


def accord(n: int, singulier: str, pluriel: str) -> str:
    return singulier if abs(n) < 2 else pluriel


def phrase_appareils(n: int) -> str:
    return f'{n} {accord(n, "appareil", "appareils")}'


def verrouiller_partenaire(partenaire: Partner) -> Partner:
    return Partner.objects.select_for_update().select_related('user').get(pk=partenaire.pk)


def verrouiller_agent(agent: FieldAgent) -> FieldAgent:
    return (
        FieldAgent.objects.select_for_update(of=('self',))
        .select_related('user', 'partner__user')
        .get(pk=agent.pk)
    )


def verrouiller_detenteur(*, partenaire=None, agent=None):
    """Verrouille le détenteur, et pour l'agent d'un partenaire, ce partenaire D'ABORD.

    ⚠ UN ET UN SEUL DÉTENTEUR, vérifié ICI et non plus loin : sans détenteur,
    ``agent.partner_id`` levait une erreur 500 ; avec les deux, l'agent était
    ignoré en silence et les appareils allaient au partenaire.
    """
    _filtre(partenaire, agent)
    if partenaire is not None:
        return verrouiller_partenaire(partenaire), None
    if agent.partner_id is not None:
        verrouiller_partenaire(agent.partner)
    return None, verrouiller_agent(agent)


def detenu(article: EquipmentItem, *, partenaire=None, agent=None) -> int:
    ligne = EquipmentHolding.objects.filter(item=article, **_filtre(partenaire, agent)).first()
    return 0 if ligne is None else ligne.units


def mouvementer(
    *, article, partenaire=None, agent=None, unites: int, genre, par, role,
    motif='', vente=None, groupe=None, pour_le_compte=False,
) -> EquipmentStockMovement:
    """Une ligne du grand livre ET le solde qu'elle change, ensemble.

    ⚠ À appeler DANS la transaction de l'acte, détenteur déjà verrouillé. C'est
    le seul endroit qui écrit un `EquipmentHolding`.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('mouvementer() exige une transaction ouverte.')
    filtre = _filtre(partenaire, agent)
    if unites == 0:
        raise Refus("Le nombre d'appareils doit être positif.", 'nombre_illisible')
    ligne, _ = EquipmentHolding.objects.select_for_update().get_or_create(item=article, **filtre)
    apres = ligne.units + unites
    if apres < 0:
        titulaire = partenaire if partenaire is not None else agent
        raise Refus(
            f"{titulaire} ne détient que {phrase_appareils(ligne.units)} « {article.name} » "
            f"(demandé : {abs(unites)}).",
            'stock_insuffisant', item=str(article.pk), held=ligne.units, requested=abs(unites),
        )
    ligne.units = apres
    ligne.save(update_fields=['units', 'updated_at'])
    return EquipmentStockMovement.objects.create(
        item=article, units=unites, balance_after=apres, kind=genre, group_id=groupe, sale=vente,
        reason=motif or '', recorded_by=par if getattr(par, 'pk', None) else None,
        recorded_by_role=role, on_behalf=pour_le_compte, **filtre,
    )


def _article(article: EquipmentItem, *, exige_actif=False) -> EquipmentItem:
    article = EquipmentItem.objects.get(pk=article.pk)
    if exige_actif and not article.is_active:
        raise Refus("Cet article est retiré du catalogue : il ne se remet plus.", 'article_retire')
    return article


def _instantane(mouvement: EquipmentStockMovement) -> dict:
    return {
        'item': mouvement.item.name,
        'units': mouvement.units,
        'balance_after': mouvement.balance_after,
        'holder': 'partner' if mouvement.holder_partner_id else 'agent',
        'holder_id': str(mouvement.holder_partner_id or mouvement.holder_agent_id),
    }


@transaction.atomic
def remettre(article, *, partenaire=None, agent=None, unites, motif='', par, request=None):
    """L'administration remet des appareils à un partenaire ou à un agent DIRECT."""
    unites = entier(unites)
    article = _article(article, exige_actif=True)
    partenaire, agent = verrouiller_detenteur(partenaire=partenaire, agent=agent)
    if partenaire is not None and partenaire.closed_at is not None:
        raise Refus('Ce partenaire est fermé : on ne lui remet plus rien.', 'compte_ferme')
    if agent is not None:
        if not agent.is_direct:
            raise Refus(
                "Remettez les appareils à son partenaire : c'est lui qui les confie à ses agents.",
                'agent_d_un_partenaire',
            )
        if not agent.is_active:
            raise Refus('Cet agent est désactivé : on ne lui remet plus rien.', 'compte_ferme')
    mouvement = mouvementer(
        article=article, partenaire=partenaire, agent=agent, unites=unites,
        genre=EquipmentStockMovement.Kind.ISSUE, par=par, role=Role.ADMIN, motif=motif,
    )
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.STOCK_REMIS, cible_type='equipment_stock',
        cible=partenaire or agent, apres=_instantane(mouvement), motif=motif, request=request,
    )
    from .evenements import signaler
    from .models import PartnerEvent

    signaler(
        (partenaire or agent).user, PartnerEvent.Kind.STOCK_RECEIVED, mouvement.pk,
        item=article.name, units=unites,
    )
    return mouvement


@transaction.atomic
def reprendre(article, *, partenaire=None, agent=None, unites, motif='', par, request=None):
    """L'administration reprend des appareils.

    À un partenaire ou à un agent direct, toujours ; à l'agent d'un partenaire,
    seulement « pour le compte » de ce partenaire, s'il est fermé ou l'agent
    désactivé.
    """
    unites = entier(unites)
    article = _article(article)
    partenaire, agent = verrouiller_detenteur(partenaire=partenaire, agent=agent)
    pour_le_compte = False
    if agent is not None and not agent.is_direct:
        if agent.partner.closed_at is None and agent.deactivated_at is None:
            raise Refus(
                "C'est son partenaire qui reprend les appareils de cet agent.", 'agent_d_un_partenaire',
            )
        pour_le_compte = True
    mouvement = mouvementer(
        article=article, partenaire=partenaire, agent=agent, unites=-unites,
        genre=EquipmentStockMovement.Kind.RETURN, par=par, role=Role.ADMIN, motif=motif,
        pour_le_compte=pour_le_compte,
    )
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.STOCK_REPRIS, cible_type='equipment_stock',
        cible=partenaire or agent, apres={**_instantane(mouvement), 'on_behalf': pour_le_compte},
        motif=motif, request=request,
    )
    return mouvement


class Sens:
    VERS_AGENT = 'to_agent'
    VERS_PARTENAIRE = 'to_partner'


@transaction.atomic
def transferer(article, *, partenaire: Partner, agent: FieldAgent, unites, sens, motif='', par, request=None):
    """Entre un partenaire et SON agent, dans un sens ou dans l'autre.

    ⚠ Reprendre à un agent désactivé reste permis : c'est précisément le moment
    où le partenaire doit récupérer ses appareils. Lui en confier ne l'est plus.
    """
    if sens not in (Sens.VERS_AGENT, Sens.VERS_PARTENAIRE):
        raise Refus('Choisissez le sens du transfert.', 'sens_invalide')
    unites = entier(unites)
    article = _article(article)
    partenaire = verrouiller_partenaire(partenaire)
    agent = verrouiller_agent(agent)
    if agent.partner_id != partenaire.pk:
        raise Refus("Cet agent n'est pas l'un des vôtres.", 'agent_etranger', statut=404)
    if sens == Sens.VERS_AGENT and not agent.is_active:
        raise Refus('Cet agent est désactivé : on ne lui confie plus rien.', 'compte_ferme')
    if partenaire.closed_at is not None:
        raise Refus('Ce partenaire est fermé.', 'compte_ferme')
    groupe = uuid.uuid4()
    signe = 1 if sens == Sens.VERS_AGENT else -1
    # La sortie D'ABORD : c'est elle qui peut manquer de stock, et l'entrée
    # n'a pas à être écrite pour rien.
    if signe > 0:
        sortie = mouvementer(
            article=article, partenaire=partenaire, unites=-unites, genre=EquipmentStockMovement.Kind.TRANSFER,
            par=par, role=Role.PARTENAIRE, motif=motif, groupe=groupe,
        )
        entree = mouvementer(
            article=article, agent=agent, unites=unites, genre=EquipmentStockMovement.Kind.TRANSFER,
            par=par, role=Role.PARTENAIRE, motif=motif, groupe=groupe,
        )
    else:
        sortie = mouvementer(
            article=article, agent=agent, unites=-unites, genre=EquipmentStockMovement.Kind.TRANSFER,
            par=par, role=Role.PARTENAIRE, motif=motif, groupe=groupe,
        )
        entree = mouvementer(
            article=article, partenaire=partenaire, unites=unites, genre=EquipmentStockMovement.Kind.TRANSFER,
            par=par, role=Role.PARTENAIRE, motif=motif, groupe=groupe,
        )
    consigner(
        acteur=par, role=Role.PARTENAIRE, action=Acte.STOCK_TRANSFERE, cible_type='equipment_stock',
        cible=agent, apres={'item': article.name, 'units': unites, 'direction': sens}, motif=motif,
        request=request,
    )
    if sens == Sens.VERS_AGENT:
        from .evenements import signaler
        from .models import PartnerEvent

        signaler(agent.user, PartnerEvent.Kind.STOCK_RECEIVED, entree.pk, item=article.name, units=unites)
    return sortie, entree


@transaction.atomic
def ajuster(article, *, partenaire=None, agent=None, unites, motif, par, request=None):
    """Une correction de l'administration (appareil perdu, cassé, recompté),
    signée, et toujours motivée. ``unites`` est signé."""
    motif = (motif or '').strip()
    if len(motif) < 5:
        raise Refus("Expliquez l'ajustement : il ne se devine pas.", 'motif_requis')
    signe = entier(unites, signe=True)
    if signe == 0:
        raise Refus("Un ajustement de zéro appareil ne change rien.", 'nombre_illisible')
    article = _article(article)
    partenaire, agent = verrouiller_detenteur(partenaire=partenaire, agent=agent)
    mouvement = mouvementer(
        article=article, partenaire=partenaire, agent=agent, unites=signe,
        genre=EquipmentStockMovement.Kind.ADJUSTMENT, par=par, role=Role.ADMIN, motif=motif,
        pour_le_compte=agent is not None and not agent.is_direct,
    )
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.STOCK_AJUSTE, cible_type='equipment_stock',
        cible=partenaire or agent, apres=_instantane(mouvement), motif=motif, request=request,
    )
    return mouvement
