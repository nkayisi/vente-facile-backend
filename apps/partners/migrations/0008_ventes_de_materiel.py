"""
Le matériel, seconde moitié : les ventes, leurs lignes à prix figé, et
l'origine d'une ligne de commission (abonnement ou matériel).

⚠ La dépendance vers `organizations` vise `0001_initial` À LA MAIN (motif de
`0001` et `0004`) : le harnais de migrations refuse d'éprouver une migration
dont une autre application dépend. Les lignes de commission existantes
prennent l'origine `subscription` par défaut ; aucune autre donnée n'est
touchée.
"""

import apps.core.clock
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('organizations', '0001_initial'),
        ('partners', '0007_materiel_catalogue_stock'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EquipmentSaleLine',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('units', models.PositiveIntegerField()),
                ('unit_price', models.DecimalField(decimal_places=2, max_digits=14)),
                ('line_total', models.DecimalField(decimal_places=2, max_digits=14)),
            ],
            options={
                'ordering': ['item__name'],
            },
        ),
        migrations.AddField(
            model_name='commissionline',
            name='origin',
            field=models.CharField(choices=[('subscription', 'Abonnement'), ('equipment', 'Matériel')], default='subscription', max_length=20),
        ),
        migrations.AlterField(
            model_name='anomaly',
            name='kind',
            field=models.CharField(choices=[('attribution_failed', 'Rattachement impossible'), ('evaluation_failed', 'Évaluation impossible'), ('payment_no_longer_completed', "Paiement qui n'est plus encaissé"), ('equipment_double_payment', 'Vente de matériel payée deux fois'), ('equipment_payment_mismatch', 'Paiement de matériel différent de la vente'), ('equipment_evaluation_failed', 'Commission de matériel impossible')], max_length=40),
        ),
        migrations.AlterField(
            model_name='commissionline',
            name='evaluation',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='lines', to='partners.paymentevaluation'),
        ),
        migrations.AlterField(
            model_name='partnerevent',
            name='kind',
            field=models.CharField(choices=[('shop_registered', 'Boutique inscrite'), ('first_payment', 'Premier paiement'), ('trial_expiring', 'Essai qui expire'), ('payout_received', 'Versement reçu'), ('payout_requested', 'Versement demandé'), ('payout_refused', 'Demande de versement refusée'), ('stock_received', 'Matériel reçu'), ('equipment_sale_settled', 'Vente de matériel réglée'), ('equipment_payment_failed', 'Paiement Mobile Money échoué')], max_length=30),
        ),
        migrations.CreateModel(
            name='EquipmentSale',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('number', models.CharField(max_length=20, unique=True)),
                ('buyer_name', models.CharField(blank=True, max_length=255)),
                ('buyer_phone', models.CharField(blank=True, max_length=30)),
                ('currency', models.CharField(choices=[('USD', 'Dollar américain'), ('CDF', 'Franc congolais')], max_length=3)),
                ('decimals', models.PositiveSmallIntegerField()),
                ('total', models.DecimalField(decimal_places=2, max_digits=14)),
                ('status', models.CharField(choices=[('awaiting_payment', 'À régler'), ('confirmed', 'Réglée'), ('cancelled', 'Annulée')], default='awaiting_payment', max_length=20)),
                ('channel', models.CharField(blank=True, choices=[('admin_cash', "Espèces remises à l'administration"), ('mobile_money', 'Mobile Money')], max_length=20)),
                ('sold_at', models.DateTimeField()),
                ('declared_by_role', models.CharField(max_length=20)),
                ('confirmed_at', models.DateTimeField(blank=True, null=True)),
                ('cash_reference', models.CharField(blank=True, max_length=100)),
                ('note', models.TextField(blank=True)),
                ('outcome', models.CharField(blank=True, choices=[('commissioned', 'Commission due'), ('outside_contract', 'Hors contrat'), ('partner_inactive', 'Partenaire fermé'), ('agent_inactive', 'Agent désactivé'), ('zero_amount', 'Montant nul'), ('not_eligible', 'Aucun taux sur cette source')], max_length=30)),
                ('rules_version', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('evaluated_at', models.DateTimeField(blank=True, null=True)),
                ('cancelled_at', models.DateTimeField(blank=True, null=True)),
                ('cancelled_by_role', models.CharField(blank=True, max_length=20)),
                ('cancel_reason', models.TextField(blank=True)),
                ('buyer_organization', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='organizations.organization')),
                ('cancelled_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('confirmed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('declared_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('seller_agent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='equipment_sales', to='partners.fieldagent')),
                ('seller_partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='equipment_sales', to='partners.partner')),
            ],
            options={
                'verbose_name': 'vente de matériel',
                'ordering': ['-sold_at'],
            },
        ),
        migrations.AddField(
            model_name='commissionline',
            name='equipment_sale',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='commission_lines', to='partners.equipmentsale'),
        ),
        migrations.AddField(
            model_name='equipmentstockmovement',
            name='sale',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='stock_movements', to='partners.equipmentsale'),
        ),
        migrations.AddConstraint(
            model_name='commissionline',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('equipment_sale__isnull', True), ('evaluation__isnull', False), ('origin', 'subscription')), models.Q(('equipment_sale__isnull', False), ('evaluation__isnull', True), ('origin', 'equipment')), _connector='OR'), name='partners_ligne_origine'),
        ),
        migrations.AddConstraint(
            model_name='commissionline',
            constraint=models.UniqueConstraint(condition=models.Q(('creditor_partner__isnull', False), ('equipment_sale__isnull', False), models.Q(('kind', 'reversal'), _negated=True)), fields=('equipment_sale', 'creditor_partner'), name='partners_ligne_vente_unique_partenaire'),
        ),
        migrations.AddConstraint(
            model_name='commissionline',
            constraint=models.UniqueConstraint(condition=models.Q(('creditor_agent__isnull', False), ('equipment_sale__isnull', False), models.Q(('kind', 'reversal'), _negated=True)), fields=('equipment_sale', 'creditor_agent'), name='partners_ligne_vente_unique_agent'),
        ),
        migrations.AddField(
            model_name='equipmentsaleline',
            name='item',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='sale_lines', to='partners.equipmentitem'),
        ),
        migrations.AddField(
            model_name='equipmentsaleline',
            name='sale',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='lines', to='partners.equipmentsale'),
        ),
        migrations.AddIndex(
            model_name='equipmentsale',
            index=models.Index(fields=['status', 'sold_at'], name='partners_vente_statut'),
        ),
        migrations.AddConstraint(
            model_name='equipmentsale',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('seller_agent__isnull', True), ('seller_partner__isnull', False)), models.Q(('seller_agent__isnull', False), ('seller_partner__isnull', True)), _connector='OR'), name='partners_vente_un_vendeur'),
        ),
        migrations.AddConstraint(
            model_name='equipmentsale',
            constraint=models.CheckConstraint(condition=models.Q(('total__gt', 0)), name='partners_vente_positive'),
        ),
        migrations.AddConstraint(
            model_name='equipmentsale',
            constraint=models.CheckConstraint(condition=models.Q(('buyer_organization__isnull', False), models.Q(('buyer_name', ''), _negated=True), _connector='OR'), name='partners_vente_un_acheteur'),
        ),
        migrations.AddConstraint(
            model_name='equipmentsale',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('cancelled_at__isnull', True), ('channel', ''), ('confirmed_at__isnull', True), ('status', 'awaiting_payment')), models.Q(('cancelled_at__isnull', True), ('confirmed_at__isnull', False), ('status', 'confirmed'), models.Q(('channel', ''), _negated=True)), models.Q(('cancelled_at__isnull', False), ('status', 'cancelled')), _connector='OR'), name='partners_vente_etat_coherent'),
        ),
        migrations.AddConstraint(
            model_name='equipmentsaleline',
            constraint=models.UniqueConstraint(fields=('sale', 'item'), name='partners_ligne_vente_un_article'),
        ),
        migrations.AddConstraint(
            model_name='equipmentsaleline',
            constraint=models.CheckConstraint(condition=models.Q(('units__gt', 0)), name='partners_ligne_vente_positive'),
        ),
    ]
