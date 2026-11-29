"""
Le carnet de prospects : les boutiques qu'un partenaire ou un agent démarche.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CHACUN SON CARNET.                                                           │
│                                                                              │
│ Un prospect appartient à qui l'a noté (partenaire OU agent). Le partenaire   │
│ LIT ceux de ses agents (il pilote son équipe) mais ne les modifie pas : la   │
│ note d'un agent sur une boutique reste la sienne. L'administration ne voit   │
│ que des COMPTES, jamais une liste nominative.                                │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Un prospect « inscrit » (converti) l'est par l'inscription de sa boutique
depuis l'espace, jamais par une saisie : `converted` est refusé en
modification, et un prospect converti est figé.
⚠ La conversion vit dans LA MÊME transaction que l'inscription : une
inscription qui échoue ne laisse pas un prospect marqué « inscrit ».
"""
from __future__ import annotations

from datetime import date

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .journal import Acte, consigner, ecart
from .models import Prospect
from .refus import Refus

#: Les champs qu'une saisie peut écrire.
CHAMPS = ('shop_name', 'contact_name', 'phone', 'area', 'city', 'business_type', 'note', 'follow_up_on', 'status')
#: Les statuts qu'une saisie peut poser : « inscrit » ne se pose pas à la main.
STATUTS_SAISIS = (
    Prospect.Status.NEW, Prospect.Status.INTERESTED, Prospect.Status.FOLLOW_UP, Prospect.Status.LOST,
)
#: Un prospect « à revoir » : encore ouvert, et sa date de relance est arrivée.
OUVERTS = (Prospect.Status.NEW, Prospect.Status.INTERESTED, Prospect.Status.FOLLOW_UP)

TRIS = {
    'cree': ('created_at',),
    'nom': ('shop_name',),
    'relance': ('follow_up_on', 'created_at'),
}
TRI_DEFAUT = ('-created_at',)


def du_titulaire(membre):
    """Les prospects qu'un membre LIT : les siens ; pour un partenaire, aussi ceux de ses agents."""
    from .permissions_espace import PARTENAIRE

    if membre.role == PARTENAIRE:
        return Prospect.objects.filter(Q(partner=membre.partenaire) | Q(agent__partner=membre.partenaire))
    return Prospect.objects.filter(agent=membre.agent)


def est_a_lui(prospect: Prospect, membre) -> bool:
    """Le membre peut-il MODIFIER ce prospect ? Seulement le sien."""
    from .permissions_espace import PARTENAIRE

    if membre.role == PARTENAIRE:
        return prospect.partner_id == membre.partenaire.pk
    return prospect.agent_id == membre.agent.pk


def a_revoir(qs, aujourdhui: date | None = None):
    aujourdhui = aujourdhui or timezone.localdate()
    return qs.filter(status__in=OUVERTS, follow_up_on__isnull=False, follow_up_on__lte=aujourdhui)


def _nettoyer(donnees: dict, *, creation: bool) -> dict:
    propres = {}
    for champ in CHAMPS:
        if champ not in donnees:
            continue
        valeur = donnees[champ]
        if champ == 'status':
            if valeur == Prospect.Status.CONVERTED:
                raise Refus(
                    "Un prospect devient « inscrit » quand sa boutique est inscrite depuis l'espace.",
                    'statut_reserve', field='status',
                )
            if valeur not in STATUTS_SAISIS:
                raise Refus('Statut inconnu.', 'statut_inconnu', field='status')
        if champ == 'follow_up_on':
            valeur = valeur or None
        elif isinstance(valeur, str):
            valeur = valeur.strip()
        propres[champ] = valeur
    if creation and not propres.get('shop_name'):
        raise Refus('Donnez au moins le nom de la boutique.', 'nom_requis', field='shop_name')
    if 'shop_name' in propres and not propres['shop_name']:
        raise Refus('Le nom de la boutique ne peut pas être vide.', 'nom_requis', field='shop_name')
    return propres


@transaction.atomic
def creer(*, membre, donnees: dict, par, role, request=None) -> Prospect:
    from .permissions_espace import PARTENAIRE

    propres = _nettoyer(donnees, creation=True)
    titulaire = {'partner': membre.partenaire} if membre.role == PARTENAIRE else {'agent': membre.agent}
    prospect = Prospect.objects.create(**titulaire, **propres)
    consigner(
        acteur=par, role=role, action=Acte.PROSPECT_CREE, cible_type='prospect', cible=prospect,
        apres={k: str(v) for k, v in propres.items() if v not in (None, '')}, request=request,
    )
    return prospect


@transaction.atomic
def modifier(prospect: Prospect, *, membre, donnees: dict, par, role, request=None) -> Prospect:
    prospect = Prospect.objects.select_for_update().get(pk=prospect.pk)
    if not est_a_lui(prospect, membre):
        raise Refus("Ce prospect est dans le carnet d'un de vos agents : lui seul le modifie.", 'prospect_d_un_agent', statut=403)
    if prospect.status == Prospect.Status.CONVERTED:
        raise Refus('Ce prospect est déjà inscrit : sa fiche ne change plus.', 'prospect_converti')
    propres = _nettoyer(donnees, creation=False)
    avant = {k: getattr(prospect, k) for k in propres}
    for champ, valeur in propres.items():
        setattr(prospect, champ, valeur)
    prospect.save()
    a, b = ecart(avant, propres)
    if a or b:
        consigner(
            acteur=par, role=role, action=Acte.PROSPECT_MODIFIE, cible_type='prospect', cible=prospect,
            avant=a, apres=b, request=request,
        )
    return prospect


def verrouiller_pour_conversion(ident, *, membre) -> Prospect:
    """Le prospect qu'une inscription va convertir, VERROUILLÉ et contrôlé AVANT
    toute création de compte. À appeler dans la transaction de l'inscription."""
    prospect = Prospect.objects.select_for_update().filter(pk=ident).first()
    if prospect is None or not est_a_lui(prospect, membre):
        raise Refus('Prospect introuvable.', 'introuvable', statut=404, field='prospect')
    if prospect.status == Prospect.Status.CONVERTED:
        raise Refus('Ce prospect est déjà inscrit.', 'prospect_converti', field='prospect')
    return prospect


def convertir(prospect: Prospect, organisation, *, par, role, request=None) -> Prospect:
    """Marque le prospect inscrit. Dans la transaction de l'inscription (verrou déjà pris)."""
    prospect.status = Prospect.Status.CONVERTED
    prospect.converted_organization = organisation
    prospect.converted_at = timezone.now()
    prospect.save(update_fields=['status', 'converted_organization', 'converted_at', 'updated_at'])
    consigner(
        acteur=par, role=role, action=Acte.PROSPECT_CONVERTI, cible_type='prospect', cible=prospect,
        apres={'organization': str(organisation.pk), 'name': organisation.name}, request=request,
    )
    return prospect


def comptes(qs, *, depuis=None, jusqu_a=None) -> dict:
    """Pour l'administration : des COMPTES, jamais des noms. Une requête."""
    if depuis is not None:
        qs = qs.filter(created_at__gte=depuis)
    if jusqu_a is not None:
        qs = qs.filter(created_at__lt=jusqu_a)
    c = qs.aggregate(
        crees=Count('id'),
        convertis=Count('id', filter=Q(status=Prospect.Status.CONVERTED)),
        perdus=Count('id', filter=Q(status=Prospect.Status.LOST)),
    )
    taux = round(c['convertis'] * 100 / c['crees'], 1) if c['crees'] else None
    return {'created': c['crees'], 'converted': c['convertis'], 'lost': c['perdus'], 'conversion': taux}
