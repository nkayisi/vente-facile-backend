"""
L'entrepôt de chaque mouvement, figé AVANT que les caisses disparaissent.

Jusqu'ici il se lisait par trois jointures. La migration pose sur chaque ligne
le dépôt que ces jointures lui donnaient, dans le même ordre : la vente, sinon
la dépense, sinon la session et son comptoir. Après elle, l'ensemble que
`filter_cash_movement_queryset` rend est INCHANGÉ - c'est ce qui permet de la
déployer seule.

⚠ ELLE N'EMPLOIE PAS `bulk_update_rows`, ET C'EST L'INVERSE DE LA RÈGLE
  ORDINAIRE. `test_bulk_write_visibility.py` exempte explicitement les
  migrations, et pour une raison qui mord ici : `bulk_update_rows` pose
  `updated_at`, or `cash_movements` est tirée au manifeste et pagine sur
  `(updated_at, id)`. Toucher l'horodatage de chaque ligne ferait RE-TIRER
  TOUT L'HISTORIQUE DE CAISSE sur chaque terminal du parc, pour une colonne
  qu'aucun terminal ne lit encore. On remplit donc sans bouger l'horodatage.

⚠ Conséquence à ne pas taire : un terminal en service ne connaîtra la colonne
  que pour les lignes re-tirées plus tard. Sans portée - un terminal ne borne
  son livre de caisse que par son propre auteur, et c'est le SERVEUR qui
  applique le périmètre d'entrepôt.

⚠ `update()` REFUSE UNE JOINTURE : `update(warehouse_id=F('sale__warehouse_id'))`
  lève. D'où les sous-requêtes. Un FILTRE, lui, traverse une relation sans
  difficulté : Django le réécrit en sous-requête.

⚠ ON NE DEMANDE QUE CE QU'ON PEUT ÉCRIRE, et c'est ce qui fait terminer la
  boucle. Une ligne dont la source existe mais n'a PAS d'entrepôt - une charge
  d'établissement, une vente ancienne - serait sinon sélectionnée, réécrite à
  NULL, comptée comme touchée, et retrouvée au paquet suivant : mesuré, 2 076
  tours en trois secondes sur quatre lignes. PostgreSQL compte une réécriture à
  l'identique parmi les lignes touchées, donc aucune garde sur ce compte ne
  peut voir la différence. Le filtre exige donc `source__warehouse_id` NON NUL.

Rejouable : chaque passe ne touche que les lignes encore nulles.
"""
from django.db import migrations
from django.db.models import OuterRef, Subquery

#: Assez grand pour que la migration ne traîne pas, assez petit pour qu'un
#: verrou ne tienne pas toute la table d'un coup.
LOT = 2000


def _remplir(Mouvement, sous_requete, filtre):
    """Pose l'entrepôt par paquets, sur les seules lignes encore nulles.

    ⚠ LE NOMBRE DE TOURS EST BORNÉ, ET C'EST UNE GARDE DE DÉPLOIEMENT.
      `entrypoint.sh` est en `set -e` : une migration qui ne finit pas empêche
      Gunicorn de démarrer, donc arrête la caisse de tous les marchands, et le
      verrou qu'elle tient se voit en base bien avant qu'on en comprenne la
      cause. Mieux vaut un échec qui NOMME le filtre fautif. Le compte est
      connu d'avance : un paquet par `LOT` lignes candidates, plus un tour de
      sortie et une marge.
    """
    total = 0
    candidates = Mouvement.objects.filter(warehouse_id__isnull=True, **filtre).count()
    for _tour in range(candidates // LOT + 2):
        ids = list(
            Mouvement.objects.filter(warehouse_id__isnull=True, **filtre)
            .values_list('pk', flat=True)[:LOT]
        )
        if not ids:
            return total
        # ⚠ Le `filter` est REPOSÉ dans l'update, et il porte la source NON
        #   NULLE : c'est lui qui écarte une ligne dont la source aurait été
        #   vidée entre le SELECT et l'UPDATE. Sans ce filtre, elle serait
        #   réécrite à NULL et retrouvée au paquet suivant, indéfiniment.
        touchees = Mouvement.objects.filter(pk__in=ids, **filtre).update(
            warehouse_id=Subquery(sous_requete)
        )
        total += touchees
        if touchees == 0:
            # CEINTURE, et non la garde principale : le filtre ci-dessus écarte
            # déjà les lignes non rattachables. Elle ne mord que si une écriture
            # concurrente a vidé la source entre le SELECT et l'UPDATE.
            return total

    raise RuntimeError(
        f"cashbook/0015 : la boucle de remplissage ne progresse pas "
        f"({candidates} ligne(s) candidate(s), filtre {filtre}). Une ligne est "
        f"sélectionnée sans pouvoir être écrite : le filtre doit exiger une "
        f"source qui PORTE un entrepôt."
    )


def rattacher(apps, schema_editor):
    Mouvement = apps.get_model('cashbook', 'CashMovement')
    Vente = apps.get_model('sales', 'Sale')
    Depense = apps.get_model('cashbook', 'Expense')
    Session = apps.get_model('sales', 'RegisterSession')

    # L'ORDRE EST CELUI DE LA CASCADE QU'ON REMPLACE.
    _remplir(
        Mouvement,
        Vente.objects.filter(pk=OuterRef('sale_id')).values('warehouse_id')[:1],
        {'sale_id__isnull': False, 'sale__warehouse_id__isnull': False},
    )
    _remplir(
        Mouvement,
        Depense.objects.filter(pk=OuterRef('expense_id')).values('warehouse_id')[:1],
        {'expense_id__isnull': False, 'expense__warehouse_id__isnull': False},
    )
    _remplir(
        Mouvement,
        Session.objects.filter(pk=OuterRef('session_id')).values('register__warehouse_id')[:1],
        {'session_id__isnull': False,
         'session__register__warehouse_id__isnull': False},
    )


def oublier(apps, schema_editor):
    """La colonne se vide : la cascade des trois chemins reste lisible."""
    apps.get_model('cashbook', 'CashMovement').objects.update(warehouse_id=None)


class Migration(migrations.Migration):

    # ⚠ `sales/0002_initial` EST OBLIGATOIRE, ET CE N'EST PAS DU ZÈLE. Le corps
    #   lit `sales.Sale` et `sales.RegisterSession` par `apps.get_model` : sans
    #   cette dépendance, Django est libre d'appliquer cette migration AVANT
    #   que `sales` existe, et la reprise lèverait `LookupError` au milieu d'un
    #   déploiement. Elle vise la migration qui crée `Sale.warehouse`, PAS la
    #   feuille : viser la feuille ferait dépendre toute la branche des
    #   dernières migrations d'`inventory`, et le harnais ne pourrait plus en
    #   éprouver une seule (voir l'encadré de `0014`).
    dependencies = [
        ('cashbook', '0014_entrepot_du_mouvement'),
        ('sales', '0002_initial'),
    ]

    operations = [migrations.RunPython(rattacher, oublier)]
