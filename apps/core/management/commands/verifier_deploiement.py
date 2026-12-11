"""
Ce qu'un déploiement doit avoir laissé derrière lui, vérifié en une commande.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LE 9 NOVEMBRE, UNE MIGRATION A ÉCHOUÉ EN PRODUCTION, ET PERSONNE NE S'EST   │
│ PLUS CONNECTÉ.                                                               │
│                                                                              │
│ `entrypoint.sh` est en `set -e`, donc le serveur n'a pas démarré du tout :   │
│ l'échec était bruyant, et c'est ce qui l'a rendu réparable en une heure.     │
│ Le défaut qu'on redoute ici est l'inverse - une migration qui PASSE et       │
│ laisse un état faux : un `is_staff` sans profil d'administration est         │
│ enfermé dehors le lendemain, sans qu'aucune erreur ne l'annonce.            │
│                                                                              │
│ Cette commande se lance sur la COPIE de la base avant de déployer            │
│ (`scripts/repetition_migrations.sh`), puis sur la vraie juste après. Elle    │
│ n'écrit RIEN : on peut la relancer autant de fois qu'on veut.               │
└──────────────────────────────────────────────────────────────────────────────┘

Trois niveaux, et seul le premier fait échouer la commande :

- **ERREUR** : un état qui empêche quelqu'un de travailler. Code de sortie 1.
- **AVERTISSEMENT** : un réglage qui fausse un journal sans rien bloquer.
- **OK** : ce qui a été vérifié, nommé, pour qu'on sache ce que la commande a
  regardé - une vérification muette ne se distingue pas d'une vérification
  qui n'a pas eu lieu.
"""
from dataclasses import dataclass

from django.apps import apps as registre
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.questioner import NonInteractiveMigrationQuestioner
from django.db.migrations.state import ProjectState
from django.utils import translation

from apps.core.accord import compte

ERREUR = 'ERREUR'
AVERTISSEMENT = 'AVERTISSEMENT'
OK = 'OK'

#: La tâche que `platform_admin/0003` pose en base. Sans elle, les journaux
#: grossissent sans borne, et rien ne le signale avant que le disque soit plein.
TACHE_DE_PURGE = 'purger_journaux_administration'


@dataclass(frozen=True)
class Constat:
    niveau: str
    rubrique: str
    message: str


def migrations_en_attente():
    """Les migrations connues du code et absentes de la base."""
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    if plan:
        noms = ', '.join(f'{m.app_label}.{m.name}' for m, _arriere in plan)
        return [Constat(ERREUR, 'migrations', f"{compte(len(plan), 'migration non appliquée', 'migrations non appliquées')} : {noms}")]
    return [Constat(OK, 'migrations', "Toutes les migrations sont appliquées.")]


def modeles_sans_migration():
    """
    Un modèle modifié sans migration qui l'accompagne.

    C'est `makemigrations --check`, sans son effet de bord : on n'écrit rien et
    on ne quitte pas le processus. Un tel écart ne casse rien au déploiement -
    il casse le SUIVANT, qui découvrira une migration à créer sur la machine
    de production.
    """
    # ⚠ LES TRADUCTIONS SONT COUPÉES, comme `makemigrations` le fait par son
    #   décorateur `@no_translations`. Sous la langue du projet, chaque
    #   `verbose_name` de Django sort traduit et diffère de celui enregistré
    #   dans les migrations : la première écriture annonçait ainsi sept
    #   applications « modifiées » (admin, auth, sessions…) sur une base
    #   parfaitement à jour - un garde-fou qui crie sur du sain finit ignoré.
    with translation.override(None):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        detecteur = MigrationAutodetector(
            loader.project_state(),
            ProjectState.from_apps(registre),
            NonInteractiveMigrationQuestioner(specified_apps=set(), dry_run=True),
        )
        changements = detecteur.changes(graph=loader.graph)
    if changements:
        return [Constat(
            ERREUR, 'migrations',
            "Modèles modifiés sans migration : " + ', '.join(sorted(changements)),
        )]
    return [Constat(OK, 'migrations', "Aucun modèle modifié sans sa migration.")]


def administrateurs():
    """
    Chaque compte qui administrait la veille administre encore.

    ⚠ `is_staff` NE SUFFIT PLUS À ENTRER depuis la refonte du back-office : c'est
    le PROFIL qui ouvre l'administration. Un `is_staff` actif sans profil actif
    reçoit 403 sur chaque écran, et son jeton annonce `is_staff: false` au
    back-office - il croit son compte cassé. `platform_admin/0002` en pose un à
    chacun ; cette vérification dit si elle l'a fait, et si quelqu'un a été
    nommé depuis par l'admin Django sans passer par l'écran.
    """
    from apps.platform_admin.models import PlatformAdminProfile, PlatformRole
    from apps.platform_admin.services import _comptes_capables_de_tout

    User = registre.get_model('users', 'User')
    constats = []

    sans_profil = list(
        User.objects.filter(is_staff=True, is_active=True)
        .exclude(is_superuser=True)
        .exclude(platform_admin_profile__is_active=True)
        .order_by('email').values_list('email', flat=True)
    )
    if sans_profil:
        constats.append(Constat(
            ERREUR, 'administrateurs',
            f"{compte(len(sans_profil), 'compte', 'comptes')} is_staff sans profil d'administration "
            f"(refusés partout) : {', '.join(sans_profil)}",
        ))

    # L'inverse n'enferme personne : `is_staff` ne sert plus qu'à l'admin
    # Django. On le nomme quand même, l'écart disant qu'un rôle a été posé par
    # un autre chemin que `PlatformAdminService.grant`.
    profils_sans_staff = list(
        PlatformAdminProfile.objects.filter(is_active=True, user__is_staff=False)
        .order_by('user__email').values_list('user__email', flat=True)
    )
    if profils_sans_staff:
        constats.append(Constat(
            AVERTISSEMENT, 'administrateurs',
            "Profil actif sur un compte sans is_staff : " + ', '.join(profils_sans_staff),
        ))

    capables = _comptes_capables_de_tout()
    actifs = PlatformAdminProfile.objects.filter(is_active=True, user__is_active=True).count()
    if capables == 0:
        # Sans administrateur du tout, c'est une installation neuve, pas une
        # régression. Avec des administrateurs mais aucun capable de nommer,
        # plus personne ne peut réparer une erreur de rôle.
        niveau = ERREUR if actifs else AVERTISSEMENT
        constats.append(Constat(
            niveau, 'administrateurs',
            "Aucun super-administrateur ni superutilisateur actif : personne ne "
            "peut nommer ou retirer un administrateur.",
        ))

    # Le constat OK ne paraît que si rien d'autre n'a été dit : « aucun
    # super-administrateur » suivi de « OK » se contredirait sur deux lignes.
    if not constats:
        super_admins = PlatformAdminProfile.objects.filter(
            is_active=True, role=PlatformRole.SUPER_ADMIN, user__is_active=True,
        ).count()
        constats.append(Constat(
            OK, 'administrateurs',
            f"{compte(actifs, 'administrateur actif', 'administrateurs actifs')}, "
            f"dont {super_admins} super-admin ; "
            f"{compte(capables, 'compte peut', 'comptes peuvent')} nommer.",
        ))
    return constats


def taches_planifiees():
    """La purge des journaux, que seule une migration pose."""
    PeriodicTask = registre.get_model('django_celery_beat', 'PeriodicTask')
    tache = PeriodicTask.objects.filter(name=TACHE_DE_PURGE).first()
    if tache is None:
        return [Constat(
            ERREUR, 'tâches',
            f"La tâche « {TACHE_DE_PURGE} » n'existe pas : les journaux ne seront "
            "jamais purgés.",
        )]
    if not tache.enabled:
        return [Constat(
            AVERTISSEMENT, 'tâches', f"La tâche « {TACHE_DE_PURGE} » est désactivée.",
        )]
    return [Constat(OK, 'tâches', f"La tâche « {TACHE_DE_PURGE} » est planifiée.")]


def configuration():
    """
    Deux réglages qui ne cassent rien, et qui faussent tous les journaux.

    Ils ne valent qu'en production : en développement, ni Next ni un proxy ne
    s'intercalent, et l'adresse lue est déjà la bonne.
    """
    if settings.DEBUG:
        return [Constat(OK, 'configuration', "DEBUG actif : réglages de production non vérifiés.")]

    constats = []
    if not getattr(settings, 'VF_EDGE_KEY', ''):
        constats.append(Constat(
            AVERTISSEMENT, 'configuration',
            "VF_EDGE_KEY est vide : le journal et le verrou de connexion verront "
            "l'adresse du serveur Next, pas celle du navigateur.",
        ))
    if getattr(settings, 'TRUSTED_PROXY_COUNT', 0) < 1:
        constats.append(Constat(
            AVERTISSEMENT, 'configuration',
            "TRUSTED_PROXY_COUNT vaut 0 : derrière un proxy, toutes les requêtes "
            "partagent l'adresse du proxy.",
        ))
    # Lu par le tirage pour préfixer les photos d'articles, et par Moko pour ses
    # rappels. Une adresse locale ne désigne que le serveur lui-même : le tirage
    # retombe alors sur l'adresse de la requête, mais Moko, lui, ne joint rien.
    from apps.sync.pull import est_adresse_locale

    base = (getattr(settings, 'PUBLIC_BACKEND_URL', '') or '').strip()
    if not base or est_adresse_locale(base):
        constats.append(Constat(
            AVERTISSEMENT, 'configuration',
            "PUBLIC_BACKEND_URL est vide ou local : les rappels Moko n'atteindront "
            "pas ce serveur.",
        ))
    if not constats:
        constats.append(Constat(OK, 'configuration', "Adresse du client : réglages présents."))
    return constats


def stocks_negatifs():
    """
    Un rayon négatif ne vend plus rien : toute sortie y est refusée.

    Ces quatre contrôles de données sont des AVERTISSEMENTS : chacun se répare
    par une commande nommée, et la répétition sur une copie
    (`scripts/repetition_migrations.sh`) doit pouvoir passer avant qu'on les lance.
    """
    from apps.inventory.models import Stock

    n = Stock.objects.filter(quantity__lt=0).count()
    if not n:
        return [Constat(OK, 'stock', "Aucun rayon négatif.")]
    return [Constat(
        AVERTISSEMENT, 'stock',
        f"{compte(n, 'rayon négatif', 'rayons négatifs')} : plus aucune sortie n'y "
        "passe. Lancez `reparer_stocks_negatifs`.",
    )]


def entrepots_principaux():
    """Un membre nouveau reçoit le principal : sans lui, il naît sans entrepôt."""
    from django.db.models import Exists, OuterRef

    from apps.inventory.models import Warehouse
    from apps.organizations.models import Organization

    actifs = Warehouse.objects.filter(
        organization=OuterRef('pk'), is_deleted=False, is_active=True,
    )
    n = (
        Organization.objects.filter(Exists(actifs))
        .exclude(Exists(actifs.filter(is_default=True)))
        .count()
    )
    if not n:
        return [Constat(OK, 'entrepôts', "Chaque établissement a un entrepôt principal actif.")]
    return [Constat(
        AVERTISSEMENT, 'entrepôts',
        f"{compte(n, 'établissement', 'établissements')} sans entrepôt principal actif : "
        "un membre nouveau y naîtrait sans entrepôt. Au propriétaire d'en désigner un.",
    )]


def membres_sans_entrepot():
    """Un membre borné sans entrepôt actif ne lit rien et n'ouvre aucune caisse."""
    from django.db.models import Count, Q

    from apps.organizations.models import OrganizationMembership

    membres = (
        OrganizationMembership.objects.filter(is_active=True)
        .exclude(role=OrganizationMembership.Role.OWNER)
        .annotate(
            _vivants=Count(
                'assigned_warehouses',
                filter=Q(assigned_warehouses__is_deleted=False), distinct=True,
            ),
            _actifs=Count(
                'assigned_warehouses',
                filter=Q(
                    assigned_warehouses__is_deleted=False,
                    assigned_warehouses__is_active=True,
                ),
                distinct=True,
            ),
        )
        .filter(_actifs=0)
    )
    sans = membres.filter(_vivants=0).count()
    fermes = membres.filter(_vivants__gt=0).count()
    if not (sans or fermes):
        return [Constat(OK, 'membres', "Chaque membre a un entrepôt actif.")]
    constats = []
    if sans:
        constats.append(Constat(
            AVERTISSEMENT, 'membres',
            f"{compte(sans, 'membre', 'membres')} sans aucun entrepôt : "
            "lancez `reparer_membres_sans_entrepot`.",
        ))
    if fermes:
        constats.append(Constat(
            AVERTISSEMENT, 'membres',
            f"{compte(fermes, 'membre', 'membres')} affecté{'' if fermes < 2 else 's'} "
            "seulement à des entrepôts désactivés : au propriétaire de les affecter ailleurs.",
        ))
    return constats


def ventes_sans_sortie_de_stock():
    """Une vente émise dont le stock suivi n'est jamais sorti : le rayon ment."""
    from django.db.models import Exists, OuterRef

    from apps.inventory.models import StockMovement
    from apps.sales.models import Sale, SaleItem

    n = (
        Sale.objects.exclude(status__in=('draft', 'cancelled'))
        .filter(warehouse__isnull=False)
        .filter(Exists(SaleItem.objects.filter(
            sale=OuterRef('pk'), product__track_inventory=True,
        )))
        .exclude(Exists(StockMovement.objects.filter(
            reference_type='sale', movement_type='sale', reference_id=OuterRef('pk'),
        )))
        .count()
    )
    if not n:
        return [Constat(OK, 'ventes', "Toute vente émise a sorti son stock.")]
    return [Constat(
        AVERTISSEMENT, 'ventes',
        f"{compte(n, 'vente émise', 'ventes émises')} sans sortie de stock : "
        "lancez `rattraper_stock_ventes --dry-run`, puis sans l'option.",
    )]


def depenses_payees_sans_sortie():
    """
    Une dépense payée dont aucune sortie de caisse ne subsiste n'entre pas au
    bénéfice net : il lit les SORTIES de caisse (`apps/reports/benefice.py`),
    seul endroit où le jour du paiement est sûr.

    Le chemin de paiement crée toujours sa sortie ; une dépense écrite à la main
    (admin Django, commande) peut ne pas en avoir. Le constat le dit plutôt que
    de laisser un bénéfice net plus haut qu'il ne devrait.
    """
    from apps.cashbook.models import Expense

    n = Expense.objects.filter(status='paid').exclude(cash_movements__is_cancelled=False).count()
    if not n:
        return [Constat(OK, 'dépenses', "Toute dépense payée a sa sortie de caisse.")]
    return [Constat(
        AVERTISSEMENT, 'dépenses',
        f"{compte(n, 'dépense payée', 'dépenses payées')} sans sortie de caisse : "
        "elles ne sont pas retirées du bénéfice net.",
    )]


def categories_a_confirmer():
    """Les natures proposées que le propriétaire n'a pas encore tranchées."""
    from apps.cashbook.models import ExpenseCategory

    n = ExpenseCategory.objects.filter(nature_proposee__isnull=False).count()
    if not n:
        return [Constat(OK, 'catégories', "Aucune nature de catégorie à confirmer.")]
    return [Constat(
        AVERTISSEMENT, 'catégories',
        f"{compte(n, 'catégorie de dépense', 'catégories de dépense')} dont la nature "
        "attend la réponse du propriétaire (bandeau des catégories) : d'ici là, "
        "elles restent des charges et réduisent le bénéfice net.",
    )]


def stock_hors_assortiment():
    """
    L'invariant de l'assortiment : une ligne de stock non nulle (quantité ou
    réservé) n'existe que dans un entrepôt où l'article est disponible.

    Le chemin ordinaire le tient (refus d'entrée, retrait refusé, filet de
    `Stock.save`) ; une écriture à la main peut le rompre. L'article s'y
    trouverait en stock sans s'y voir, ni se vendre, ni se compter.
    """
    from django.db.models import Q

    from apps.inventory.assortiment import q_ligne_disponible
    from apps.inventory.models import Stock

    n = (
        Stock.objects.filter(~Q(quantity=0) | ~Q(reserved_quantity=0))
        .exclude(q_ligne_disponible())
        .count()
    )
    if not n:
        return [Constat(OK, 'assortiment', "Tout stock non nul est dans un entrepôt où l'article est disponible.")]
    return [Constat(
        AVERTISSEMENT, 'assortiment',
        f"{compte(n, 'ligne de stock non nulle', 'lignes de stock non nulles')} dans un "
        "entrepôt où l'article n'est pas disponible : lancez `reparer_disponibilites`.",
    )]


def articles_nulle_part():
    """
    Les articles actifs disponibles dans AUCUN entrepôt : absents de tous les
    comptoirs et de toutes les listes jusqu'à ce que le propriétaire les affecte.

    Au lendemain de la reprise stricte, ce sont d'abord les SERVICES (articles
    non suivis), qui n'ont jamais eu de ligne de stock : le compte les isole.
    """
    from apps.inventory.assortiment import filtrer_nulle_part
    from apps.products.models import Product

    nulle_part = filtrer_nulle_part(Product.objects.filter(is_active=True))
    n = nulle_part.count()
    if not n:
        return [Constat(OK, 'assortiment', "Chaque article actif est disponible dans au moins un entrepôt.")]
    services = nulle_part.filter(track_inventory=False).count()
    detail = f", dont {compte(services, 'non suivi', 'non suivis')} (services)" if services else ''
    return [Constat(
        AVERTISSEMENT, 'assortiment',
        f"{compte(n, 'article actif', 'articles actifs')} disponible{'' if n < 2 else 's'} "
        f"nulle part{detail} : au propriétaire de les affecter (filtre « Disponibles "
        "nulle part » de la liste Produits).",
    )]


def lots_incoherents():
    """
    Les deux invariants des lots (`apps.inventory.coherence_lots`) et les lots
    périmés encore en rayon.

    Une paire qui porte plus en lots qu'en stock ferait sortir, par une vente
    ou un retrait de périmés, une marchandise absente ; un registre qui ne
    retombe pas sur la quantité de son lot ne prouve plus rien. Les deux se
    réparent par `reparer_lots`. Un lot périmé qui porte encore une quantité
    n'est pas une incohérence, c'est une marchandise à retirer (page
    « Péremptions ») : il est compté, en avertissement.
    """
    from apps.inventory import coherence_lots

    constats = []
    derives = len(coherence_lots.lots_au_dela_du_stock())
    faux = coherence_lots.registres_faux().count()
    if derives or faux:
        morceaux = []
        if derives:
            morceaux.append(compte(derives, 'paire dont les lots dépassent le stock',
                                   'paires dont les lots dépassent le stock'))
        if faux:
            morceaux.append(compte(faux, 'registre de lot faux', 'registres de lot faux'))
        constats.append(Constat(
            AVERTISSEMENT, 'lots',
            f"{' et '.join(morceaux)}. Lancez `reparer_lots`.",
        ))
    else:
        constats.append(Constat(OK, 'lots', "Lots et registre cohérents."))

    perimes = coherence_lots.lots_perimes_porteurs().count()
    if perimes:
        constats.append(Constat(
            AVERTISSEMENT, 'péremption',
            f"{compte(perimes, 'lot périmé', 'lots périmés')} encore en rayon : "
            "à retirer depuis la page « Péremptions ».",
        ))
    return constats


VERIFICATIONS = (
    migrations_en_attente,
    modeles_sans_migration,
    administrateurs,
    taches_planifiees,
    configuration,
    stocks_negatifs,
    entrepots_principaux,
    membres_sans_entrepot,
    ventes_sans_sortie_de_stock,
    depenses_payees_sans_sortie,
    categories_a_confirmer,
    stock_hors_assortiment,
    articles_nulle_part,
    lots_incoherents,
)


def constater():
    """Tous les constats, dans l'ordre où on les lit."""
    resultat = []
    for verification in VERIFICATIONS:
        resultat.extend(verification())
    return resultat


class Command(BaseCommand):
    help = (
        "Vérifie ce qu'un déploiement doit avoir laissé : migrations appliquées, "
        "administrateurs intacts, tâches planifiées. N'écrit rien."
    )

    def handle(self, *args, **options):
        constats = constater()
        styles = {
            ERREUR: self.style.ERROR,
            AVERTISSEMENT: self.style.WARNING,
            OK: self.style.SUCCESS,
        }
        for c in constats:
            self.stdout.write(styles[c.niveau](f"[{c.niveau}] {c.rubrique} : {c.message}"))

        erreurs = [c for c in constats if c.niveau == ERREUR]
        if erreurs:
            raise CommandError(
                f"{compte(len(erreurs), 'erreur', 'erreurs')} : ne pas ouvrir le trafic sur cette version."
            )
        self.stdout.write(self.style.SUCCESS("Déploiement conforme."))
