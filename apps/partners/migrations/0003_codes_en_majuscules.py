"""
Un code de parrainage s'écrit en majuscules, sans séparateur : la base le dit.

Aucune étape de données : tout code est écrit par `services.poser_code`, qui
passe par `codes.affichage()`. PostgreSQL valide la contrainte à l'ajout, donc
une ligne non conforme arrêterait cette migration bruyamment au lieu de rester.
"""

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('partners', '0002_planifier_taches'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='referralcode',
            constraint=models.CheckConstraint(condition=models.Q(('code__regex', '^[A-Z0-9]{4,12}$')), name='partners_code_majuscules'),
        ),
        migrations.AddConstraint(
            model_name='referralcode',
            constraint=models.CheckConstraint(condition=models.Q(('key__regex', '^[A-Z0-9]{4,12}$')), name='partners_cle_majuscules'),
        ),
    ]
