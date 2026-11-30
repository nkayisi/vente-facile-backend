"""
Le catalogue du matériel que le réseau vend : les articles et leurs prix.

┌──────────────────────────────────────────────────────────────────────────────┐
│ PERSONNE NE SAISIT UN PRIX AU MOMENT DE VENDRE.                              │
│                                                                              │
│ Le prix vient d'ici, par devise, et chaque ligne de vente le FIGE. C'est ce  │
│ qui ferme la fraude la plus simple : déclarer un appareil vendu moins cher   │
│ qu'il ne l'a été et garder la différence. Changer un prix vaut pour les      │
│ ventes SUIVANTES ; une vente déclarée hier garde le prix d'hier.             │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Un article n'est JAMAIS supprimé : retiré (``is_active``), il ne se remet
plus à personne, mais ce qui est déjà confié se vend et se reprend encore, et
ses ventes passées restent lisibles.

⚠ Une devise SANS prix n'est pas une devise à zéro : l'article n'est simplement
pas vendable dans cette devise, et l'écran ne le propose pas.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction

from .journal import Acte, Role, consigner, ecart
from .models import DEVISES_MATERIEL, EquipmentItem, EquipmentPrice
from .refus import Refus
from .services import GARDER, _resoudre
from .versements import en_devise, lire_montant

DEVISES = {code for code, _ in DEVISES_MATERIEL}
GENRES = {g for g, _ in EquipmentItem.Kind.choices}


def _nom(nom) -> str:
    nom = (nom or '').strip()
    if not nom:
        raise Refus("Donnez un nom à l'article.", 'nom_requis')
    if len(nom) > EquipmentItem._meta.get_field('name').max_length:
        raise Refus("Ce nom est trop long.", 'nom_trop_long')
    return nom


def _genre(genre) -> str:
    if genre not in GENRES:
        raise Refus("Choisissez le genre de l'article.", 'genre_invalide')
    return genre


def _devise(devise) -> str:
    devise = (devise or '').upper()
    if devise not in DEVISES:
        raise Refus('Le matériel se vend en USD ou en CDF.', 'devise_inconnue')
    return devise


def _nom_libre(nom, *, sauf=None) -> None:
    deja = EquipmentItem.objects.filter(name__iexact=nom)
    if sauf is not None:
        deja = deja.exclude(pk=sauf.pk)
    if deja.exists():
        raise Refus('Un article porte déjà ce nom.', 'nom_pris')


def _instantane(article: EquipmentItem) -> dict:
    return {
        'name': article.name,
        'kind': article.kind,
        'description': article.description,
        'is_active': article.is_active,
    }


@transaction.atomic
def creer_article(*, nom, genre, description='', prix=None, par, request=None) -> EquipmentItem:
    """Un article et, s'ils sont donnés, ses prix (``{'USD': '120', 'CDF': None}``)."""
    nom = _nom(nom)
    genre = _genre(genre)
    _nom_libre(nom)
    try:
        with transaction.atomic():
            article = EquipmentItem.objects.create(
                name=nom, kind=genre, description=(description or '').strip(), created_by=par,
            )
    except IntegrityError:
        # Deux créations simultanées du même nom : la contrainte en base tranche.
        raise Refus('Un article porte déjà ce nom.', 'nom_pris') from None
    poses = {}
    for devise, montant in (prix or {}).items():
        if montant in (None, ''):
            continue
        devise = _devise(devise)
        poses[devise] = _ecrire_prix(article, devise, montant, par)
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.MATERIEL_CREE, cible_type='equipment_item',
        cible=article, apres={**_instantane(article), 'prices': poses}, request=request,
    )
    return article


@transaction.atomic
def modifier_article(
    article: EquipmentItem, *, nom=GARDER, genre=GARDER, description=GARDER, actif=GARDER,
    par, request=None,
) -> EquipmentItem:
    """Une clé absente (``GARDER``) garde la valeur en vigueur."""
    article = EquipmentItem.objects.select_for_update().get(pk=article.pk)
    avant = _instantane(article)
    if nom is not GARDER:
        nom = _nom(nom)
        _nom_libre(nom, sauf=article)
        article.name = nom
    if genre is not GARDER:
        article.kind = _genre(genre)
    article.description = (_resoudre(description, article.description) or '').strip()
    article.is_active = bool(_resoudre(actif, article.is_active))
    apres = _instantane(article)
    if apres == avant:
        return article
    try:
        with transaction.atomic():
            article.save()
    except IntegrityError:
        raise Refus('Un article porte déjà ce nom.', 'nom_pris') from None
    a, b = ecart(avant, apres)
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.MATERIEL_MODIFIE, cible_type='equipment_item',
        cible=article, avant=a, apres=b, request=request,
    )
    return article


def _ecrire_prix(article, devise, montant, par) -> str:
    montant = lire_montant(montant, devise)
    EquipmentPrice.objects.update_or_create(
        item=article, currency=devise, defaults={'amount': montant, 'updated_by': par},
    )
    return en_devise(montant, devise)


@transaction.atomic
def poser_prix(article: EquipmentItem, *, devise, montant, par, request=None) -> EquipmentItem:
    """Fixe le prix d'une devise ; ``montant=None`` le retire (l'article cesse
    d'être vendable dans cette devise, il ne vaut pas zéro)."""
    article = EquipmentItem.objects.select_for_update().get(pk=article.pk)
    devise = _devise(devise)
    actuel = EquipmentPrice.objects.filter(item=article, currency=devise).first()
    avant = None if actuel is None else en_devise(actuel.amount, devise)
    if montant in (None, ''):
        if actuel is None:
            return article
        actuel.delete()
        apres = None
    else:
        apres = _ecrire_prix(article, devise, montant, par)
        if avant == apres:
            return article
    consigner(
        acteur=par, role=Role.ADMIN, action=Acte.MATERIEL_PRIX, cible_type='equipment_item',
        cible=article, avant={'currency': devise, 'amount': avant},
        apres={'currency': devise, 'amount': apres}, request=request,
    )
    return article


def prix_par_article(articles, devise) -> dict:
    """``{article_id: montant}`` dans une devise, en UNE requête."""
    devise = _devise(devise)
    return dict(
        EquipmentPrice.objects.filter(item__in=articles, currency=devise).values_list('item_id', 'amount')
    )


def prix_de(article: EquipmentItem, devise) -> Decimal | None:
    return prix_par_article([article], devise).get(article.pk)
