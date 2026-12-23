"""
La session de caisse quitte le mouvement : l'entrepôt est une COLONNE depuis
`0014` et `0015`, `0017` a rattaché les retardataires, et rien ne lit plus la
session.

⚠ ELLE N'EST PAS RÉVERSIBLE DE FAÇON UTILE : rétablir la colonne la rend vide,
  les sessions étant supprimées par `sales/0029`. La réversion n'existe que
  pour que le harnais de migrations puisse rebrousser chemin.

⚠ ELLE DOIT PRÉCÉDER `sales/0029` : tant qu'un champ désigne `RegisterSession`,
  supprimer ce modèle échoue.
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('cashbook', '0017_rattacher_les_retardataires'),
    ]

    operations = [migrations.RemoveField(model_name='cashmovement', name='session')]
