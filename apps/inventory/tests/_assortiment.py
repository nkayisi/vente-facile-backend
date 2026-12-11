"""
Les tests écrits AVANT l'assortiment, et ce qu'il leur faut désormais.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN ARTICLE N'EST DISPONIBLE QUE LÀ OÙ ON L'A RENDU DISPONIBLE.               │
│                                                                              │
│ Les tests de conditionnement, de dette, de transfert ou de parité du        │
│ journal créent leurs articles par `Product.objects.create`, puis les        │
│ vendent, les reçoivent ou les transfèrent : ils éprouvent TOUT AUTRE CHOSE   │
│ que l'assortiment, et la règle les refuse désormais. Ils reçoivent donc le   │
│ parc tel que la reprise l'a laissé pour le leur : chaque article disponible  │
│ dans chaque entrepôt de son établissement.                                   │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ JAMAIS POUR UN TEST DE L'ASSORTIMENT. Ce mixin rendrait disponible l'article
  dont le test vérifie justement le refus : les tests de la règle
  (`test_assortiment*.py`, `test_catalogue_par_entrepot.py`) posent leurs
  disponibilités eux-mêmes, une par une.

Les branchements sont faits à la classe (`setUpClass`), parce que beaucoup de
ces tests créent un article DANS la méthode, après leur `setUp`, et ne
rappellent pas `super().setUp()`.
"""
from django.db.models.signals import post_save

_UID_ARTICLE = 'tests-articles-disponibles-partout-article'
_UID_ENTREPOT = 'tests-articles-disponibles-partout-entrepot'


def _origine():
    from apps.inventory.models import ProductAvailabilityEvent

    return ProductAvailabilityEvent.Origine.REPRISE


def _article_cree(sender, instance, created, **kwargs):
    if not created:
        return
    from apps.inventory.assortiment import rendre_disponible
    from apps.inventory.models import Warehouse

    entrepots = list(
        Warehouse._base_manager.filter(
            organization_id=instance.organization_id, is_deleted=False,
        ).values_list('id', flat=True)
    )
    if entrepots:
        rendre_disponible(instance.organization, [instance.id], entrepots, origine=_origine())


def _entrepot_cree(sender, instance, created, **kwargs):
    if not created:
        return
    from apps.inventory.assortiment import rendre_disponible
    from apps.products.models import Product

    articles = list(
        Product._base_manager.filter(
            organization_id=instance.organization_id, is_deleted=False,
        ).values_list('id', flat=True)
    )
    if articles:
        rendre_disponible(instance.organization, articles, [instance.id], origine=_origine())


class ArticlesDisponiblesPartout:
    """
    Tout article créé pendant le test est disponible dans chaque entrepôt de son
    établissement, et tout entrepôt créé reçoit chaque article existant.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from apps.inventory.models import Warehouse
        from apps.products.models import Product

        post_save.connect(_article_cree, sender=Product, dispatch_uid=_UID_ARTICLE)
        post_save.connect(_entrepot_cree, sender=Warehouse, dispatch_uid=_UID_ENTREPOT)

        def debrancher():
            post_save.disconnect(sender=Product, dispatch_uid=_UID_ARTICLE)
            post_save.disconnect(sender=Warehouse, dispatch_uid=_UID_ENTREPOT)

        cls.addClassCleanup(debrancher)
