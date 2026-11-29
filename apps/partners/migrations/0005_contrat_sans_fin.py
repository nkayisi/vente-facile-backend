"""
Le contrat d'un partenaire peut être à DURÉE INDÉTERMINÉE : ``contract_end`` nul.

Schéma seul, aucune ligne n'est réécrite : les contrats existants gardent leur fin.
La contrainte d'ordre prend la forme de celle des agents (une fin nulle passe).
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0004_objectifs_prospects_demandes'),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='partnerterms',
            name='partners_terms_contrat_ordonne',
        ),
        migrations.AlterField(
            model_name='partnerterms',
            name='contract_end',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name='partnerterms',
            constraint=models.CheckConstraint(
                condition=models.Q(('contract_end__isnull', True), ('contract_end__gte', models.F('contract_start')), _connector='OR'),
                name='partners_terms_contrat_ordonne',
            ),
        ),
    ]
