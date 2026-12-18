"""
L'en-tête de ticket déménage du comptoir au dépôt, sans rien perdre.

Il se réglait par CAISSE, parce que c'était la caisse qui imprimait. Les
caisses disparaissant, ce qui y était réglé partirait avec elles : un marchand
qui avait écrit son adresse et son RCCM sur son comptoir verrait ses tickets
sortir sans, du jour au lendemain, sans que rien ne le prévienne.

⚠ UN DÉPÔT PEUT AVOIR EU PLUSIEURS COMPTOIRS, ET ON NE DEVINE PAS.
  La règle retenue est le comptoir ACTIF le plus ancien, et la migration
  JOURNALISE les dépôts où deux comptoirs portaient deux en-têtes différents :
  le marchand doit pouvoir relire ce qui a été choisi pour lui. Ne jamais
  fusionner deux en-têtes - ils ne s'additionnent pas, ils se contredisent.

⚠ ELLE N'ÉCRASE RIEN. Un dépôt dont l'en-tête est déjà renseigné est laissé
  tel quel : la migration peut être rejouée, et une reprise manuelle faite
  entre-temps n'est pas défaite.

⚠ Pas de `bulk_update_rows` ici non plus, et pour une autre raison qu'en
  `cashbook/0015` : `warehouses` EST tirée, mais un dépôt est une ligne par
  établissement, pas un historique. Le coût d'un re-tirage serait nul - c'est
  simplement qu'une migration n'a pas à poser un horodatage de son cru.
"""
import logging

from django.db import migrations

logger = logging.getLogger(__name__)


def reprendre(apps, schema_editor):
    Warehouse = apps.get_model('inventory', 'Warehouse')
    Register = apps.get_model('sales', 'Register')

    comptoirs = (
        Register.objects.filter(is_active=True)
        .exclude(warehouse__isnull=True)
        .order_by('warehouse_id', 'created_at')
        .values('warehouse_id', 'name', 'receipt_header', 'receipt_footer')
    )

    par_depot = {}
    ambigus = {}
    for comptoir in comptoirs:
        depot = comptoir['warehouse_id']
        entete = (comptoir['receipt_header'], comptoir['receipt_footer'])
        if depot not in par_depot:
            par_depot[depot] = (entete, comptoir['name'])
            continue
        # Un second comptoir : il ne compte que s'il DIT autre chose.
        if entete != par_depot[depot][0] and any(entete):
            ambigus.setdefault(depot, [par_depot[depot][1]]).append(comptoir['name'])

    a_reprendre = [
        (depot, entete) for depot, (entete, _) in par_depot.items() if any(entete)
    ]
    if not a_reprendre:
        return

    # Seuls les dépôts encore vides : on ne défait pas une reprise manuelle.
    vides = set(
        Warehouse.objects.filter(
            id__in=[d for d, _ in a_reprendre], receipt_header='', receipt_footer='',
        ).values_list('id', flat=True)
    )
    for depot, (entete, pied) in a_reprendre:
        if depot in vides:
            Warehouse.objects.filter(id=depot).update(
                receipt_header=entete, receipt_footer=pied)

    for depot, noms in ambigus.items():
        logger.warning(
            "En-tête de ticket : le dépôt %s avait %s comptoirs aux en-têtes "
            "différents (%s). Celui du plus ancien a été repris ; relisez-le.",
            depot, len(noms), ', '.join(noms),
        )


def oublier(apps, schema_editor):
    """Les comptoirs gardent le leur : il n'y a rien à rendre."""


class Migration(migrations.Migration):

    # ⚠ `sales/0002_initial`, ET NON LA FEUILLE DE `sales`. Le corps lit
    #   `Register`, donc la dépendance est obligatoire ; mais viser la feuille
    #   ferait dépendre la branche `inventory` de chaque migration de `sales`,
    #   et `MigrationDataTestCase` ne pourrait plus éprouver une migration de
    #   données de `sales`. C'est le défaut que `cashbook/0014` a coûté : onze
    #   tests tombés d'un coup. Cette migration-ci n'exige que le comptoir et
    #   son dépôt, que `0002_initial` pose.
    dependencies = [
        ('inventory', '0026_entete_de_ticket_du_depot'),
        ('sales', '0002_initial'),
    ]

    operations = [migrations.RunPython(reprendre, oublier)]
