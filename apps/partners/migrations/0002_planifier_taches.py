# Planifie les tâches du parrainage, dans le fuseau de CELERY_TIMEZONE
# (Africa/Kinshasa). Module éteint, ces tâches rendent la main sans une requête.

from django.db import migrations

TACHES = (
    # (nom, chemin, planification, description)
    (
        'parrainage_balayer_paiements', 'apps.partners.tasks.balayer_paiements',
        {'every': 10, 'period': 'minutes'},
        "Évalue les paiements Mobile Money confirmés qui n'ont pas encore leurs commissions.",
    ),
    (
        'parrainage_clore_les_mois', 'apps.partners.tasks.clore_les_mois',
        {'minute': '30', 'hour': '0', 'day_of_month': '1'},
        'Arrête les relevés des mois révolus, le 1er à 00:30.',
    ),
    (
        'parrainage_evenements_du_jour', 'apps.partners.tasks.evenements_du_jour',
        {'minute': '0', 'hour': '7'},
        "Prévient le réseau des essais qui expirent sous trois jours, à 07:00.",
    ),
)


def forwards(apps, schema_editor):
    CrontabSchedule = apps.get_model('django_celery_beat', 'CrontabSchedule')
    IntervalSchedule = apps.get_model('django_celery_beat', 'IntervalSchedule')
    PeriodicTask = apps.get_model('django_celery_beat', 'PeriodicTask')

    for nom, chemin, plan, description in TACHES:
        if 'every' in plan:
            intervalle, _ = IntervalSchedule.objects.get_or_create(**plan)
            planif = {'interval': intervalle, 'crontab': None}
        else:
            cron, _ = CrontabSchedule.objects.get_or_create(
                minute=plan['minute'], hour=plan['hour'], day_of_week='*',
                day_of_month=plan.get('day_of_month', '*'), month_of_year='*',
            )
            planif = {'crontab': cron, 'interval': None}
        PeriodicTask.objects.update_or_create(
            name=nom,
            defaults={'task': chemin, 'enabled': True, 'description': description, **planif},
        )


def backwards(apps, schema_editor):
    PeriodicTask = apps.get_model('django_celery_beat', 'PeriodicTask')
    PeriodicTask.objects.filter(name__in=[t[0] for t in TACHES]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0001_modele_du_parrainage'),
        ('django_celery_beat', '0019_alter_periodictasks_options'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
