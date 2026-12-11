"""
Remet les lots d'accord avec le stock et avec leur registre.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LES LOTS DÉRIVAIENT DU STOCK AVANT LE REGISTRE.                             │
│                                                                              │
│ Transferts, ajustements, inventaires, annulations et retours changeaient le │
│ stock sans toucher aux lots : certaines paires portent plus en lots qu'en   │
│ rayon. Une vente y prendrait des lots qui n'existent plus, et un retrait de │
│ périmés y sortirait une marchandise absente.                                │
│                                                                              │
│ La réparation rogne l'EXCÈS, en ordre de comptage (périmés, puis sans date, │
│ puis en date), par des lignes `reprise` négatives : chaque lot touché est   │
│ NOMMÉ, aucun lot n'est supprimé, et le stock ne bouge pas.                  │
│                                                                              │
│ ⚠ Le cas inverse (moins en lots qu'en rayon) n'est PAS une dérive : c'est la │
│ marchandise SANS DATE, que « Renseigner les dates » range en lots datés.    │
└──────────────────────────────────────────────────────────────────────────────┘

Elle aligne aussi le registre d'un lot dont la somme des lignes ne retombe pas
sur sa quantité (ligne `reprise` de l'écart, quantité inchangée).

SIMULATION PAR DÉFAUT. `--appliquer` pour écrire ; `--dry-run` est accepté et
ne fait que confirmer le défaut. Idempotente : relancée, elle ne trouve plus rien.

Usage :
    python manage.py reparer_lots
    python manage.py reparer_lots --appliquer
    python manage.py reparer_lots --organization <uuid> --appliquer
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.inventory import coherence_lots, lots
from apps.inventory.models import Warehouse
from apps.inventory.packaging import PackagingService
from apps.organizations.models import Organization
from apps.products.models import Product, ProductVariant


def _pluriel(n, singulier, pluriel):
    return singulier if abs(n) < 2 else pluriel


class Command(BaseCommand):
    help = (
        "Rogne les lots qui dépassent le stock et aligne le registre des lots. "
        "Simulation par défaut ; --appliquer pour écrire."
    )

    def add_arguments(self, parser):
        parser.add_argument('--appliquer', action='store_true', help='Écrire en base.')
        parser.add_argument('--dry-run', action='store_true', help='Simulation (le défaut).')
        parser.add_argument('--organization', default=None, help='Limiter à un établissement.')

    def handle(self, *args, **options):
        if options['appliquer'] and options['dry_run']:
            raise CommandError("`--appliquer` et `--dry-run` s'excluent.")
        appliquer = options['appliquer']
        org = options['organization']

        derives = coherence_lots.lots_au_dela_du_stock(org)
        faux = list(coherence_lots.registres_faux(org))

        if not derives and not faux:
            self.stdout.write(self.style.SUCCESS("Lots et registre cohérents."))
            return

        # Un article, un entrepôt ou une variante supprimés en douceur peuvent
        # encore porter des lots : on les cherche aussi. Sans cela, un entrepôt
        # supprimé faisait lever la commande (`KeyError`) avant toute
        # réparation, et une variante supprimée tombait sur la paire SANS
        # variante, si bien que la sienne ne se réparait jamais.
        produits = {
            p.id: p for p in Product.objects.with_deleted().filter(
                id__in={d['product_id'] for d in derives}
            ).select_related('unit')
        }
        entrepots = {
            w.id: w for w in Warehouse.objects.with_deleted().filter(
                id__in={d['warehouse_id'] for d in derives}
            )
        }
        organisations = {
            o.id: o for o in Organization.objects.filter(
                id__in={d['organization_id'] for d in derives}
            )
        }
        variantes = {
            v.id: v for v in ProductVariant.objects.with_deleted().filter(
                id__in={d['variant_id'] for d in derives if d['variant_id']}
            )
        }

        rognes = 0
        for d in derives:
            produit = produits[d['product_id']]
            entrepot = entrepots[d['warehouse_id']]
            organisation = organisations[d['organization_id']]
            variante = variantes.get(d['variant_id'])
            exces = d['lots'] - d['stock']
            self.stdout.write(
                f"{organisation.name} · {entrepot.name} · {produit.name} : "
                f"lots {PackagingService.format_base_total(produit, d['lots'])}, "
                f"stock {PackagingService.format_base_total(produit, d['stock'])}, "
                f"excès {PackagingService.format_base_total(produit, exces)}"
            )
            if not appliquer:
                rognes += 1
                continue
            with transaction.atomic():
                retraits = lots.rogner_au_stock(organisation, produit, variante, entrepot)
            for lot, part in retraits:
                self.stdout.write(
                    f"    lot {lot.batch_number} : "
                    f"-{PackagingService.format_base_total(produit, part)}"
                )
            if retraits:
                rognes += 1

        alignes = 0
        for lot in faux:
            self.stdout.write(
                f"Registre du lot {lot.batch_number} : {lot.registre} "
                f"pour une quantité de {lot.quantity}"
            )
            if appliquer:
                with transaction.atomic():
                    if lots.aligner_registre(lot):
                        alignes += 1
            else:
                alignes += 1

        paires = _pluriel(rognes, 'paire', 'paires')
        registres = _pluriel(alignes, 'registre', 'registres')
        if appliquer:
            self.stdout.write(self.style.SUCCESS(
                f"{rognes} {paires} {_pluriel(rognes, 'rognée', 'rognées')}, "
                f"{alignes} {registres} {_pluriel(alignes, 'aligné', 'alignés')}."
            ))
        else:
            self.stdout.write(self.style.WARNING(
                f"{rognes} {paires} à rogner, {alignes} {registres} à aligner "
                "(simulation : rien n'a été écrit, --appliquer pour écrire)."
            ))
