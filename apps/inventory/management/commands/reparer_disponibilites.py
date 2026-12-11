"""
Rétablit l'assortiment là où le stock le suppose, et, sur décision, rend les
services disponibles partout.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN ARTICLE EN STOCK DANS UN ENTREPÔT OÙ IL N'EST PAS DISPONIBLE NE SE VOIT  │
│ NI NE SE VEND NI NE SE COMPTE.                                               │
│                                                                              │
│ Le chemin ordinaire ne laisse pas naître ce cas : une entrée est refusée sur │
│ un article non disponible, et un retrait l'est tant que du stock reste. Une │
│ écriture à la main (admin Django, commande, reprise de données) peut le      │
│ créer ; `verifier_deploiement` le signale, cette commande le répare en       │
│ rendant l'article disponible là où son stock se trouve (événement            │
│ `reparation`).                                                               │
└──────────────────────────────────────────────────────────────────────────────┘

`--non-suivis` : rend aussi chaque article actif NON SUIVI (un service), qui
n'est disponible nulle part, disponible dans TOUS les entrepôts actifs de son
établissement. La reprise au déploiement est stricte et laisse les services
disponibles nulle part : c'est la sortie de secours, à lancer sur décision.

SIMULATION PAR DÉFAUT. `--appliquer` pour écrire ; `--dry-run` est accepté et
ne fait que confirmer le défaut. Idempotente.

Usage :
    python manage.py reparer_disponibilites
    python manage.py reparer_disponibilites --appliquer
    python manage.py reparer_disponibilites --non-suivis --organization <uuid> --appliquer
"""
from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.core.accord import compte
from apps.inventory.assortiment import filtrer_nulle_part, q_ligne_disponible, rendre_disponible
from apps.inventory.models import ProductAvailabilityEvent, Stock, Warehouse
from apps.organizations.models import Organization
from apps.products.models import Product


def paires_hors_assortiment(organization=None):
    """`{organisation_id: {(article, entrepôt)}}` du stock non nul hors assortiment."""
    qs = (
        Stock.objects.filter(~Q(quantity=0) | ~Q(reserved_quantity=0))
        .exclude(q_ligne_disponible())
        .values_list('organization_id', 'product_id', 'warehouse_id')
        .distinct()
    )
    if organization:
        qs = qs.filter(organization_id=organization)
    paires = defaultdict(set)
    for org, product, warehouse in qs:
        paires[org].add((product, warehouse))
    return paires


def services_nulle_part(organization=None):
    """`{organisation_id: [article]}` des articles actifs non suivis disponibles nulle part."""
    qs = filtrer_nulle_part(Product.objects.filter(is_active=True, track_inventory=False))
    if organization:
        qs = qs.filter(organization_id=organization)
    par_org = defaultdict(list)
    for org, product in qs.values_list('organization_id', 'id'):
        par_org[org].append(product)
    return par_org


class Command(BaseCommand):
    help = (
        "Rend les articles disponibles là où leur stock se trouve ; avec --non-suivis, "
        "rend aussi les services disponibles partout. Simulation par défaut."
    )

    def add_arguments(self, parser):
        parser.add_argument('--appliquer', action='store_true', help='Écrire en base.')
        parser.add_argument('--dry-run', action='store_true', help='Simulation (le défaut).')
        parser.add_argument('--organization', default=None, help='Limiter à un établissement.')
        parser.add_argument(
            '--non-suivis', action='store_true',
            help='Rendre aussi les articles non suivis (services) disponibles dans tous les entrepôts actifs.',
        )

    def handle(self, *args, **options):
        if options['appliquer'] and options['dry_run']:
            raise CommandError("`--appliquer` et `--dry-run` s'excluent.")
        appliquer = options['appliquer']
        org_id = options['organization']

        hors = paires_hors_assortiment(org_id)
        services = services_nulle_part(org_id) if options['non_suivis'] else {}
        organisations = {
            o.id: o for o in Organization.objects.filter(id__in=set(hors) | set(services))
        }

        n_paires = sum(len(p) for p in hors.values())
        n_services = 0
        for org, paires in hors.items():
            if appliquer:
                for product, warehouse in paires:
                    rendre_disponible(
                        organisations[org], [product], [warehouse],
                        origine=ProductAvailabilityEvent.Origine.REPARATION,
                    )
        for org, produits in services.items():
            entrepots = list(
                Warehouse.objects.filter(organization_id=org, is_deleted=False, is_active=True)
                .values_list('id', flat=True)
            )
            self.stdout.write(
                f"{organisations[org].name} : {compte(len(produits), 'service', 'services')} "
                f"dans {compte(len(entrepots), 'entrepôt actif', 'entrepôts actifs')}"
            )
            n_services += len(produits)
            if appliquer and entrepots:
                rendre_disponible(
                    organisations[org], produits, entrepots,
                    origine=ProductAvailabilityEvent.Origine.REPARATION,
                )

        fin = '' if appliquer else " (simulation : rien n'a été écrit, --appliquer pour écrire)"
        self.stdout.write(self.style.SUCCESS(
            f"Stock hors assortiment : {compte(n_paires, 'paire', 'paires')} ; "
            f"services sans entrepôt : {n_services}{fin}."
        ))
