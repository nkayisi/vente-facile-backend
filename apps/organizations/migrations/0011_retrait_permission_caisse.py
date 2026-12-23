"""
Retire `sales.manage_registers` des droits accordés à la main.

La caisse n'existe plus et la permission a quitté le catalogue. Mais
`OrganizationMembership.extra_permissions` peut encore la porter : les
validateurs refusent « Permissions invalides » dès qu'un client renvoie la liste
existante du membre, donc le marchand ne pourrait plus modifier ses droits.

⚠ `updated_at` est posé par `bulk_update_rows` : `memberships` descend au
  tirage, et une ligne dont l'horodatage ne bouge pas est invisible aux
  terminaux. Idempotente : relancée, elle ne trouve plus rien à retirer.
"""
from django.db import migrations

CODE_RETIRE = 'sales.manage_registers'


def retirer(apps, schema_editor):
    from apps.core.bulk import bulk_update_rows

    Membership = apps.get_model('organizations', 'OrganizationMembership')
    for membre in Membership.objects.all().iterator():
        accordees = membre.extra_permissions or []
        if CODE_RETIRE not in accordees:
            continue
        bulk_update_rows(
            Membership.objects.filter(pk=membre.pk),
            extra_permissions=[p for p in accordees if p != CODE_RETIRE],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('organizations', '0010_consultation_tous_entrepots'),
    ]

    operations = [
        migrations.RunPython(retirer, migrations.RunPython.noop),
    ]
