"""
La caisse disparaît : `Register`, `RegisterSession` et le fonds par devise.

┌──────────────────────────────────────────────────────────────────────────────┐
│ IRRÉVERSIBLE, ET DÉCIDÉ.                                                     │
│                                                                              │
│ Vendre ne demande plus d'ouvrir une caisse ; le comptage remplace le Z ;     │
│ l'entrepôt de chaque vente et de chaque mouvement est une colonne. Les       │
│ sessions passées - et avec elles les Z déjà tirés - sont supprimées avec     │
│ leurs tables. Ce que la migration PRÉSERVE, c'est l'entrepôt : `0028` a      │
│ rattaché chaque vente à celui de sa caisse avant que la colonne ne parte.    │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ L'ORDRE EST PORTEUR. `cashbook/0018` retire `CashMovement.session` d'abord :
  tant qu'un champ désigne `RegisterSession`, la supprimer échoue. Les trois
  modèles tombent ensuite du plus dépendant au moins dépendant (le fonds par
  devise désigne la session, la session désigne la caisse).

⚠ ELLE DÉPEND AUSSI DE `inventory/0027`, qui lit `Register` par `get_model` pour
  reprendre l'en-tête de ticket des caisses sur leur entrepôt. Sans cette
  dépendance, rien n'empêcherait Django de supprimer `Register` AVANT cette
  reprise, sur une base neuve : `LookupError` au milieu d'un déploiement.

⚠ ELLE N'EST RÉVERSIBLE QUE POUR LE HARNAIS : les tables reviennent vides.
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0028_rattacher_les_ventes_a_leur_depot'),
        ('cashbook', '0018_retirer_la_session'),
        ('inventory', '0027_reprendre_les_entetes'),
    ]

    operations = [
        migrations.RemoveField(model_name='sale', name='session'),
        migrations.RemoveField(model_name='sale', name='register'),
        migrations.DeleteModel(name='RegisterSessionCurrencyBalance'),
        migrations.DeleteModel(name='RegisterSession'),
        migrations.DeleteModel(name='Register'),
    ]
