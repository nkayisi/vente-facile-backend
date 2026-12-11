"""
L'assortiment d'un entrepôt : quels articles y sont DISPONIBLES.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN ARTICLE N'EST DISPONIBLE QUE LÀ OÙ ON L'A RENDU DISPONIBLE.              │
│                                                                              │
│ Avec ou sans stock. Le stock ne décide plus de la visibilité : un article   │
│ jamais approvisionné se vend s'il est disponible, et un article non suivi   │
│ (un service) ne se vend plus partout par défaut.                            │
│                                                                              │
│ Tout ce qui lit ou écrit l'assortiment passe par ce module : les listes     │
│ d'articles du back-office et du journal, les refus d'entrée de stock, les   │
│ gestes « rendre disponible » et « retirer ». Un garde-fou interdit d'écrire │
│ `ProductAvailability` ailleurs.                                              │
└──────────────────────────────────────────────────────────────────────────────┘

L'invariant que ce module tient : **une ligne de stock non nulle (quantité ou
réservé) n'existe que dans un entrepôt où l'article est disponible.**

- une entrée de stock sur un article non disponible est refusée
  (`exiger_disponible_ici`, `exiger_disponibles`) ;
- un retrait est refusé tant que la paire porte du stock, du réservé, un
  transfert en route ou un inventaire en cours (`bloquants_de_retrait`) ;
- une remise en stock CORRECTIVE (retour client, annulation) rend l'article
  disponible d'office (`retablir_si_retire`) : on ne bloque jamais un client qui
  rapporte un article ;
- un acte du journal que son terminal n'a pas fait sous la règle passe, et ses
  articles deviennent disponibles d'office (`tolerance_du_terminal`) ;
- `Stock.save` porte un filet pour le chemin qui aurait oublié tout cela.

⚠ ORDRE DES VERROUS : verrou d'inventaire, puis la ligne de disponibilité, puis
  la ligne de stock. Le retrait et l'entrée prennent la même ligne de
  disponibilité, d'où l'impossibilité de retirer un article pendant qu'une entrée
  le remplit.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Sum
from django.utils import timezone

from apps.core.exceptions import RefusMetier

#: Le droit de gérer l'assortiment : propriétaire et gérant par leur rôle,
#: accordable à d'autres rôles par `extra_permissions`, toujours borné aux
#: entrepôts où le membre peut AGIR.
PERMISSION = 'products.manage_availability'

#: Combien de noms un refus cite avant de résumer.
NOMS_CITES = 5

ZERO = Decimal('0')


def _modeles():
    from apps.inventory.models import ProductAvailability, ProductAvailabilityEvent

    return ProductAvailability, ProductAvailabilityEvent


def _accorder(n, singulier, pluriel):
    return singulier if abs(n) < 2 else pluriel


def _org_id(organization):
    """L'identifiant d'un établissement passé par objet ou par identifiant."""
    return getattr(organization, 'pk', organization)


def _citer(noms, limite=NOMS_CITES):
    noms = list(noms)
    montres = noms[:limite]
    texte = ', '.join(montres)
    reste = len(noms) - len(montres)
    if reste > 0:
        texte += f" et {reste} {_accorder(reste, 'autre', 'autres')}"
    return texte


# ─── Les refus ────────────────────────────────────────────────────────────────

class DisponibiliteRefusee(RefusMetier):
    """
    Un ou plusieurs articles ne sont pas disponibles dans l'entrepôt visé.

    Le message NOMME les articles et l'entrepôt : « refusé » sans dire lequel
    ferait chercher la ligne fautive parmi quarante.
    """

    code = 'article_indisponible'

    def __init__(self, articles, entrepot, verbe=''):
        self.articles = [{'id': str(i), 'name': n} for i, n in articles]
        self.entrepot = {'id': str(entrepot[0]), 'name': entrepot[1]} if entrepot else None
        noms = [n for _, n in articles]
        nom_entrepot = entrepot[1] if entrepot else ''
        sujet = _citer(noms)
        if len(noms) > 1:
            message = (
                f"Ces articles ne sont pas disponibles dans l'entrepôt « {nom_entrepot} » : "
                f"{sujet}."
            )
        else:
            message = (
                f"L'article « {sujet} » n'est pas disponible dans l'entrepôt « {nom_entrepot} »."
            )
        if verbe:
            accord = 'Rendez-les disponibles' if len(noms) > 1 else 'Rendez-le disponible'
            message += f" {accord} avant de {verbe}."
        super().__init__(message)

    def champs(self):
        # Les articles et l'entrepôt nommés : un écran propose « Rendre
        # disponible ici » sur CES articles, sans relire la phrase.
        return {'articles': self.articles, 'entrepot': self.entrepot}


class RetraitRefuse(RefusMetier):
    """Le retrait d'un article d'un entrepôt est bloqué : la cause est nommée."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class GestionRefusee(RefusMetier):
    """Le membre n'a pas le droit de gérer l'assortiment."""

    code = 'gestion_assortiment_refusee'


# ─── Les lectures ─────────────────────────────────────────────────────────────

def disponibilites_vivantes():
    """Les lignes de disponibilité ACTIVES (non retirées)."""
    ProductAvailability, _ = _modeles()
    return ProductAvailability._base_manager.filter(is_deleted=False)


def q_disponible(ids, champ='pk'):
    """
    `Exists` : l'article (lu par `champ`) est disponible dans l'un des
    entrepôts `ids`.
    """
    return Exists(
        disponibilites_vivantes().filter(
            product_id=OuterRef(champ), warehouse_id__in=list(ids),
        )
    )


def filtrer_disponibles(queryset, ids, *, champ='pk'):
    """
    Les articles disponibles dans l'un des entrepôts `ids`.

    `None` : aucune restriction (le propriétaire, la case « consulter tous »
    qui élargit) ; `[]` : AUCUN article. ⚠ Il n'y a PLUS d'exception pour les
    articles non suivis : un service se rend disponible comme le reste.
    """
    if ids is None:
        return queryset
    ids = list(ids)
    if not ids:
        return queryset.none()
    return queryset.filter(q_disponible(ids, champ=champ))


def filtrer_hors_assortiment(queryset, entrepot_id):
    """Le catalogue MOINS ce qui est disponible dans `entrepot_id` : ce qu'on peut y ajouter."""
    return queryset.exclude(q_disponible([entrepot_id]))


def filtrer_nulle_part(queryset):
    """Les articles disponibles dans AUCUN entrepôt : ceux qu'il reste à affecter."""
    return queryset.exclude(
        Exists(disponibilites_vivantes().filter(product_id=OuterRef('pk')))
    )


def q_ligne_disponible():
    """
    `Exists` à poser sur une requête de `Stock` : la ligne relève d'une paire
    disponible. Sans lui, la ligne à zéro d'un article retiré s'afficherait « en
    rupture » dans un rayon où il n'est plus vendu.
    """
    return Exists(
        disponibilites_vivantes().filter(
            product_id=OuterRef('product_id'), warehouse_id=OuterRef('warehouse_id'),
        )
    )


def indisponibles(product_ids, entrepot_id) -> set:
    """Les identifiants de `product_ids` qui ne sont PAS disponibles dans `entrepot_id`."""
    demandes = {str(p) for p in product_ids if p}
    if not demandes or not entrepot_id:
        return set()
    presents = {
        str(p) for p in disponibilites_vivantes().filter(
            warehouse_id=entrepot_id, product_id__in=list(demandes),
        ).values_list('product_id', flat=True)
    }
    return demandes - presents


def entrepots_de(product_id) -> list:
    """Les entrepôts où l'article est disponible."""
    return list(
        disponibilites_vivantes().filter(product_id=product_id)
        .values_list('warehouse_id', flat=True)
    )


def est_disponible(product_id, entrepot_id) -> bool:
    return disponibilites_vivantes().filter(
        product_id=product_id, warehouse_id=entrepot_id,
    ).exists()


# ─── Les exigences ────────────────────────────────────────────────────────────

def _nom_entrepot(entrepot_id):
    from apps.inventory.models import Warehouse

    nom = Warehouse._base_manager.filter(id=entrepot_id).values_list('name', flat=True).first()
    return (entrepot_id, nom or '')


def _noms_articles(product_ids, entrepot_id=None):
    """
    `[(id, nom)]` des articles, lus dans l'organisation de l'ENTREPÔT.

    ⚠ Un refus NOMME ses articles : lire un nom hors de l'organisation de
      l'entrepôt confirmerait au client qu'un article d'autrui existe, à partir
      d'un identifiant qu'il aurait glissé dans son envoi. Hors organisation,
      l'article reste cité sans nom.
    """
    from apps.inventory.models import Warehouse
    from apps.products.models import Product

    ids = [str(p) for p in product_ids]
    articles = Product._base_manager.filter(id__in=ids)
    if entrepot_id:
        org = Warehouse._base_manager.filter(id=entrepot_id).values_list('organization_id', flat=True).first()
        articles = articles.filter(organization_id=org)
    noms = {str(i): n for i, n in articles.values_list('id', 'name')}
    return sorted(((i, noms.get(i, 'Article inconnu')) for i in ids), key=lambda a: a[1])


def exiger_disponibles(product_ids, entrepot_id, *, verbe=''):
    """
    Lève `DisponibiliteRefusee` si l'un des articles n'est pas disponible dans
    l'entrepôt. Ne verrouille rien : c'est le contrôle d'un formulaire, avant
    toute écriture.
    """
    manquants = indisponibles(product_ids, entrepot_id)
    if manquants and not tolerer(manquants, entrepot_id):
        raise DisponibiliteRefusee(
            _noms_articles(manquants, entrepot_id), _nom_entrepot(entrepot_id), verbe,
        )


def exiger_disponible_ici(product_id, entrepot_id, *, verbe=''):
    """
    Lève `DisponibiliteRefusee` si l'article n'est pas disponible ici, en
    VERROUILLANT la ligne de disponibilité : un retrait concurrent attendra la
    fin de l'entrée qui la remplit. À appeler sous un `atomic`, avant le verrou
    de la ligne de stock.
    """
    ProductAvailability, _ = _modeles()
    ligne = (
        ProductAvailability._base_manager.select_for_update()
        .filter(product_id=product_id, warehouse_id=entrepot_id)
        .values_list('is_deleted', flat=True)
        .first()
    )
    if (ligne is None or ligne) and not tolerer({str(product_id)}, entrepot_id):
        raise DisponibiliteRefusee(
            _noms_articles([product_id], entrepot_id), _nom_entrepot(entrepot_id), verbe,
        )


def peut_gerer(membership) -> bool:
    """Le membre a-t-il le droit de gérer l'assortiment (sur ses entrepôts d'action) ?"""
    if membership is None:
        return False
    from apps.core.warehouse_scope import permissions_effectives

    return PERMISSION in permissions_effectives(membership)


def exiger_gestion(membership, entrepot_ids, *, champ='warehouses'):
    """
    Le membre peut-il gérer l'assortiment de CES entrepôts ?

    Le droit, puis chaque entrepôt : de l'organisation, actif, et où le membre
    peut AGIR (la case « consulter tous » n'ouvre que la lecture).
    """
    from apps.core.warehouse_scope import exiger_entrepot_actionnable

    if not peut_gerer(membership):
        raise GestionRefusee(
            "Vous n'avez pas le droit de gérer la disponibilité des articles."
        )
    for wid in entrepot_ids:
        exiger_entrepot_actionnable(membership, wid, champ=champ)


# ─── Les gestes ───────────────────────────────────────────────────────────────

def _paires(produits, entrepots):
    return [(str(p), str(w)) for p in dict.fromkeys(str(x) for x in produits)
            for w in dict.fromkeys(str(y) for y in entrepots)]


def _evenements(organization, paires, action, origine, user, reference, operation_id):
    _, ProductAvailabilityEvent = _modeles()
    ProductAvailabilityEvent.objects.bulk_create([
        ProductAvailabilityEvent(
            organization_id=_org_id(organization), product_id=p, warehouse_id=w,
            action=action, origine=origine, user=user,
            reference=reference or '', operation_id=operation_id,
        )
        for p, w in paires
    ])


@transaction.atomic
def rendre_disponible(
    organization, produits, entrepots, *, user=None, origine, reference='', operation_id=None,
):
    """
    Rend chaque article disponible dans chaque entrepôt.

    Rend `(ajoutes, deja)` : les paires rendues disponibles par ce geste, et
    celles qui l'étaient déjà (sans événement : rien n'a changé). Une ligne
    retirée est RESTAURÉE, pas recréée : le terminal garde son identifiant.

    ⚠ Ne contrôle aucun droit : c'est l'appelant qui l'a fait
      (`exiger_gestion`), ou c'est une correction voulue par la règle.

    ⚠ DEUX GESTES SIMULTANÉS SUR UNE PAIRE NEUVE ne trouvent aucune ligne à
      verrouiller, et les deux l'insèrent : le second bute sur la contrainte
      d'unicité une fois le premier validé. On relit alors, et la paire est
      « déjà disponible » ; sans cette reprise, l'acte rendait 500 au
      back-office et `retry` sans fin au journal du terminal.
    """
    paires = _paires(produits, entrepots)
    if not paires:
        return [], []
    try:
        with transaction.atomic():
            return _rendre_disponible(
                organization, paires, user=user, origine=origine,
                reference=reference, operation_id=operation_id,
            )
    except IntegrityError:
        return _rendre_disponible(
            organization, paires, user=user, origine=origine,
            reference=reference, operation_id=operation_id,
        )


def _rendre_disponible(organization, paires, *, user, origine, reference, operation_id):
    from apps.core.bulk import bulk_update_rows

    ProductAvailability, _ = _modeles()
    pids = {p for p, _ in paires}
    wids = {w for _, w in paires}
    existantes = {
        (str(l.product_id), str(l.warehouse_id)): l
        for l in ProductAvailability._base_manager.select_for_update().filter(
            product_id__in=pids, warehouse_id__in=wids,
        )
    }

    maintenant = timezone.now()
    a_creer, a_restaurer, deja = [], [], []
    for paire in paires:
        ligne = existantes.get(paire)
        if ligne is None:
            a_creer.append(paire)
        elif ligne.is_deleted:
            a_restaurer.append(ligne)
        else:
            deja.append(paire)

    if a_creer:
        ProductAvailability._base_manager.bulk_create([
            ProductAvailability(
                organization_id=_org_id(organization), product_id=p, warehouse_id=w,
                since=maintenant, by=user,
            )
            for p, w in a_creer
        ])
    if a_restaurer:
        # ⚠ `bulk_update_rows` pose `updated_at` : sans lui, la ligne restaurée
        # resterait derrière le curseur du tirage, et le terminal continuerait de
        # la croire retirée.
        bulk_update_rows(
            ProductAvailability._base_manager.filter(id__in=[l.id for l in a_restaurer]),
            is_deleted=False, deleted_at=None, since=maintenant, by=user,
        )

    ajoutes = a_creer + [(str(l.product_id), str(l.warehouse_id)) for l in a_restaurer]
    if ajoutes:
        _, Event = _modeles()
        _evenements(organization, ajoutes, Event.Action.AJOUT, origine, user, reference, operation_id)
    return ajoutes, deja


def bloquants_par_paire(organization, paires):
    """
    `{(product_id, warehouse_id): [(code, message), …]}` : ce qui interdit de
    retirer chaque paire, en une lecture par cause pour tout le lot.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ ON NE RETIRE PAS UN ARTICLE QU'UN DOCUMENT ENCORE OUVERT ATTEND ICI.     │
    │                                                                          │
    │ Commande d'achat pas entièrement reçue, réception en brouillon,          │
    │ ajustement en attente, devis encore valable, réquisition ouverte : le    │
    │ retrait passerait, et le document serait refusé PLUS TARD, à la          │
    │ réception, à l'approbation ou à la conversion, devant le fournisseur ou  │
    │ le client. On nomme le document, comme pour un transfert.                │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    from apps.inventory.models import Stock, StockTransfer, StockTransferItem
    from apps.inventory.verrous import sessions_qui_verrouillent

    bloquants = defaultdict(list)
    if not paires:
        return bloquants
    pids = {p for p, _ in paires}
    wids = {w for _, w in paires}
    voulues = set(paires)

    # Stock et réservé, toutes variantes et tous emplacements de la paire.
    sommes = (
        Stock.objects.filter(organization=organization, product_id__in=pids, warehouse_id__in=wids)
        .order_by()
        .values('product_id', 'warehouse_id')
        .annotate(q=Sum('quantity'), r=Sum('reserved_quantity'))
    )
    for ligne in sommes:
        paire = (str(ligne['product_id']), str(ligne['warehouse_id']))
        if paire not in voulues:
            continue
        if (ligne['q'] or ZERO) != ZERO:
            bloquants[paire].append((
                'stock_restant',
                "il reste du stock dans cet entrepôt : transférez-le ou ajustez-le à zéro d'abord",
            ))
        if (ligne['r'] or ZERO) != ZERO:
            bloquants[paire].append((
                'stock_reserve',
                "une partie du stock est réservée (devis converti) : libérez-la d'abord",
            ))

    # Un transfert en route qui le porte, depuis ou vers cet entrepôt.
    en_route = (
        StockTransferItem.objects.filter(
            organization=organization, product_id__in=pids,
            transfer__is_deleted=False,
        )
        .filter(Q(transfer__source_warehouse_id__in=wids) | Q(transfer__destination_warehouse_id__in=wids))
        .exclude(transfer__status__in=[StockTransfer.Status.COMPLETED, StockTransfer.Status.CANCELLED])
        .values_list('product_id', 'transfer__source_warehouse_id',
                     'transfer__destination_warehouse_id', 'transfer__reference')
    )
    for pid, source, destination, reference in en_route:
        for w in (source, destination):
            paire = (str(pid), str(w))
            if paire in voulues:
                bloquants[paire].append((
                    'transfert_en_route',
                    f"le transfert {reference} le porte encore : recevez-le ou annulez-le d'abord",
                ))

    # Un inventaire en cours qui le verrouille dans cet entrepôt.
    # ⚠ L'inventaire rend des UUID : comparés à nos chaînes, l'intersection
    # serait toujours vide et ce blocage ne mordrait jamais.
    par_entrepot = defaultdict(set)
    for p, w in paires:
        par_entrepot[w].add(uuid.UUID(p))
    for w, produits in par_entrepot.items():
        for pid, session in sessions_qui_verrouillent(organization, w, produits).items():
            bloquants[(str(pid), str(w))].append((
                'inventaire_en_cours',
                f"l'inventaire {session.reference} le compte : validez-le ou annulez-le d'abord",
            ))

    for paire, code, message in _documents_ouverts(organization, pids, wids, voulues):
        bloquants[paire].append((code, message))
    return bloquants


def _documents_ouverts(organization, pids, wids, voulues):
    """
    Les documents encore ouverts qui portent chaque paire, une lecture par
    genre de document : `[(paire, code, message)]`, les références citées.
    """
    from django.db.models import F

    from apps.inventory.models import StockAdjustment, StockAdjustmentItem
    from apps.purchases.models import (
        GoodsReceipt,
        GoodsReceiptItem,
        PurchaseOrder,
        PurchaseOrderItem,
        Requisition,
        RequisitionItem,
    )
    from apps.sales.models import Quotation, QuotationItem

    # (code, lignes du document, chemin de l'entrepôt, chemin de la référence, conseil)
    genres = (
        (
            'commande_ouverte',
            PurchaseOrderItem.objects.filter(
                purchase_order__is_deleted=False,
                purchase_order__status__in=[
                    PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.SENT,
                    PurchaseOrder.Status.CONFIRMED, PurchaseOrder.Status.PARTIALLY_RECEIVED,
                ],
                # Une ligne entièrement reçue n'attend plus rien.
                quantity_received__lt=F('quantity_ordered'),
            ),
            'purchase_order__warehouse_id', 'purchase_order__reference',
            ("la commande", "les commandes", "réceptionnez-la ou annulez-la d'abord",
             "réceptionnez-les ou annulez-les d'abord"),
        ),
        (
            'reception_en_attente',
            GoodsReceiptItem.objects.filter(
                goods_receipt__is_deleted=False,
                goods_receipt__status=GoodsReceipt.Status.DRAFT,
            ),
            'goods_receipt__warehouse_id', 'goods_receipt__reference',
            ("la réception", "les réceptions", "validez-la ou annulez-la d'abord",
             "validez-les ou annulez-les d'abord"),
        ),
        (
            'ajustement_en_attente',
            StockAdjustmentItem.objects.filter(
                adjustment__is_deleted=False,
                adjustment__status__in=[StockAdjustment.Status.DRAFT, StockAdjustment.Status.PENDING],
            ),
            'adjustment__warehouse_id', 'adjustment__reference',
            ("l'ajustement", "les ajustements", "approuvez-le ou rejetez-le d'abord",
             "approuvez-les ou rejetez-les d'abord"),
        ),
        (
            'devis_ouvert',
            QuotationItem.objects.filter(
                quotation__is_deleted=False,
                quotation__status__in=[
                    Quotation.Status.DRAFT, Quotation.Status.SENT, Quotation.Status.ACCEPTED,
                ],
                # Un devis périmé ne se convertit plus : il ne bloque pas à jamais.
                quotation__valid_until__gte=timezone.localdate(),
            ),
            'quotation__warehouse_id', 'quotation__reference',
            ("le devis", "les devis", "convertissez-le ou laissez-le expirer d'abord",
             "convertissez-les ou laissez-les expirer d'abord"),
        ),
        (
            'requisition_ouverte',
            RequisitionItem.objects.filter(
                requisition__is_deleted=False,
                requisition__status__in=[
                    Requisition.Status.DRAFT, Requisition.Status.SUBMITTED,
                ],
            ),
            'requisition__warehouse_id', 'requisition__reference',
            ("la réquisition", "les réquisitions", "tranchez-la ou annulez-la d'abord",
             "tranchez-les ou annulez-les d'abord"),
        ),
    )

    resultat = []
    for code, lignes, chemin_entrepot, chemin_reference, mots in genres:
        refs = defaultdict(list)
        for pid, wid, ref in (
            lignes.filter(organization=organization, product_id__in=pids)
            .filter(**{f'{chemin_entrepot}__in': wids})
            .order_by(chemin_reference)
            .values_list('product_id', chemin_entrepot, chemin_reference)
            .distinct()
        ):
            paire = (str(pid), str(wid))
            if paire in voulues and ref not in refs[paire]:
                refs[paire].append(ref)
        un, plusieurs, conseil_un, conseil_plusieurs = mots
        for paire, references in refs.items():
            seul = len(references) == 1
            message = (
                f"{un if seul else plusieurs} {_citer(references)} "
                f"{'le porte' if seul else 'le portent'} encore : "
                f"{conseil_un if seul else conseil_plusieurs}"
            )
            resultat.append((paire, code, message))
    return resultat


def bloquants_de_retrait(organization, product_id, entrepot_id):
    """La liste `(code, message)` de ce qui interdit de retirer cet article de cet entrepôt."""
    paire = (str(product_id), str(entrepot_id))
    return bloquants_par_paire(organization, [paire]).get(paire, [])


@transaction.atomic
def retirer(
    organization, produits, entrepots, *, user=None, origine, operation_id=None, tout_ou_rien=False,
):
    """
    Retire chaque article de chaque entrepôt.

    Rend `(retires, refus)` : les paires retirées, et `[(paire, code, message)]`
    pour celles qu'un blocage a retenues. Une paire déjà absente n'est ni l'un ni
    l'autre. ``tout_ou_rien`` : le premier refus lève `RetraitRefuse` et rien n'est
    retiré (le geste unitaire de la fiche).
    """
    from apps.core.bulk import bulk_update_rows

    ProductAvailability, Event = _modeles()
    paires = _paires(produits, entrepots)
    if not paires:
        return [], []

    pids = {p for p, _ in paires}
    wids = {w for _, w in paires}
    vivantes = {
        (str(l.product_id), str(l.warehouse_id)): l
        for l in ProductAvailability._base_manager.select_for_update().filter(
            product_id__in=pids, warehouse_id__in=wids, is_deleted=False,
        )
    }
    candidates = [p for p in paires if p in vivantes]
    bloquants = bloquants_par_paire(organization, candidates)

    retires = [p for p in candidates if not bloquants.get(p)]
    bloquees = [p for p in candidates if bloquants.get(p)]

    refus = []
    if bloquees:
        noms = dict(_noms_articles({p for p, _ in bloquees}))
        noms_entrepots = {w: _nom_entrepot(w)[1] for w in {w for _, w in bloquees}}
        for paire in bloquees:
            causes = bloquants[paire]
            message = (
                f"« {noms.get(paire[0], '')} » ne peut pas être retiré de l'entrepôt "
                f"« {noms_entrepots[paire[1]]} » : " + ' ; '.join(m for _, m in causes) + '.'
            )
            if tout_ou_rien:
                raise RetraitRefuse(message, causes[0][0])
            refus.append((paire, causes[0][0], message))

    if retires:
        bulk_update_rows(
            ProductAvailability._base_manager.filter(id__in=[vivantes[p].id for p in retires]),
            is_deleted=True, deleted_at=timezone.now(),
        )
        _evenements(organization, retires, Event.Action.RETRAIT, origine, user, '', operation_id)
    return retires, refus


@transaction.atomic
def copier_assortiment(organization, depuis_id, vers_id, *, user=None, origine=None):
    """
    Rend disponibles dans `vers_id` tous les articles disponibles dans
    `depuis_id`. AJOUTE seulement, ne retire jamais : copier un assortiment ne
    doit pas vider un entrepôt qu'on complète.
    """
    _, Event = _modeles()
    produits = list(
        disponibilites_vivantes().filter(organization=organization, warehouse_id=depuis_id)
        .values_list('product_id', flat=True)
    )
    ajoutes, _ = rendre_disponible(
        organization, produits, [vers_id], user=user,
        origine=origine or Event.Origine.COPIE,
    )
    return ajoutes


def retablir_si_retire(organization, product_id, entrepot_id, *, user=None, origine, reference=''):
    """
    Rend l'article disponible d'office s'il ne l'est plus : la remise en stock
    CORRECTIVE (retour client, annulation) ne doit jamais être refusée. Tracé.
    Rend vrai si un geste a eu lieu.
    """
    if not product_id or not entrepot_id:
        return False
    ajoutes, _ = rendre_disponible(
        organization, [product_id], [entrepot_id], user=user, origine=origine, reference=reference,
    )
    return bool(ajoutes)


def effacer_entrepot(organization, entrepot_id):
    """
    Retire tout l'assortiment d'un entrepôt qu'on SUPPRIME (`entrepots.supprimer`).

    Pas de blocage à vérifier : la suppression d'un entrepôt est déjà refusée tant
    qu'il porte du stock, un transfert en route ou un inventaire. Pas
    d'événement non plus : c'est l'entrepôt qui disparaît, pas une décision sur
    ses articles. Les pierres tombales (`updated_at` posé) font disparaître ces
    lignes des terminaux.
    """
    from apps.core.bulk import bulk_update_rows

    ProductAvailability, _ = _modeles()
    return bulk_update_rows(
        ProductAvailability._base_manager.filter(
            organization=organization, warehouse_id=entrepot_id, is_deleted=False,
        ),
        is_deleted=True, deleted_at=timezone.now(),
    )


# ─── La tolérance d'un terminal qui n'appliquait pas la règle ─────────────────

@dataclass(frozen=True)
class _Tolerance:
    organization: object
    user: object
    operation_id: object


#: Posée par le journal autour d'un acte que le terminal n'a PAS fait sous la
#: règle (`apps.sync.operations`), `None` partout ailleurs.
_tolerance = ContextVar('tolerance_assortiment', default=None)


@contextmanager
def tolerance_du_terminal(organization, *, user=None, operation_id=None):
    """
    Un acte du journal que son terminal a fait SANS appliquer la règle.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LA RÈGLE S'APPLIQUE À UN ACTE SI LE TERMINAL L'APPLIQUAIT QUAND IL L'A  │
    │ FAIT, ET SEULEMENT ALORS.                                                │
    │                                                                          │
    │ Le terminal marque chaque acte mis en file une fois la table des         │
    │ disponibilités tirée en entier (`regle_assortiment`). Un acte sans cette │
    │ marque vient d'un binaire qui ignore la règle (3.2.0), ou d'un 3.3.0     │
    │ avant son premier tirage complet : son comptoir vendait tout le          │
    │ catalogue, son ticket est déjà sorti, et le refuser maintenant mettrait  │
    │ en quarantaine une vente légitime ou une livraison bien reçue. Sous      │
    │ cette tolérance, les exigences rendent les articles manquants            │
    │ disponibles d'office dans l'entrepôt de l'acte, tracé                    │
    │ (`compat_terminal`, avec l'identifiant de l'opération), au lieu de       │
    │ refuser.                                                                 │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ La marque vient du CLIENT, au même niveau de confiance que `occurred_at`
      : un client modifié peut l'omettre. Il n'y gagne que de vendre ou d'entrer
      des articles, dans son propre périmètre d'action (le serializer refuse
      ensuite le reste, et l'`atomic` de l'opération défait la mise à
      disposition avec lui).

    Le rétablissement passe par le JETON de `ContextVar`, comme l'horloge de
    l'acte : les opérations d'un lot se rejouent l'une après l'autre.
    """
    jeton = _tolerance.set(_Tolerance(organization, user, operation_id))
    try:
        yield
    finally:
        _tolerance.reset(jeton)


def _uuid_ou_rien(valeur):
    try:
        return uuid.UUID(str(valeur)) if valeur else None
    except (TypeError, ValueError):
        return None


def tolerer(manquants, entrepot_id) -> bool:
    """
    Sous une tolérance, rend `manquants` disponibles dans `entrepot_id` et rend
    vrai. Hors tolérance, ou si l'entrepôt ou l'un des articles n'est pas de
    l'établissement de l'acte, rend faux : la règle s'applique, et le refus
    nomme les articles.

    ⚠ L'entrepôt et les articles viennent du CORPS d'une opération : sans ce
      contrôle, on rendrait disponible l'article d'un autre dans l'entrepôt
      d'un autre.
    """
    tolerance = _tolerance.get()
    if tolerance is None or not manquants or not entrepot_id:
        return False
    from apps.inventory.models import ProductAvailabilityEvent, Warehouse
    from apps.products.models import Product

    org_id = _org_id(tolerance.organization)
    if not Warehouse._base_manager.filter(
        id=entrepot_id, organization_id=org_id, is_deleted=False,
    ).exists():
        return False
    demandes = {str(m) for m in manquants}
    a_moi = {
        str(i) for i in Product._base_manager.filter(
            id__in=list(demandes), organization_id=org_id,
        ).values_list('id', flat=True)
    }
    if a_moi != demandes:
        return False
    rendre_disponible(
        tolerance.organization, sorted(demandes), [entrepot_id], user=tolerance.user,
        origine=ProductAvailabilityEvent.Origine.COMPAT_TERMINAL,
        operation_id=_uuid_ou_rien(tolerance.operation_id),
    )
    return True
