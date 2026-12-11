"""
L'écriture d'un mouvement de stock, partagée par la vue et par le journal.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE CORPS VIVAIT DANS UN `perform_create`, DONC HORS D'ATTEINTE DU TERMINAL.  │
│                                                                              │
│ `stock_movement.create` appelait `serializer.save()` en direct. Résultat     │
│ mesuré : `quantity_before` reste nul, la contrainte NOT NULL rejette         │
│ l'insertion, l'opération part en quarantaine - et le stock n'a jamais bougé. │
│ Depuis le lot 7, aucune entrée de stock saisie sur un terminal n'est arrivée.│
│                                                                              │
│ Ce n'est pas le mouvement qui compte, c'est son EFFET : verrou sur la ligne  │
│ de stock, lot FIFO à l'entrée, consommation FIFO à la sortie, coût moyen     │
│ pondéré, partage scellé/vrac. Un mouvement écrit sans que `Stock` bouge est  │
│ pire qu'un mouvement refusé : l'historique dit qu'on a reçu dix bouteilles,  │
│ et le rayon n'en sait rien.                                                  │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.warehouse_scope import exiger_entrepot_actionnable_requete

from .models import STOCK_OUT_MOVEMENT_TYPES, Stock

#: Sorties dont les lots se consomment en FIFO.
#:
#: Dérivée de `STOCK_OUT_MOVEMENT_TYPES`, et non recopiée : c'est la même
#: question (« qu'est-ce qui sort du stock ? »), et les deux copies avaient déjà
#: divergé sur `production_out`. Voir l'encadré de la source.
SORTIES_FIFO = list(STOCK_OUT_MOVEMENT_TYPES)

#: Sorties qui prennent d'abord ce qui ne se vend plus (`lots.COMPTAGE`) : ce
#: qu'on jette, qu'on constate manquant ou qu'on rend au fournisseur. Les
#: autres (casse, production, vente saisie à la main) prennent la marchandise
#: dans l'ordre de la vente.
SORTIES_EN_ORDRE_DE_COMPTAGE = frozenset({'expired', 'adjustment_out', 'return_out'})

#: Sorties qui peuvent désigner un LOT précis (retirer un lot périmé, rendre
#: un lot au fournisseur, constater la casse d'un lot).
SORTIES_A_LOT_CHOISI = frozenset({'expired', 'damage', 'adjustment_out', 'return_out'})


def ordre_de_sortie(type_mouvement) -> str:
    from . import lots

    return lots.COMPTAGE if type_mouvement in SORTIES_EN_ORDRE_DE_COMPTAGE else lots.VENTE


def create_stock_movement(serializer, *, organization, user, request=None, **extra):
    """
    Écrit le mouvement ET son effet sur le stock. Appelé par la vue ET le journal.

    ``request`` sert au seul contrôle de périmètre entrepôt ; il est exigé dès
    qu'il est fourni, comme la vue l'exige (l'entrepôt n'est jamais facultatif
    sur un mouvement).

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ CETTE ENVELOPPE N'EST PAS ATOMIQUE - MAIS CE N'EST PLUS ELLE QUI TIENT   │
    │ LE RÉSEAU HORS DES VERROUS.                                              │
    │                                                                          │
    │ L'écriture est dans `_ecrire_mouvement`, qui garde le `atomic` et ses    │
    │ deux `select_for_update` (la ligne de stock, puis l'article). Le          │
    │ SIGNALEMENT est ici, donc hors de ce `atomic` - QUAND C'EST LA VUE QUI   │
    │ APPELLE, et seulement alors.                                             │
    │                                                                          │
    │ ⚠ SUR LE CHEMIN DU JOURNAL, CETTE SCISSION NE DÉVERROUILLE RIEN.        │
    │   `sync/operations.py` ouvre un `atomic` autour de CHAQUE gestionnaire - │
    │   §5.5 l'exige : la trace `SyncOperation` s'écrit dans le même `atomic`  │
    │   que l'effet. Le `atomic` de `_ecrire_mouvement` n'y est donc qu'un     │
    │   POINT DE SAUVEGARDE, et ses deux verrous de ligne tiennent jusqu'au    │
    │   commit EXTÉRIEUR, c'est-à-dire pendant tout ce qui suit cet appel. La  │
    │   version précédente de cet encadré affirmait « après le commit, verrous │
    │   relâchés » : c'était vrai d'un appelant sur deux.                      │
    │                                                                          │
    │ CE QUI TIENT LE RÉSEAU DEHORS EST `transaction.on_commit`, dans          │
    │ `notifications.services._pousser` - le seul endroit qui le puisse, étant │
    │ en aval des DEUX appelants et des huit chemins qui préviennent. L'alerte │
    │ et ses notifications s'écrivent toujours ici, dans la transaction de     │
    │ l'appelant ; seul l'envoi attend le commit, et il part désormais en      │
    │ tâche. Un acte défait ne fait donc plus sonner un téléphone pour une     │
    │ notification que le rollback vient d'effacer.                            │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ LA SCISSION RESTE, POUR CE QU'ELLE TIENT VRAIMENT : sur le chemin de la
    vue, une alerte qui échoue à s'écrire - le `DataError` d'un titre trop long
    - ne défait pas le mouvement du magasinier. Sur le chemin du journal elle
    ne tient même pas cela : l'écriture de l'alerte est dans le `atomic`
    extérieur, et c'est `borner_titre` qui empêche ce défaut, pas cette
    enveloppe.

    ⚠ L'ANCIEN ENCADRÉ REFUSAIT `on_commit` « PARCE QUE LES QUATRE TESTS DE
    `SortieDeStockTests` DEVIENDRAIENT AVEUGLES ». C'était faux, et la mesure
    portait sur un AUTRE changement : ces quatre tests
    (`notifications/tests/test_livraison_alertes.py`) appellent `sortie_de_stock`
    et n'observent que des LIGNES, l'`Alert` et ses `Notification`. Aucun ne
    regarde l'envoi, aucun ne remplace `envoyer`, et aucun n'entre même dans
    cette fonction. Différer le seul ENVOI les laisse verts sans toucher une
    ligne - seuls les six de `test_push.py::AdressageTests` l'observent, et le
    MOMENT de l'envoi se démontre sous `TransactionTestCase`, seule enveloppe
    où un commit a réellement lieu.
    """
    mouvement = _ecrire_mouvement(
        serializer, organization=organization, user=user, request=request, **extra
    )

    # ⚠ LA SORTIE SE SIGNALE DEPUIS LE SERVICE, PAS DEPUIS LA VUE : un
    # mouvement se saisit au back-office ET par le journal du terminal, et le
    # brancher sur la vue laisserait muet tout ce qui vient du comptoir. Une
    # vente n'y entre pas - voir `SORTIES_SIGNALEES`.
    from apps.notifications.services import sortie_de_stock

    sortie_de_stock(mouvement)

    return mouvement


@transaction.atomic
def _ecrire_mouvement(serializer, *, organization, user, request=None, **extra):
    """L'écriture seule : le mouvement, le stock, les lots, les prix.

    Tenue sous `atomic` avec ses verrous. **Rien de réseau ne doit entrer
    ici** - voir l'encadré de `create_stock_movement`.
    """
    from . import lots
    from .models import STOCK_IN_MOVEMENT_TYPES
    from .packaging import PackagingService
    from .verrous import exiger_hors_inventaire

    data = serializer.validated_data
    if request is not None:
        exiger_entrepot_actionnable_requete(request, data['warehouse'].id)

    produit = data['product']
    # Le verrou d'inventaire, AVANT tout verrou de ligne : voir `verrous.py`.
    exiger_hors_inventaire(organization, data['warehouse'].id, [produit.id])
    # Puis l'assortiment, en VERROUILLANT la ligne de disponibilité : un retrait
    # concurrent attend la fin de cette écriture. Ordre des verrous : inventaire,
    # disponibilité, stock.
    from apps.inventory.assortiment import exiger_disponible_ici

    exiger_disponible_ici(produit.id, data['warehouse'].id)
    cout_catalogue = produit.cost_price if produit.cost_price else Decimal('0.00')
    stock, cree = Stock.objects.select_for_update().get_or_create(
        organization=organization,
        product=produit,
        variant=data.get('variant'),
        warehouse=data['warehouse'],
        defaults={'quantity': Decimal('0.000'), 'avg_cost': cout_catalogue},
    )

    quantite_avant = stock.quantity
    cout_unitaire = data.get('unit_cost') or Decimal('0.00')
    type_mouvement = data.get('movement_type', '')

    # Un stock existant sans coût moyen démarre sur celui du catalogue.
    if not cree and stock.avg_cost == 0 and cout_catalogue > 0:
        stock.avg_cost = cout_catalogue

    # Une sortie ne passe jamais sous zéro : refusée AVANT de consommer les
    # lots, avec un motif qui nomme l'article et l'entrepôt.
    if data['quantity'] < 0:
        PackagingService.exiger_disponible(stock, produit, -data['quantity'])

    # Les lots, AVANT `stock.save()` : une sortie lit le stock total en base
    # pour savoir ce que les lots ne couvrent pas (voir `lots.sortir`).
    lot = None
    prises = []
    if data['quantity'] > 0 and type_mouvement in STOCK_IN_MOVEMENT_TYPES:
        prises = [lots.entrer(
            organization=organization,
            product=produit,
            variant=data.get('variant'),
            warehouse=data['warehouse'],
            quantite=data['quantity'],
            cout=cout_unitaire if cout_unitaire > 0 else cout_catalogue,
            user=user,
            peremption=data.get('expiry_date'),
            emplacement=data.get('location'),
            notes=data.get('notes', ''),
        )]
        lot = lots.lot_principal(prises)
    elif data['quantity'] < 0 and type_mouvement in SORTIES_FIFO:
        prises = lots.sortir(
            organization=organization,
            product=produit,
            variant=data.get('variant'),
            warehouse=data['warehouse'],
            quantite=abs(data['quantity']),
            ordre=ordre_de_sortie(type_mouvement),
            user=user,
            # Un lot CHOISI (retirer un lot périmé) se prend exactement.
            lot_choisi=data.get('batch'),
            notes=data.get('notes', ''),
        )
        lot = lots.lot_principal(prises)

    # Coût moyen pondéré, sur les seules entrées valorisées.
    if data['quantity'] > 0 and cout_unitaire > 0:
        if stock.quantity > 0:
            valeur_existante = stock.quantity * stock.avg_cost
            valeur_entrante = data['quantity'] * cout_unitaire
            stock.avg_cost = (
                (valeur_existante + valeur_entrante) / (stock.quantity + data['quantity'])
            ).quantize(Decimal('0.01'))
        else:
            stock.avg_cost = cout_unitaire

    # Part de la saisie exprimée à l'unité : elle alimente (ou prélève) le vrac.
    # Une entrée en conditionnements entiers laisse le vrac inchangé, puisque
    # les emballages arrivent scellés.
    delta_vrac = data.get('input_loose_quantity')
    if delta_vrac is None:
        # Quantité simple : sans indication de conditionnement, elle porte sur
        # des unités hors emballage.
        PackagingService.apply_base_delta(stock, produit, data['quantity'])
    else:
        # « X contenants + Y unités » : chaque part va dans son compteur, sans
        # jamais se convertir dans l'autre.
        signe = -1 if data['quantity'] < 0 else 1
        delta_contenants = data.get('input_package_quantity') or Decimal('0.000')
        PackagingService.apply_delta(
            stock, produit,
            delta_packages=signe * abs(delta_contenants),
            delta_loose=signe * abs(delta_vrac),
        )
    stock.last_movement_at = timezone.now()
    stock.save()

    mouvement = serializer.save(
        organization=organization,
        batch=lot,
        quantity_before=quantite_avant,
        quantity_after=stock.quantity,
        created_by=user,
        **extra,
    )
    lots.rattacher(prises, mouvement)

    # Report des prix sur la fiche produit, EN DERNIER et dans la même
    # transaction. En dernier parce que l'initialisation d'`avg_cost` ci-dessus
    # lit `product.cost_price` : écrire la fiche avant ferait démarrer un stock
    # neuf au nouveau prix au lieu de l'ancien.
    prix = serializer.validated_data.get('_product_prices')
    if prix:
        from apps.products.models import Product
        from apps.products.pricing import ProductPricingService

        # Verrou pris APRÈS celui du stock : ordre d'acquisition constant,
        # sinon deux approvisionnements simultanés peuvent s'interbloquer.
        verrouille = Product.objects.select_for_update().get(pk=produit.pk)
        ProductPricingService.apply(verrouille, prix)

    return mouvement
