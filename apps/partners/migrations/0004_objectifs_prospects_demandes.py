"""
Objectifs mensuels, carnet de prospects, demandes de versement.

⚠ La dépendance vers `organizations` vise `0001_initial` À LA MAIN, et non la
feuille que `makemigrations` choisit : le harnais de migrations refuse
d'éprouver une migration dont une autre application dépend (même piège que
`0001`). Le modèle `Organization` existe dès `0001_initial`, c'est tout ce
que la clé du prospect réclame.
"""

import apps.core.clock
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('organizations', '0001_initial'),
        ('partners', '0003_codes_en_majuscules'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name='partnerevent',
            name='kind',
            field=models.CharField(choices=[('shop_registered', 'Boutique inscrite'), ('first_payment', 'Premier paiement'), ('trial_expiring', 'Essai qui expire'), ('payout_received', 'Versement reçu'), ('payout_requested', 'Versement demandé'), ('payout_refused', 'Demande de versement refusée')], max_length=30),
        ),
        migrations.CreateModel(
            name='MonthlyObjective',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('month', models.DateField()),
                ('shops_registered', models.PositiveIntegerField(default=0)),
                ('shops_paying', models.PositiveIntegerField(default=0)),
                ('set_by_role', models.CharField(max_length=20)),
                ('agent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='objectives', to='partners.fieldagent')),
                ('partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='objectives', to='partners.partner')),
                ('set_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-month'],
                'constraints': [models.CheckConstraint(condition=models.Q(models.Q(('agent__isnull', True), ('partner__isnull', False)), models.Q(('agent__isnull', False), ('partner__isnull', True)), _connector='OR'), name='partners_objectif_un_titulaire'), models.CheckConstraint(condition=models.Q(('month__day', 1)), name='partners_objectif_premier_du_mois'), models.UniqueConstraint(condition=models.Q(('partner__isnull', False)), fields=('partner', 'month'), name='partners_objectif_unique_partenaire'), models.UniqueConstraint(condition=models.Q(('agent__isnull', False)), fields=('agent', 'month'), name='partners_objectif_unique_agent')],
            },
        ),
        migrations.CreateModel(
            name='PayoutRequest',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('amount', models.DecimalField(decimal_places=2, max_digits=14)),
                ('currency', models.CharField(max_length=3)),
                ('note', models.TextField(blank=True)),
                ('status', models.CharField(choices=[('pending', 'En attente'), ('settled', 'Réglée'), ('refused', 'Refusée'), ('cancelled', 'Annulée')], default='pending', max_length=20)),
                ('decided_at', models.DateTimeField(blank=True, null=True)),
                ('decision_reason', models.TextField(blank=True)),
                ('creditor_agent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='payout_requests', to='partners.fieldagent')),
                ('creditor_partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='payout_requests', to='partners.partner')),
                ('debtor_partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='payout_requests_to_settle', to='partners.partner')),
                ('decided_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('payout', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='request', to='partners.payout')),
                ('requested_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-created_at'],
                'constraints': [models.CheckConstraint(condition=models.Q(models.Q(('creditor_agent__isnull', True), ('creditor_partner__isnull', False)), models.Q(('creditor_agent__isnull', False), ('creditor_partner__isnull', True)), _connector='OR'), name='partners_demande_un_creancier'), models.CheckConstraint(condition=models.Q(('amount__gt', 0)), name='partners_demande_positive'), models.CheckConstraint(condition=models.Q(('currency', ''), _negated=True), name='partners_demande_devise'), models.CheckConstraint(condition=models.Q(models.Q(('payout__isnull', False), ('status', 'settled')), models.Q(models.Q(('status', 'settled'), _negated=True), ('payout__isnull', True)), _connector='OR'), name='partners_demande_reglee_par_un_versement'), models.UniqueConstraint(condition=models.Q(('creditor_partner__isnull', False), ('status', 'pending')), fields=('creditor_partner', 'currency'), name='partners_demande_unique_partenaire'), models.UniqueConstraint(condition=models.Q(('creditor_agent__isnull', False), ('status', 'pending')), fields=('creditor_agent', 'currency'), name='partners_demande_unique_agent')],
            },
        ),
        migrations.CreateModel(
            name='Prospect',
            fields=[
                ('created_at', models.DateTimeField(db_index=True, default=apps.core.clock.maintenant, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('shop_name', models.CharField(max_length=255)),
                ('contact_name', models.CharField(blank=True, max_length=255)),
                ('phone', models.CharField(blank=True, max_length=30)),
                ('area', models.CharField(blank=True, max_length=255)),
                ('city', models.CharField(blank=True, max_length=100)),
                ('business_type', models.CharField(blank=True, max_length=50)),
                ('note', models.TextField(blank=True)),
                ('follow_up_on', models.DateField(blank=True, null=True)),
                ('status', models.CharField(choices=[('new', 'Nouveau'), ('interested', 'Intéressé'), ('follow_up', 'À revoir'), ('converted', 'Inscrit'), ('lost', 'Perdu')], default='new', max_length=20)),
                ('converted_at', models.DateTimeField(blank=True, null=True)),
                ('agent', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='prospects', to='partners.fieldagent')),
                ('converted_organization', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='organizations.organization')),
                ('partner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='prospects', to='partners.partner')),
            ],
            options={
                'ordering': ['-created_at'],
                'indexes': [models.Index(fields=['status', 'follow_up_on'], name='partners_prospect_a_revoir')],
                'constraints': [models.CheckConstraint(condition=models.Q(models.Q(('agent__isnull', True), ('partner__isnull', False)), models.Q(('agent__isnull', False), ('partner__isnull', True)), _connector='OR'), name='partners_prospect_un_titulaire'), models.CheckConstraint(condition=models.Q(models.Q(('converted_at__isnull', False), ('converted_organization__isnull', False), ('status', 'converted')), models.Q(models.Q(('status', 'converted'), _negated=True), ('converted_at__isnull', True), ('converted_organization__isnull', True)), _connector='OR'), name='partners_prospect_conversion_complete'), models.UniqueConstraint(condition=models.Q(('converted_organization__isnull', False)), fields=('converted_organization',), name='partners_prospect_converti_une_fois')],
            },
        ),
    ]
