"""
Planifie le rapprochement des paiements de matériel (toutes les 5 minutes), sur
le modèle de `0002`. Module éteint, la tâche rend la main sans une requête.
"""
from django.db import migrations

TACHES = (
    (
        'parrainage_rapprocher_paiements_materiel', 'apps.partners.tasks.rapprocher_paiements_materiel',
        {'every': 5, 'period': 'minutes'},
        "Interroge Moko pour les paiements de matériel en attente ou échoués, à leur cadence.",
    ),
)


def forwards(apps, schema_editor):
    IntervalSchedule = apps.get_model('django_celery_beat', 'IntervalSchedule')
    PeriodicTask = apps.get_model('django_celery_beat', 'PeriodicTask')
    for nom, chemin, plan, description in TACHES:
        intervalle, _ = IntervalSchedule.objects.get_or_create(**plan)
        PeriodicTask.objects.update_or_create(
            name=nom,
            defaults={
                'task': chemin, 'enabled': True, 'description': description,
                'interval': intervalle, 'crontab': None,
            },
        )


def backwards(apps, schema_editor):
    PeriodicTask = apps.get_model('django_celery_beat', 'PeriodicTask')
    PeriodicTask.objects.filter(name__in=[t[0] for t in TACHES]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0009_paiements_materiel'),
        ('django_celery_beat', '0019_alter_periodictasks_options'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
