# Le matériel, première moitié : le catalogue (un prix par devise), le stock
# confié (grand livre + solde par détenteur, jamais négatif : c'est la base qui
# le refuse) et le compteur des numéros de vente. Aucune donnée existante n'est
# touchée.

import apps.core.clock
import django.db.models.deletion
import django.db.models.functions.text
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0006_taux_materiel'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EquipmentSequence',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('year', models.PositiveSmallIntegerField(unique=True)),
                ('last_value', models.PositiveIntegerField(default=0)),
            ],
        ),
        migrations.CreateModel(
            name='EquipmentItem',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('name', models.CharField(max_length=150)),
                ('kind', models.CharField(choices=[('terminal', 'Terminal POS'), ('printer', 'Imprimante Bluetooth'), ('other', 'Autre')], max_length=20)),
                ('description', models.TextField(blank=True)),
                ('is_active', models.BooleanField(default=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'article de matériel',
                'ordering': ['name'],
            },
        ),
        migrations.CreateModel(
            name='EquipmentHolding',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('units', models.IntegerField(default=0)),
                ('holder_agent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='equipment_holdings', to='partners.fieldagent')),
                ('holder_partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='equipment_holdings', to='partners.partner')),
                ('item', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='holdings', to='partners.equipmentitem')),
            ],
            options={
                'ordering': ['item__name'],
            },
        ),
        migrations.CreateModel(
            name='EquipmentPrice',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('currency', models.CharField(choices=[('USD', 'Dollar américain'), ('CDF', 'Franc congolais')], max_length=3)),
                ('amount', models.DecimalField(decimal_places=2, max_digits=14)),
                ('item', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='prices', to='partners.equipmentitem')),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['item', 'currency'],
            },
        ),
        migrations.CreateModel(
            name='EquipmentStockMovement',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('units', models.IntegerField()),
                ('balance_after', models.IntegerField()),
                ('kind', models.CharField(choices=[('issue', "Remis par l'administration"), ('return', "Repris par l'administration"), ('transfer', 'Transfert entre un partenaire et son agent'), ('sale', 'Vendu'), ('sale_cancel', 'Vente annulée'), ('adjustment', 'Ajustement')], max_length=20)),
                ('group_id', models.UUIDField(blank=True, null=True)),
                ('reason', models.TextField(blank=True)),
                ('recorded_by_role', models.CharField(max_length=20)),
                ('on_behalf', models.BooleanField(default=False)),
                ('holder_agent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='equipment_movements', to='partners.fieldagent')),
                ('holder_partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='equipment_movements', to='partners.partner')),
                ('item', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='movements', to='partners.equipmentitem')),
                ('recorded_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
        migrations.AddConstraint(
            model_name='equipmentitem',
            constraint=models.UniqueConstraint(django.db.models.functions.text.Lower('name'), name='partners_materiel_nom_unique'),
        ),
        migrations.AddConstraint(
            model_name='equipmentholding',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('holder_agent__isnull', True), ('holder_partner__isnull', False)), models.Q(('holder_agent__isnull', False), ('holder_partner__isnull', True)), _connector='OR'), name='partners_detention_un_detenteur'),
        ),
        migrations.AddConstraint(
            model_name='equipmentholding',
            constraint=models.CheckConstraint(condition=models.Q(('units__gte', 0)), name='partners_detention_jamais_negative'),
        ),
        migrations.AddConstraint(
            model_name='equipmentholding',
            constraint=models.UniqueConstraint(condition=models.Q(('holder_partner__isnull', False)), fields=('holder_partner', 'item'), name='partners_detention_unique_partenaire'),
        ),
        migrations.AddConstraint(
            model_name='equipmentholding',
            constraint=models.UniqueConstraint(condition=models.Q(('holder_agent__isnull', False)), fields=('holder_agent', 'item'), name='partners_detention_unique_agent'),
        ),
        migrations.AddConstraint(
            model_name='equipmentprice',
            constraint=models.UniqueConstraint(fields=('item', 'currency'), name='partners_prix_unique_devise'),
        ),
        migrations.AddConstraint(
            model_name='equipmentprice',
            constraint=models.CheckConstraint(condition=models.Q(('amount__gt', 0)), name='partners_prix_positif'),
        ),
        migrations.AddIndex(
            model_name='equipmentstockmovement',
            index=models.Index(fields=['holder_partner', 'created_at'], name='partners_mvt_partenaire'),
        ),
        migrations.AddIndex(
            model_name='equipmentstockmovement',
            index=models.Index(fields=['holder_agent', 'created_at'], name='partners_mvt_agent'),
        ),
        migrations.AddConstraint(
            model_name='equipmentstockmovement',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('holder_agent__isnull', True), ('holder_partner__isnull', False)), models.Q(('holder_agent__isnull', False), ('holder_partner__isnull', True)), _connector='OR'), name='partners_mouvement_un_detenteur'),
        ),
        migrations.AddConstraint(
            model_name='equipmentstockmovement',
            constraint=models.CheckConstraint(condition=models.Q(('units', 0), _negated=True), name='partners_mouvement_non_nul'),
        ),
        migrations.AddConstraint(
            model_name='equipmentstockmovement',
            constraint=models.CheckConstraint(condition=models.Q(('balance_after__gte', 0)), name='partners_mouvement_solde_positif'),
        ),
    ]
