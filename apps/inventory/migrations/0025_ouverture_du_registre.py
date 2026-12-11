"""
Ouvre le registre des lots : une ligne `reprise` par lot qui porte une quantité.

Sans elle, le premier invariant (Σ registre d'un lot = sa quantité) serait faux
dès le déploiement pour tous les lots existants. Rejouable : un lot qui a déjà
une ligne de registre est laissé tel quel.

⚠ Elle n'efface AUCUNE dérive : un lot qui porte plus que le stock (Σ lots >
Σ stock) reste tel quel ici. C'est `reparer_lots`, en simulation d'abord, qui
le rogne en nommant chaque lot : une migration ne décide pas en silence de ce
qui a disparu d'un rayon.
"""
from django.db import migrations


def ouvrir(apps, schema_editor):
    StockBatch = apps.get_model('inventory', 'StockBatch')
    StockBatchEntry = apps.get_model('inventory', 'StockBatchEntry')

    deja = set(StockBatchEntry.objects.values_list('batch_id', flat=True).distinct())
    lignes = []
    for lot in StockBatch.objects.filter(quantity__gt=0).only(
        'id', 'organization_id', 'quantity',
    ).iterator(chunk_size=1000):
        if lot.id in deja:
            continue
        lignes.append(StockBatchEntry(
            organization_id=lot.organization_id,
            batch_id=lot.id,
            quantity=lot.quantity,
            kind='reprise',
            data={'ouverture': True},
            notes="Ouverture du registre",
        ))
        if len(lignes) >= 1000:
            StockBatchEntry.objects.bulk_create(lignes)
            lignes = []
    if lignes:
        StockBatchEntry.objects.bulk_create(lignes)


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0024_registre_des_lots'),
    ]

    operations = [
        migrations.RunPython(ouvrir, migrations.RunPython.noop),
    ]
