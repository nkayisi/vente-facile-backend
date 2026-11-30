# Deux taux par conditions, chacun facultatif : `rate` (abonnements, le taux
# d'origine) et `equipment_rate` (matériel). Aucune écriture de données : le
# taux existant reste le taux abonnement, le taux matériel naît vide, donc
# personne ne touche sur le matériel tant que l'admin ne l'a pas fixé.

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0005_contrat_sans_fin'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='agentterms',
            name='partners_aterms_taux_borne',
        ),
        migrations.RemoveConstraint(
            model_name='partnerterms',
            name='partners_terms_taux_borne',
        ),
        migrations.AddField(
            model_name='agentterms',
            name='equipment_rate',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True),
        ),
        migrations.AddField(
            model_name='partnerterms',
            name='equipment_rate',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True),
        ),
        migrations.AlterField(
            model_name='agentterms',
            name='rate',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True),
        ),
        migrations.AlterField(
            model_name='partnerterms',
            name='rate',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True),
        ),
        migrations.AlterField(
            model_name='paymentevaluation',
            name='outcome',
            field=models.CharField(choices=[('commissioned', 'Commission due'), ('outside_contract', 'Hors contrat'), ('partner_inactive', 'Partenaire fermé'), ('agent_inactive', 'Agent désactivé'), ('zero_amount', 'Montant nul'), ('not_eligible', 'Aucun taux sur cette source')], max_length=30),
        ),
        migrations.AddConstraint(
            model_name='agentterms',
            constraint=models.CheckConstraint(condition=models.Q(('rate__isnull', True), models.Q(('rate__gt', 0), ('rate__lte', 100)), _connector='OR'), name='partners_aterms_taux_borne'),
        ),
        migrations.AddConstraint(
            model_name='agentterms',
            constraint=models.CheckConstraint(condition=models.Q(('equipment_rate__isnull', True), models.Q(('equipment_rate__gt', 0), ('equipment_rate__lte', 100)), _connector='OR'), name='partners_aterms_taux_materiel_borne'),
        ),
        migrations.AddConstraint(
            model_name='partnerterms',
            constraint=models.CheckConstraint(condition=models.Q(('rate__isnull', True), models.Q(('rate__gt', 0), ('rate__lte', 100)), _connector='OR'), name='partners_terms_taux_borne'),
        ),
        migrations.AddConstraint(
            model_name='partnerterms',
            constraint=models.CheckConstraint(condition=models.Q(('equipment_rate__isnull', True), models.Q(('equipment_rate__gt', 0), ('equipment_rate__lte', 100)), _connector='OR'), name='partners_terms_taux_materiel_borne'),
        ),
        migrations.AddConstraint(
            model_name='partnerterms',
            constraint=models.CheckConstraint(condition=models.Q(('rate__isnull', False), ('equipment_rate__isnull', False), _connector='OR'), name='partners_terms_un_taux_au_moins'),
        ),
    ]
