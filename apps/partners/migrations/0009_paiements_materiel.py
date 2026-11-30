"""
Les paiements Mobile Money d'une vente de matériel (préfixe ``vf_mat_``).
Une seule tentative en attente par vente ; aucune donnée existante touchée.
"""

import apps.core.clock
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0008_ventes_de_materiel'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EquipmentPayment',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('reference', models.CharField(max_length=64, unique=True)),
                ('amount', models.DecimalField(decimal_places=2, max_digits=14)),
                ('currency', models.CharField(choices=[('USD', 'Dollar américain'), ('CDF', 'Franc congolais')], max_length=3)),
                ('operator', models.CharField(max_length=20)),
                ('customer_number', models.CharField(max_length=20)),
                ('status', models.CharField(choices=[('pending', 'En attente'), ('completed', 'Encaissé'), ('failed', 'Échoué')], default='pending', max_length=20)),
                ('initiated_by_role', models.CharField(max_length=20)),
                ('external_id', models.CharField(blank=True, max_length=255)),
                ('external_transaction_id', models.CharField(blank=True, max_length=255)),
                ('failure_reason', models.TextField(blank=True)),
                ('paid_at', models.DateTimeField(blank=True, null=True)),
                ('last_reconciled_at', models.DateTimeField(blank=True, null=True)),
                ('reconcile_attempts', models.PositiveIntegerField(default=0)),
                ('initiated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('sale', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='payments', to='partners.equipmentsale')),
            ],
            options={
                'verbose_name': 'paiement de matériel',
                'ordering': ['-created_at'],
                'indexes': [models.Index(fields=['status', 'last_reconciled_at'], name='partners_paiement_mat_rapproch')],
                'constraints': [models.UniqueConstraint(condition=models.Q(('status', 'pending')), fields=('sale',), name='partners_paiement_mat_un_en_attente'), models.CheckConstraint(condition=models.Q(('amount__gt', 0)), name='partners_paiement_mat_positif'), models.CheckConstraint(condition=models.Q(models.Q(('paid_at__isnull', False), ('status', 'completed')), models.Q(('status', 'completed'), _negated=True), _connector='OR'), name='partners_paiement_mat_date')],
            },
        ),
    ]
