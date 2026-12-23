"""
Avant de retirer la session du mouvement : poser l'entrepôt sur ce qui reste nul.

┌──────────────────────────────────────────────────────────────────────────────┐
│ ELLE NE PERD AUCUN CLOISONNEMENT, ET ELLE LE VÉRIFIE AVANT DE COUPER.        │
│                                                                              │
│ `0015` a posé l'entrepôt de chaque mouvement existant. Mais un mouvement a   │
│ pu naître depuis, par un chemin qui ne rattachait que la session (un         │
│ terminal resté sur l'ancienne version) : sans entrepôt sur la colonne, il    │
│ sortirait du périmètre de son gérant à l'instant où la session disparaît,    │
│ et RIEN ne le signalerait - il disparaîtrait, simplement.                    │
│                                                                              │
│ On rejoue donc la reprise de `0015` sur ce qui reste nul. Elle ne peut pas   │
│ échouer faute de source : `Register.warehouse` est non nul, donc toute ligne │
│ qui porte une session est rattachable. Un refus n'aurait aucun cas où        │
│ s'appliquer ; le remplissage les couvre tous.                                │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ ELLE EST SÉPARÉE DE `0018`, ET C'EST UNE CONTRAINTE DE POSTGRESQL : réécrire
  des lignes puis modifier la table DANS LA MÊME TRANSACTION échoue avec
  « cannot ALTER TABLE "cash_movements" because it has pending trigger
  events » (les clés étrangères différées n'ont pas encore été vérifiées).
  Trouvé en répétant la migration sur une copie de la base de dev, pas à la
  relecture : rien dans la suite ne pouvait le voir, une base de test étant
  vide.

⚠ ELLE REJOUE `0015` PAR IMPORT, PAS PAR COPIE : le corps (paquets, garde de
  progression, filtres qui exigent une source NON NULLE) a été éprouvé, et en
  écrire un second reproduirait les défauts qu'il a déjà payés.
"""
import importlib

from django.db import migrations


def rattacher_les_retardataires(apps, schema_editor):
    reprise = importlib.import_module(
        'apps.cashbook.migrations.0015_rattacher_les_mouvements'
    )
    reprise.rattacher(apps, schema_editor)


def rien_a_defaire(apps, schema_editor):
    """Une colonne remplie ne se « désremplit » pas : `0015` oublie déjà tout."""


class Migration(migrations.Migration):

    # ⚠ `sales/0002_initial` COMME `0015` : le corps lit `sales.Sale` et
    #   `sales.RegisterSession` par `apps.get_model`. Viser la feuille de
    #   `sales` rendrait cette migration impossible à éprouver, la migration
    #   qui supprime les caisses en dépendant déjà.
    dependencies = [
        ('cashbook', '0016_comptage_de_caisse'),
        ('sales', '0002_initial'),
    ]

    operations = [migrations.RunPython(rattacher_les_retardataires, rien_a_defaire)]
