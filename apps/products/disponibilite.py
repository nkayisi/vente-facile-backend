"""
Les routes de la disponibilité d'un article, montées sur `ProductViewSet`.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CES VUES NE FONT QU'APPELER `apps/inventory/assortiment.py`.                │
│                                                                              │
│ Le droit (`exiger_gestion`), les blocages d'un retrait, la restauration     │
│ d'une ligne retirée et l'événement de chaque geste vivent dans le service.  │
│ Une règle écrite ici serait une seconde règle, et le journal du terminal    │
│ (qui appelle le même service) ne la verrait pas.                            │
└──────────────────────────────────────────────────────────────────────────────┘

Routes (toutes déclarées dans `ProductViewSet.action_permissions`) :

- `GET  products/{id}/availability/`          l'article, entrepôt par entrepôt ;
- `GET  products/{id}/availability/history/`  l'historique des gestes, paginé ;
- `POST products/{id}/make-available/`        `{warehouses}` ;
- `POST products/{id}/withdraw/`              `{warehouses}`, chaque refus nommé ;
- `POST products/availability/bulk/`          `{products ≤ 200, warehouses, action}` ;
- `GET  products/availability/summary/`       ce qu'il reste à affecter (propriétaire) ;
- `GET  products/availability/check/`         `?warehouse=&products=a,b` : les indisponibles.
"""
from decimal import Decimal

from django.db.models import Sum
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.core.accord import compte
from apps.core.warehouse_scope import (
    LECTURE,
    TOUT,
    entrepots_actionnables,
    entrepots_du_perimetre,
    get_membership_for_request,
)
from apps.inventory import assortiment

#: Le plafond d'une action groupée : au-delà, la requête tiendrait trop de
#: verrous à la fois, et l'écran ne pourrait pas lister les refus.
MAX_ARTICLES_GROUPES = 200


class _EntrepotsSerializer(serializers.Serializer):
    warehouses = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False,
        error_messages={'empty': "Choisissez au moins un entrepôt."},
    )


class _GroupeSerializer(_EntrepotsSerializer):
    products = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, max_length=MAX_ARTICLES_GROUPES,
        error_messages={
            'empty': "Choisissez au moins un article.",
            'max_length': f"Au plus {MAX_ARTICLES_GROUPES} articles à la fois.",
        },
    )
    action = serializers.ChoiceField(choices=['ajout', 'retrait'])


def _uniques(valeurs):
    return list(dict.fromkeys(str(v) for v in valeurs))


def _origines():
    from apps.inventory.models import ProductAvailabilityEvent

    return ProductAvailabilityEvent.Origine


def _noms(modele, ids):
    return {
        str(i): n for i, n in modele._base_manager.filter(id__in=list(ids)).values_list('id', 'name')
    }


def _refus_lisibles(refus):
    """`[(paire, code, message)]` → la forme JSON, articles et entrepôts nommés."""
    from apps.inventory.models import Warehouse
    from apps.products.models import Product

    produits = _noms(Product, {p for (p, _), _, _ in refus})
    entrepots = _noms(Warehouse, {w for (_, w), _, _ in refus})
    return [
        {
            'product': {'id': p, 'name': produits.get(p, '')},
            'warehouse': {'id': w, 'name': entrepots.get(w, '')},
            'code': code,
            'message': message,
        }
        for (p, w), code, message in refus
    ]


class DisponibiliteActionsMixin:
    """Les gestes de l'assortiment, vus depuis un article."""

    def _membre(self):
        return get_membership_for_request(self.request)

    def etat_de_disponibilite(self, product):
        """L'article, entrepôt par entrepôt, dans le périmètre de LECTURE du membre."""
        from apps.inventory.models import Stock, Warehouse

        m = self._membre()
        lisibles = entrepots_du_perimetre(m, LECTURE, TOUT) if m else None
        actionnables = entrepots_actionnables(m) if m else None
        gestion = assortiment.peut_gerer(m)

        entrepots = Warehouse.objects.filter(organization_id=product.organization_id)
        if lisibles is not None:
            entrepots = entrepots.filter(id__in=lisibles)
        entrepots = list(entrepots.order_by('-is_default', 'name'))

        dispos = {
            str(l.warehouse_id): l
            for l in assortiment.disponibilites_vivantes().filter(product_id=product.id)
        }
        pid = str(product.id)
        bloquants = assortiment.bloquants_par_paire(
            product.organization_id, [(pid, w) for w in dispos],
        )
        stocks = {
            str(r['warehouse_id']): r['q'] or Decimal('0')
            for r in Stock.objects.filter(product_id=product.id).order_by()
            .values('warehouse_id').annotate(q=Sum('quantity'))
        }

        lignes = []
        for w in entrepots:
            wid = str(w.id)
            ligne = dispos.get(wid)
            lignes.append({
                'id': wid,
                'name': w.name,
                'is_active': w.is_active,
                'disponible': ligne is not None,
                'depuis': ligne.since if ligne else None,
                'gerable': bool(
                    gestion and w.is_active
                    and (actionnables is None or w.id in actionnables)
                ),
                'stock': str(stocks.get(wid, Decimal('0'))),
                'bloquants': [
                    {'code': code, 'message': message}
                    for code, message in bloquants.get((pid, wid), [])
                ],
            })
        vus = {l['id'] for l in lignes}
        return {
            'product': {'id': pid, 'name': product.name},
            'peut_gerer': gestion,
            'entrepots': lignes,
            # Disponible dans des entrepôts que le membre ne lit pas : il ne les
            # voit pas, mais l'article n'est pas « nulle part » pour autant.
            'autres': len([w for w in dispos if w not in vus]),
            'nulle_part': not dispos,
        }

    @action(detail=True, methods=['get'])
    def availability(self, request, pk=None):
        return Response(self.etat_de_disponibilite(self.get_object()))

    @action(detail=True, methods=['get'], url_path='availability/history')
    def availability_history(self, request, pk=None):
        """L'historique des gestes de l'article, dans les entrepôts que le membre lit."""
        from apps.inventory.models import ProductAvailabilityEvent

        product = self.get_object()
        m = self._membre()
        lisibles = entrepots_du_perimetre(m, LECTURE, TOUT) if m else None
        evenements = (
            ProductAvailabilityEvent.objects.filter(product_id=product.id)
            .select_related('warehouse', 'user')
            .order_by('-created_at', '-id')
        )
        if lisibles is not None:
            evenements = evenements.filter(warehouse_id__in=lisibles)

        def ligne(e):
            return {
                'id': str(e.id),
                'action': e.action,
                'action_label': e.get_action_display(),
                'origine': e.origine,
                'origine_label': e.get_origine_display(),
                'warehouse': {'id': str(e.warehouse_id), 'name': e.warehouse.name},
                'user': e.user.full_name if e.user_id else None,
                'reference': e.reference,
                'created_at': e.created_at,
            }

        page = self.paginate_queryset(evenements)
        if page is not None:
            return self.get_paginated_response([ligne(e) for e in page])
        return Response([ligne(e) for e in evenements])

    @action(detail=True, methods=['post'], url_path='make-available')
    def make_available(self, request, pk=None):
        product = self.get_object()
        donnees = _EntrepotsSerializer(data=request.data)
        donnees.is_valid(raise_exception=True)
        entrepots = _uniques(donnees.validated_data['warehouses'])
        assortiment.exiger_gestion(self._membre(), entrepots)
        ajoutes, deja = assortiment.rendre_disponible(
            product.organization_id, [product.id], entrepots,
            user=request.user, origine=_origines().MANUEL,
        )
        return Response({
            'ajoutes': len(ajoutes), 'deja': len(deja),
            **self.etat_de_disponibilite(product),
        })

    @action(detail=True, methods=['post'])
    def withdraw(self, request, pk=None):
        """
        Retire l'article des entrepôts demandés. Un retrait bloqué (stock,
        réservé, transfert en route, inventaire en cours) est refusé en NOMMANT
        sa cause ; si rien n'a pu être retiré, la réponse est un refus (400).
        """
        product = self.get_object()
        donnees = _EntrepotsSerializer(data=request.data)
        donnees.is_valid(raise_exception=True)
        entrepots = _uniques(donnees.validated_data['warehouses'])
        assortiment.exiger_gestion(self._membre(), entrepots)
        retires, refus = assortiment.retirer(
            product.organization_id, [product.id], entrepots,
            user=request.user, origine=_origines().MANUEL,
        )
        lisibles = _refus_lisibles(refus)
        if refus and not retires:
            return Response(
                {'detail': lisibles[0]['message'], 'code': lisibles[0]['code'], 'refus': lisibles},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({
            'retires': len(retires), 'refus': lisibles,
            **self.etat_de_disponibilite(product),
        })

    @action(detail=False, methods=['post'], url_path='availability/bulk')
    def availability_bulk(self, request):
        """
        Rend disponibles ou retire plusieurs articles dans plusieurs entrepôts.

        Le résultat est rendu PAIRE PAR PAIRE : un retrait bloqué ne fait pas
        échouer les autres, il est nommé dans `refus`.
        """
        from apps.products.models import Product

        donnees = _GroupeSerializer(data=request.data)
        donnees.is_valid(raise_exception=True)
        organisation = self.get_organization()
        produits = _uniques(donnees.validated_data['products'])
        entrepots = _uniques(donnees.validated_data['warehouses'])

        connus = {
            str(i) for i in Product.objects.filter(
                organization=organisation, id__in=produits,
            ).values_list('id', flat=True)
        }
        inconnus = [p for p in produits if p not in connus]
        if inconnus:
            raise ValidationError({'products': (
                f"{compte(len(inconnus), 'article introuvable', 'articles introuvables')} "
                "dans cet établissement."
            )})

        assortiment.exiger_gestion(self._membre(), entrepots)
        if donnees.validated_data['action'] == 'ajout':
            ajoutes, deja = assortiment.rendre_disponible(
                organisation, produits, entrepots,
                user=request.user, origine=_origines().GROUPE,
            )
            return Response({'action': 'ajout', 'ajoutes': len(ajoutes), 'deja': len(deja), 'refus': []})
        retires, refus = assortiment.retirer(
            organisation, produits, entrepots, user=request.user, origine=_origines().GROUPE,
        )
        return Response({'action': 'retrait', 'retires': len(retires), 'refus': _refus_lisibles(refus)})

    @action(detail=False, methods=['get'], url_path='availability/summary')
    def availability_summary(self, request):
        """Le compteur des articles à affecter, pour le propriétaire."""
        from apps.products.models import Product

        m = self._membre()
        if m is not None and m.role != m.Role.OWNER:
            raise PermissionDenied("Seul le propriétaire voit les articles disponibles nulle part.")
        actifs = Product.objects.filter(organization=self.get_organization(), is_active=True)
        nulle_part = assortiment.filtrer_nulle_part(actifs)
        return Response({
            'nulle_part': nulle_part.count(),
            'nulle_part_non_suivis': nulle_part.filter(track_inventory=False).count(),
        })

    @action(detail=False, methods=['get'], url_path='availability/check')
    def availability_check(self, request):
        """
        Les articles de `products` (séparés par des virgules) qui ne sont PAS
        disponibles dans `warehouse`. Lu par les lignes d'un transfert : la
        destination se choisit parmi tous les entrepôts actifs, pas seulement
        ceux du membre.
        """
        from apps.inventory.models import Warehouse
        from apps.products.models import Product

        entrepot_id = request.query_params.get('warehouse')
        brut = request.query_params.get('products') or ''
        if not entrepot_id:
            raise ValidationError({'warehouse': 'Entrepôt requis.'})
        entrepot = Warehouse.objects.filter(
            organization=self.get_organization(), id=entrepot_id,
        ).first() if _est_uuid(entrepot_id) else None
        if entrepot is None:
            raise ValidationError({'warehouse': 'Entrepôt inconnu.'})

        ids = [p for p in dict.fromkeys(x.strip() for x in brut.split(',')) if _est_uuid(p)]
        if len(ids) > MAX_ARTICLES_GROUPES:
            raise ValidationError({'products': f"Au plus {MAX_ARTICLES_GROUPES} articles à la fois."})
        manquants = assortiment.indisponibles(ids, entrepot.id)
        noms = dict(
            Product.objects.filter(organization=entrepot.organization, id__in=list(manquants))
            .values_list('id', 'name')
        )
        m = self._membre()
        actionnables = entrepots_actionnables(m) if m else None
        return Response({
            'warehouse': {'id': str(entrepot.id), 'name': entrepot.name},
            'indisponibles': sorted(
                ({'id': str(i), 'name': n} for i, n in noms.items()), key=lambda a: a['name'],
            ),
            'peut_gerer_ici': bool(
                assortiment.peut_gerer(m) and entrepot.is_active
                and (actionnables is None or entrepot.id in actionnables)
            ),
        })


def _est_uuid(valeur) -> bool:
    import uuid

    try:
        uuid.UUID(str(valeur))
        return True
    except (ValueError, TypeError):
        return False
