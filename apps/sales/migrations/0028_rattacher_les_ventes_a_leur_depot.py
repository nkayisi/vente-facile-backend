"""
Avant de retirer la caisse de la vente : poser l'entrepôt qu'elle portait.

Une vente ancienne qui ne portait que sa caisse reçoit l'entrepôt de celle-ci.
Sans cela, retirer `Sale.register` ferait perdre à la vente le dernier lien qui
la rattachait à un dépôt, et elle sortirait du périmètre de son gérant sans que
rien ne le signale.

⚠ ELLE N'EMPLOIE PAS `bulk_update_rows`, comme `cashbook/0015` et pour la même
  raison : `sales` est tirée au manifeste et pagine sur `(updated_at, id)`, donc
  toucher l'horodatage de chaque vente ancienne ferait re-tirer tout
  l'historique sur chaque terminal du parc.

⚠ ELLE EST SÉPARÉE DE `0029` : PostgreSQL refuse de modifier une table dans la
  transaction qui vient d'en réécrire des lignes (« pending trigger events »).
  Voir `cashbook/0017`.

⚠ ELLE REJOUE LE CORPS DE `cashbook/0015` par import : paquets, garde de
  progression, filtre qui exige une source NON NULLE.
"""
import importlib

from django.db import migrations
from django.db.models import OuterRef


def rattacher_les_ventes(apps, schema_editor):
    reprise = importlib.import_module(
        'apps.cashbook.migrations.0015_rattacher_les_mouvements'
    )
    Vente = apps.get_model('sales', 'Sale')
    Caisse = apps.get_model('sales', 'Register')
    reprise._remplir(
        Vente,
        Caisse.objects.filter(pk=OuterRef('register_id')).values('warehouse_id')[:1],
        {'register_id__isnull': False, 'register__warehouse_id__isnull': False},
    )


def rien_a_defaire(apps, schema_editor):
    """Une colonne remplie ne se « désremplit » pas."""


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0027_devis_entrepot_et_une_session_par_personne'),
    ]

    operations = [migrations.RunPython(rattacher_les_ventes, rien_a_defaire)]
