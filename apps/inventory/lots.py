"""
Les lots, et le SEUL endroit où leur quantité change.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN LOT DIT D'OÙ VIENT LA MARCHANDISE ET QUAND ELLE PÉRIME. IL DOIT DONC      │
│ SUIVRE LA MARCHANDISE, PARTOUT.                                              │
│                                                                              │
│ Toute variation de `StockBatch.quantity` passe par `_ecrire`, qui écrit sa   │
│ ligne de registre (`StockBatchEntry`). Deux invariants :                     │
│   1. Σ registre d'un lot = sa quantité ;                                     │
│   2. Σ lots (article, variante, entrepôt) ≤ Σ `Stock.quantity`.              │
│ L'écart du second est le stock SANS DATE connue : un surplus d'inventaire,   │
│ une marchandise rendue d'une vente d'avant le registre, un stock d'avant les │
│ lots. Il reste vendable, et il est consommé APRÈS les lots datés.            │
│                                                                              │
│ Un garde-fou AST refuse toute écriture de `quantity` sur un lot ailleurs.    │
└──────────────────────────────────────────────────────────────────────────────┘

DEUX ORDRES DE SORTIE, et pas un de plus :

- ``VENTE`` (vente, sortie d'un transfert, casse sans lot choisi) : lots en
  date, échéance la plus proche d'abord ; puis lots sans date ; puis le stock
  non couvert par un lot ; puis les lots PÉRIMÉS. Une vente n'atteint les
  périmés que sous la tolérance d'un ancien terminal : le contrôle du vendable
  la refuse avant.
- ``COMPTAGE`` (retrait « périmé », ajustement, retour fournisseur, manquant
  d'inventaire) : PÉRIMÉS d'abord ; puis sans date ; puis non couvert ; puis en
  date. Ce qu'on jette ou qu'on rend au fournisseur est d'abord ce qui ne se
  vend plus.

Un lot CHOISI (retrait d'un lot précis) se prend exactement, ou se refuse.

⚠ ORDRE DES VERROUS : la ligne de stock AVANT les lots, puis l'article. Une
sortie lit le stock total EN BASE pour savoir ce que les lots ne couvrent pas :
elle s'appelle donc AVANT `stock.save()` de l'appelant.
"""
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from apps.core.exceptions import LotInsuffisant

from .models import Stock, StockBatch, StockBatchEntry

ZERO = Decimal('0.000')
TROIS = Decimal('0.001')

VENTE = 'vente'
COMPTAGE = 'comptage'

#: Marqueur de la part non couverte dans une séquence de sortie.
_NON_COUVERT = object()


@dataclass
class Prise:
    """Ce qu'une sortie a pris (ou une contrepassation rendu) à un lot."""

    lot: StockBatch
    quantite: Decimal
    entree: StockBatchEntry


def _q(valeur) -> Decimal:
    return Decimal(valeur or 0).quantize(TROIS)


def _filtre_variante(variante):
    variante_id = getattr(variante, 'id', variante)
    return {'variant_id': variante_id} if variante_id else {'variant__isnull': True}


def _cle(organization, product, variant, warehouse) -> dict:
    return {
        'organization_id': getattr(organization, 'id', organization),
        'product_id': getattr(product, 'id', product),
        'warehouse_id': getattr(warehouse, 'id', warehouse),
        **_filtre_variante(variant),
    }


def total_en_stock(organization, product, variant, warehouse) -> Decimal:
    """Σ `Stock.quantity` de la paire, tous emplacements confondus, EN BASE."""
    total = Stock.objects.filter(**_cle(organization, product, variant, warehouse)).aggregate(
        total=Sum('quantity'),
    )['total']
    return _q(total)


def lots_de(organization, product, variant, warehouse, *, verrou=False, porteurs=True):
    """Les lots d'une paire, verrouillés par identifiant si `verrou`."""
    qs = StockBatch.objects.filter(**_cle(organization, product, variant, warehouse))
    if porteurs:
        qs = qs.filter(quantity__gt=0)
    if verrou:
        qs = qs.select_for_update(of=('self',))
    return qs.order_by('id')


def _ecrire(lot, delta, *, kind, user=None, mouvement=None, line_id=None,
            reverses=None, data=None, notes='') -> StockBatchEntry:
    """La SEULE écriture de `StockBatch.quantity`, avec sa ligne de registre."""
    delta = _q(delta)
    lot.quantity = _q(lot.quantity) + delta
    if lot.quantity < 0:
        # Un lot ne passe jamais sous zéro : c'est un défaut de l'appelant,
        # pas un refus métier.
        raise ValueError(
            f"Le lot {lot.batch_number} passerait à {lot.quantity} : "
            "écriture refusée."
        )
    lot.save(update_fields=['quantity'])
    entree = StockBatchEntry.objects.create(
        organization_id=lot.organization_id,
        batch=lot,
        stock_movement=mouvement,
        line_id=line_id,
        reverses=reverses,
        quantity=delta,
        kind=kind,
        data=data or {},
        created_by=user if getattr(user, 'is_authenticated', False) else None,
        notes=notes or '',
    )
    if lot.quantity == 0:
        # Un lot vidé ne doit plus alerter : sa marchandise est partie.
        from .peremption import resoudre_alertes_des_lots

        resoudre_alertes_des_lots([lot.id])
    return entree


def _donnees(data):
    """Ajoute la tolérance d'un ancien terminal, si elle est posée."""
    from .peremption import trace_de_tolerance

    donnees = dict(data or {})
    donnees.update(trace_de_tolerance())
    return donnees


# ---------------------------------------------------------------------------
# Entrées
# ---------------------------------------------------------------------------

def _lot_d_accueil(organization, product, variant, warehouse, *, numero,
                   peremption, fabrication, emplacement, cout, notes):
    """
    Le lot qui reçoit une entrée : le même numéro ET la même date fusionnent.

    ⚠ UNE DATE N'EST JAMAIS ÉCRASÉE. L'ancien `add_to_batch` reprenait le lot
    du même numéro et remplaçait sa date par la nouvelle : un numéro de lot
    fournisseur réemployé effaçait la péremption de la marchandise déjà en
    rayon. Une autre date reçoit un numéro suffixé (`LOT-…-2`).
    """
    base = numero
    rang = 1
    while True:
        lot = (
            StockBatch.objects.select_for_update(of=('self',))
            .filter(**_cle(organization, product, variant, warehouse), batch_number=numero)
            .first()
        )
        if lot is None:
            return StockBatch.objects.create(
                organization_id=getattr(organization, 'id', organization),
                product_id=getattr(product, 'id', product),
                variant_id=getattr(variant, 'id', variant),
                warehouse_id=getattr(warehouse, 'id', warehouse),
                location=emplacement,
                batch_number=numero,
                quantity=ZERO,
                cost_price=cout,
                expiry_date=peremption,
                manufacturing_date=fabrication,
                notes=notes or '',
            ), True
        if lot.expiry_date == peremption:
            return lot, False
        rang += 1
        # On rogne la BASE, jamais le suffixe : rogné en bout de chaîne, un
        # numéro de 100 caractères redonnerait le même numéro à chaque tour, et
        # la boucle ne finirait jamais.
        suffixe = f"-{rang}"
        numero = f"{base[:100 - len(suffixe)]}{suffixe}"


def entrer(*, organization, product, variant, warehouse, quantite, cout, user=None,
           mouvement=None, line_id=None, numero=None, peremption=None,
           fabrication=None, emplacement=None, notes='', data=None,
           kind=StockBatchEntry.Kind.ENTREE) -> Prise:
    """Range une entrée dans un lot (créé ou fusionné), coût moyen pondéré."""
    quantite = _q(quantite)
    if quantite <= 0:
        raise ValueError("Une entrée de lot porte une quantité positive.")
    cout = Decimal(cout or 0).quantize(Decimal('0.01'))
    if not numero:
        from apps.core.utils import ReferenceGenerator

        numero = ReferenceGenerator.generate_batch_number(organization)

    lot, cree = _lot_d_accueil(
        organization, product, variant, warehouse,
        numero=numero, peremption=peremption, fabrication=fabrication,
        emplacement=emplacement, cout=cout, notes=notes,
    )
    if not cree:
        if lot.quantity > 0 and cout > 0:
            lot.cost_price = (
                (lot.quantity * lot.cost_price + quantite * cout) / (lot.quantity + quantite)
            ).quantize(Decimal('0.01'))
        elif cout > 0:
            lot.cost_price = cout
        if emplacement is not None:
            lot.location = emplacement
        if fabrication and not lot.manufacturing_date:
            lot.manufacturing_date = fabrication
        lot.save(update_fields=['cost_price', 'location', 'manufacturing_date'])

    entree = _ecrire(
        lot, quantite, kind=kind, user=user, mouvement=mouvement, line_id=line_id,
        data=_donnees(data), notes=notes,
    )
    return Prise(lot, quantite, entree)


# ---------------------------------------------------------------------------
# Sorties
# ---------------------------------------------------------------------------

def _rang_fefo(lot):
    return (lot.expiry_date, lot.received_at, str(lot.id))


def _sequence(lots, ordre, aujourdhui):
    en_date = sorted(
        (l for l in lots if l.expiry_date and l.expiry_date >= aujourdhui), key=_rang_fefo,
    )
    sans_date = sorted(
        (l for l in lots if not l.expiry_date), key=lambda l: (l.received_at, str(l.id)),
    )
    perimes = sorted(
        (l for l in lots if l.expiry_date and l.expiry_date < aujourdhui), key=_rang_fefo,
    )
    if ordre == VENTE:
        return [*en_date, *sans_date, _NON_COUVERT, *perimes]
    if ordre == COMPTAGE:
        return [*perimes, *sans_date, _NON_COUVERT, *en_date]
    raise ValueError(f"Ordre de sortie inconnu : {ordre}")


def sortir(*, organization, product, variant, warehouse, quantite, ordre, user=None,
           mouvement=None, line_id=None, lot_choisi=None, data=None, notes='',
           deja_retire=ZERO) -> list:
    """
    Retire `quantite` des lots de la paire, et rend ce qui a été pris.

    ⚠ À APPELER AVANT `stock.save()` : la part non couverte par un lot se lit
    sur le stock EN BASE, celui d'avant la sortie.

    ⚠ `deja_retire` : ce que le MÊME geste vient de reprendre aux lots sans que
    le stock en base ait encore bougé (`reprendre_entrees` d'une annulation de
    réception). Sans lui, la part non couverte se lirait sur un stock d'avant
    et des lots d'après : elle serait gonflée d'autant, la sortie la prendrait
    au lieu des lots, et Σ lots finirait AU-DESSUS du stock.

    Ce que ni les lots ni la part non couverte ne portent (une dérive
    antérieure au registre) n'est pas un refus : le stock, lui, a déjà été
    vérifié par l'appelant.
    """
    quantite = _q(quantite)
    if quantite <= 0:
        return []
    donnees = _donnees(data)

    if lot_choisi is not None:
        lot = (
            StockBatch.objects.select_for_update(of=('self',))
            .filter(**_cle(organization, product, variant, warehouse), id=getattr(lot_choisi, 'id', lot_choisi))
            .first()
        )
        if lot is None:
            raise LotInsuffisant("Ce lot n'appartient pas à cet article dans cet entrepôt.")
        if quantite > lot.quantity:
            raise LotInsuffisant(
                f"Le lot {lot.batch_number} ne porte que {lot.quantity.normalize():f} : "
                f"impossible d'en retirer {quantite.normalize():f}."
            )
        entree = _ecrire(
            lot, -quantite, kind=StockBatchEntry.Kind.SORTIE, user=user,
            mouvement=mouvement, line_id=line_id, data=donnees, notes=notes,
        )
        return [Prise(lot, quantite, entree)]

    lots = list(lots_de(organization, product, variant, warehouse, verrou=True))
    couvert = sum((l.quantity for l in lots), ZERO)
    non_couvert = max(
        ZERO,
        total_en_stock(organization, product, variant, warehouse) - _q(deja_retire) - couvert,
    )

    prises = []
    reste = quantite
    for element in _sequence(lots, ordre, timezone.localdate()):
        if reste <= 0:
            break
        if element is _NON_COUVERT:
            reste -= min(reste, non_couvert)
            continue
        prise = min(reste, element.quantity)
        if prise <= 0:
            continue
        entree = _ecrire(
            element, -prise, kind=StockBatchEntry.Kind.SORTIE, user=user,
            mouvement=mouvement, line_id=line_id, data=donnees, notes=notes,
        )
        prises.append(Prise(element, prise, entree))
        reste -= prise
    return prises


def rattacher(prises, mouvement) -> None:
    """Relie au mouvement les lignes de registre écrites avant lui."""
    from apps.core.bulk import bulk_update_rows

    ids = [p.entree.id for p in prises if p.entree is not None]
    if ids and mouvement is not None:
        bulk_update_rows(StockBatchEntry.objects.filter(id__in=ids), stock_movement=mouvement)


def lot_principal(prises):
    """Le lot qu'un mouvement nomme : le premier pris, s'il y en a un."""
    return prises[0].lot if prises else None


# ---------------------------------------------------------------------------
# Contrepassations
# ---------------------------------------------------------------------------

def _restants(line_id, kind):
    """Les lignes `kind` d'une ligne de document, et ce qui n'en est pas rendu."""
    lignes = list(
        StockBatchEntry.objects.filter(line_id=line_id, kind=kind)
        .select_related('batch')
        .order_by('created_at', 'id')
    )
    if not lignes:
        return []
    rendus = dict(
        StockBatchEntry.objects.filter(
            reverses_id__in=[l.id for l in lignes],
            kind=StockBatchEntry.Kind.CONTREPASSATION,
        ).values('reverses_id').annotate(total=Sum('quantity')).values_list('reverses_id', 'total')
    )
    restants = []
    for ligne in lignes:
        restant = abs(ligne.quantity) - abs(_q(rendus.get(ligne.id)))
        if restant > 0:
            restants.append((ligne, restant))
    # Ce qui revient va aux lots dans l'ordre FEFO : échéance la plus proche
    # d'abord, sans date ensuite. Déterministe, contrairement à l'heure de
    # l'acte, que deux lignes d'une même vente partagent.
    restants.sort(key=lambda r: (
        r[0].batch.expiry_date is None,
        r[0].batch.expiry_date or timezone.localdate(),
        r[0].batch.received_at,
        str(r[0].batch_id),
    ))
    return restants


def rendre(*, line_id, quantite=None, user=None, mouvement=None, data=None, notes='') -> list:
    """
    Rend aux lots ce que les SORTIES de `line_id` leur ont pris : annulation de
    vente, retour client, annulation de transfert ou de retour fournisseur.

    Jamais plus que ce qui a été pris, retours partiels cumulés. `quantite`
    absente rend tout. Ce que la ligne a pris HORS lot (part non couverte, ou
    sortie d'avant le registre) revient sans date : l'appelant augmente le
    stock, les lots ne bougent pas.
    """
    if line_id is None:
        return []
    reste = None if quantite is None else _q(quantite)
    donnees = _donnees(data)
    prises = []
    for ligne, restant in _restants(line_id, StockBatchEntry.Kind.SORTIE):
        if reste is not None and reste <= 0:
            break
        part = restant if reste is None else min(restant, reste)
        lot = StockBatch.objects.select_for_update(of=('self',)).get(id=ligne.batch_id)
        entree = _ecrire(
            lot, part, kind=StockBatchEntry.Kind.CONTREPASSATION, user=user,
            mouvement=mouvement, line_id=line_id, reverses=ligne, data=donnees, notes=notes,
        )
        prises.append(Prise(lot, part, entree))
        if reste is not None:
            reste -= part
    return prises


def reprendre_entrees(*, line_id, quantite, user=None, mouvement=None, data=None, notes=''):
    """
    Reprend aux lots ce que les ENTRÉES de `line_id` y ont mis (annulation d'une
    réception), borné à ce que chaque lot porte encore. Rend ce qui n'a pas pu
    être repris : l'appelant le sort en ordre de comptage.
    """
    reste = _q(quantite)
    donnees = _donnees(data)
    prises = []
    for ligne, restant in _restants(line_id, StockBatchEntry.Kind.ENTREE):
        if reste <= 0:
            break
        lot = StockBatch.objects.select_for_update(of=('self',)).get(id=ligne.batch_id)
        part = min(restant, reste, lot.quantity)
        if part <= 0:
            continue
        entree = _ecrire(
            lot, -part, kind=StockBatchEntry.Kind.CONTREPASSATION, user=user,
            mouvement=mouvement, line_id=line_id, reverses=ligne, data=donnees, notes=notes,
        )
        prises.append(Prise(lot, part, entree))
        reste -= part
    return prises, reste


def crediter_transfert(*, organization, line_id, recu, product, variant, destination,
                       user=None, mouvement=None, notes='') -> list:
    """
    Range à DESTINATION ce que la sortie d'un transfert a pris aux lots source :
    même numéro, même date, même coût. Lots datés d'abord, échéance la plus
    proche d'abord ; ce qui n'est pas reçu (réception partielle) ou n'avait pas
    de lot à la source arrive sans date.
    """
    reste = _q(recu)
    prises = []
    sorties = sorted(
        (
            (ligne, abs(ligne.quantity))
            for ligne in StockBatchEntry.objects.filter(
                line_id=line_id, kind=StockBatchEntry.Kind.SORTIE,
            ).select_related('batch')
        ),
        key=lambda r: (
            r[0].batch.expiry_date is None,
            r[0].batch.expiry_date or timezone.localdate(),
            r[0].batch.received_at,
            str(r[0].batch_id),
        ),
    )
    for ligne, pris in sorties:
        if reste <= 0:
            break
        part = min(pris, reste)
        source = ligne.batch
        prises.append(entrer(
            organization=organization, product=product, variant=variant,
            warehouse=destination, quantite=part, cout=source.cost_price, user=user,
            mouvement=mouvement, line_id=line_id, numero=source.batch_number,
            peremption=source.expiry_date, fabrication=source.manufacturing_date,
            notes=notes, data={'depuis_lot': str(source.id)},
        ))
        reste -= part
    return prises


# ---------------------------------------------------------------------------
# Datation et correction (aucun mouvement de stock)
# ---------------------------------------------------------------------------

def sans_date(organization, product, variant, warehouse) -> dict:
    """La part SANS DATE d'une paire : non couverte, et lots sans date."""
    lots = list(lots_de(organization, product, variant, warehouse))
    couvert = sum((l.quantity for l in lots), ZERO)
    non_couvert = max(ZERO, total_en_stock(organization, product, variant, warehouse) - couvert)
    lots_sans_date = [l for l in lots if not l.expiry_date]
    return {
        'non_couvert': non_couvert,
        'lots': lots_sans_date,
        'total': non_couvert + sum((l.quantity for l in lots_sans_date), ZERO),
    }


def dater(*, organization, product, variant, warehouse, lignes, user=None, data=None) -> list:
    """
    Range une marchandise sans date en lots datés, SANS bouger le stock.

    `lignes` : `[{'expiry_date', 'quantity', 'batch_number'?}]`. Pris d'abord à
    la part non couverte, puis aux lots sans date (les plus anciens d'abord).
    Borné à la part sans date ; une date passée est acceptée (constater une
    marchandise déjà périmée).
    """
    from apps.core.exceptions import RefusMetier

    # Le stock d'abord (ordre des verrous), puis les lots.
    lignes_stock = list(
        Stock.objects.select_for_update(of=('self',))
        .filter(**_cle(organization, product, variant, warehouse)).order_by('id')
    )
    if not lignes_stock:
        raise RefusMetier("Cet article n'a aucun stock dans cet entrepôt.")
    cout = lignes_stock[0].effective_cost

    lots = list(lots_de(organization, product, variant, warehouse, verrou=True))
    couvert = sum((l.quantity for l in lots), ZERO)
    non_couvert = max(ZERO, sum((s.quantity for s in lignes_stock), ZERO) - couvert)
    sources = sorted(
        (l for l in lots if not l.expiry_date), key=lambda l: (l.received_at, str(l.id)),
    )
    demande = sum((_q(l['quantity']) for l in lignes), ZERO)
    disponible = non_couvert + sum((l.quantity for l in sources), ZERO)
    if demande <= 0:
        raise RefusMetier("Indiquez une quantité à dater.")
    if demande > disponible:
        raise LotInsuffisant(
            f"Seuls {disponible.normalize():f} sont sans date : "
            f"impossible d'en dater {demande.normalize():f}."
        )

    donnees = _donnees(data)
    crees = []
    for ligne in lignes:
        quantite = _q(ligne['quantity'])
        if quantite <= 0:
            continue
        # Ce qui vient d'un lot sans date en sort d'abord (la part non couverte
        # n'a rien à retirer : elle n'est dans aucun lot).
        a_prendre = max(ZERO, quantite - non_couvert)
        non_couvert = max(ZERO, non_couvert - quantite)
        for source in sources:
            if a_prendre <= 0:
                break
            part = min(a_prendre, source.quantity)
            if part <= 0:
                continue
            _ecrire(
                source, -part, kind=StockBatchEntry.Kind.DATATION, user=user,
                data=donnees, notes="Date renseignée",
            )
            a_prendre -= part
        crees.append(entrer(
            organization=organization, product=product, variant=variant,
            warehouse=warehouse, quantite=quantite, cout=cout, user=user,
            numero=ligne.get('batch_number') or None, peremption=ligne['expiry_date'],
            kind=StockBatchEntry.Kind.DATATION, data=donnees, notes="Date renseignée",
        ))
    return crees


def corriger(lot, *, peremption=..., numero=None, user=None, motif='', data=None):
    """
    Corrige la date ou le numéro d'un lot (faute de frappe), tracé.

    `peremption=None` retire la date ; l'absence (`...`) la laisse. Une date
    passée est acceptée. Aucune quantité ne bouge.
    """
    from apps.core.exceptions import RefusMetier

    lot = StockBatch.objects.select_for_update(of=('self',)).get(id=lot.id)
    avant = {
        'expiry_date': lot.expiry_date.isoformat() if lot.expiry_date else None,
        'batch_number': lot.batch_number,
    }
    champs = []
    # Une date inchangée n'est pas une correction : l'écrire laisserait une
    # ligne de registre sans objet, et résoudrait des alertes que la tâche du
    # matin recréerait, donc renotifierait.
    if peremption is not ... and peremption != lot.expiry_date:
        lot.expiry_date = peremption
        champs.append('expiry_date')
    if numero and numero != lot.batch_number:
        pris = StockBatch.objects.filter(
            product_id=lot.product_id, variant_id=lot.variant_id,
            warehouse_id=lot.warehouse_id, batch_number=numero,
        ).exclude(id=lot.id).exists()
        if pris:
            raise RefusMetier(f"Un autre lot de cet article porte déjà le numéro {numero}.")
        lot.batch_number = numero
        champs.append('batch_number')
    if not champs:
        return lot
    # `StockBatch.save` refuse une péremption antérieure à la fabrication par
    # une `ValidationError` de Django, que le gestionnaire d'exceptions de
    # l'API ne traduit pas : la correction répondait 500. On le dit d'abord.
    if (
        lot.manufacturing_date
        and lot.expiry_date
        and lot.manufacturing_date > lot.expiry_date
    ):
        raise RefusMetier(
            "La date de péremption ne peut pas précéder la date de fabrication "
            f"du lot ({lot.manufacturing_date.strftime('%d/%m/%Y')})."
        )
    lot.save(update_fields=champs)
    apres = {
        'expiry_date': lot.expiry_date.isoformat() if lot.expiry_date else None,
        'batch_number': lot.batch_number,
    }
    StockBatchEntry.objects.create(
        organization_id=lot.organization_id, batch=lot, quantity=ZERO,
        kind=StockBatchEntry.Kind.CORRECTION,
        data={**_donnees(data), 'avant': avant, 'apres': apres},
        created_by=user if getattr(user, 'is_authenticated', False) else None,
        notes=motif or '',
    )
    from .peremption import resoudre_alertes_des_lots

    # La date a changé : l'alerte d'hier ne dit plus la vérité. La tâche du
    # matin la recrée si le lot est toujours concerné.
    resoudre_alertes_des_lots([lot.id])
    return lot


def reprise(lot, delta, *, user=None, notes='', data=None) -> StockBatchEntry:
    """Une écriture de REPRISE (ouverture du registre, réparation d'une dérive)."""
    lot = StockBatch.objects.select_for_update(of=('self',)).get(id=lot.id)
    return _ecrire(
        lot, delta, kind=StockBatchEntry.Kind.REPRISE, user=user, data=data, notes=notes,
    )


def planifier(organization, product, variant, warehouse, quantite) -> list:
    """
    Ce qu'une VENTE prendrait aux lots, sans rien écrire ni verrouiller : le
    coût d'une ligne de vente se calcule avant sa sortie réelle, dans le même
    ordre qu'elle. `[(lot, quantité)]`.
    """
    quantite = _q(quantite)
    if quantite <= 0:
        return []
    lots = list(lots_de(organization, product, variant, warehouse))
    couvert = sum((l.quantity for l in lots), ZERO)
    non_couvert = max(ZERO, total_en_stock(organization, product, variant, warehouse) - couvert)
    plan = []
    reste = quantite
    for element in _sequence(lots, VENTE, timezone.localdate()):
        if reste <= 0:
            break
        if element is _NON_COUVERT:
            reste -= min(reste, non_couvert)
            continue
        part = min(reste, element.quantity)
        if part > 0:
            plan.append((element, part))
            reste -= part
    return plan


def cout_du_plan(plan):
    """Coût moyen pondéré d'un plan, ou `None` s'il ne prend à aucun lot."""
    total = sum((q for _l, q in plan), ZERO)
    if total <= 0:
        return None
    valeur = sum((q * l.cost_price for l, q in plan), Decimal('0'))
    return (valeur / total).quantize(Decimal('0.01'))


# ---------------------------------------------------------------------------
# Réparation (commande `reparer_lots`)
# ---------------------------------------------------------------------------

def rogner_au_stock(organization, product, variant, warehouse, *, user=None,
                    notes="Reprise : lots au-delà du stock") -> list:
    """
    Ramène Σ lots d'une paire à son stock, quand ils le dépassent.

    En ordre de COMPTAGE (périmés, puis sans date, puis en date), par des
    lignes `reprise` négatives. Ne supprime jamais un lot : un lot vidé reste,
    avec son registre. Rend `[(lot, quantité retirée)]`.
    """
    lignes_stock = list(
        Stock.objects.select_for_update(of=('self',))
        .filter(**_cle(organization, product, variant, warehouse)).order_by('id')
    )
    stock = max(ZERO, sum((_q(s.quantity) for s in lignes_stock), ZERO))
    lots = list(lots_de(organization, product, variant, warehouse, verrou=True))
    exces = sum((l.quantity for l in lots), ZERO) - stock
    retraits = []
    if exces <= 0:
        return retraits
    for element in _sequence(lots, COMPTAGE, timezone.localdate()):
        if exces <= 0:
            break
        if element is _NON_COUVERT:
            continue
        part = min(exces, element.quantity)
        if part <= 0:
            continue
        _ecrire(element, -part, kind=StockBatchEntry.Kind.REPRISE, user=user,
                data={'reparation': 'lots_au_dela_du_stock'}, notes=notes)
        retraits.append((element, part))
        exces -= part
    return retraits


def aligner_registre(lot, *, notes="Reprise : registre aligné sur le lot") -> Decimal:
    """
    Écrit la ligne qui manque quand Σ registre ≠ quantité du lot, SANS changer
    la quantité : le lot dit ce qui est dans le rayon, le registre le rattrape.
    Rend l'écart écrit (zéro si rien à faire).
    """
    lot = StockBatch.objects.select_for_update(of=('self',)).get(id=lot.id)
    somme = _q(lot.entries.aggregate(total=Sum('quantity'))['total'])
    ecart = _q(lot.quantity) - somme
    if ecart != 0:
        StockBatchEntry.objects.create(
            organization_id=lot.organization_id, batch=lot, quantity=ecart,
            kind=StockBatchEntry.Kind.REPRISE, data={'reparation': 'registre'},
            notes=notes,
        )
    return ecart
