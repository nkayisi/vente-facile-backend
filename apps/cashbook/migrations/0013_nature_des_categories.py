"""
La nature des catégories de dépense : schéma, puis données.

┌──────────────────────────────────────────────────────────────────────────────┐
│ TOUT PASSE EN CHARGE, ET C'EST CE QUI REND LE DÉPLOIEMENT SÛR.               │
│                                                                              │
│ Le bénéfice net retirait jusqu'ici toute dépense payée. Avec toutes les      │
│ catégories en charge, il ne change pas le jour du déploiement : il ne        │
│ remontera que là où le PROPRIÉTAIRE l'aura décidé, en confirmant une nature. │
│                                                                              │
│ Une catégorie dont le nom évoque un achat de marchandises, un retrait ou un  │
│ équipement reçoit une `nature_proposee` : une question posée au              │
│ propriétaire, jamais une réponse. Classer d'office retirerait une vraie      │
│ charge (« Achat de fournitures ») sans que personne l'ait décidé.            │
└──────────────────────────────────────────────────────────────────────────────┘

L'heuristique est RECOPIÉE ici et figée : une migration ne doit pas changer de
sens quand le module vivant évolue. `apps/cashbook/tests/test_natures.py`
vérifie qu'à ce jour les deux disent la même chose.

⚠ `updated_at` est posé à la main : `queryset.update()` court-circuite
`save()`, et le tirage pagine sur `(updated_at, id)`. Le tirage de la table
porte de toute façon une révision (`PullTable('expense_categories',
revision=1)`) qui la fait retirer en entier par chaque terminal.

Idempotente : une proposition déjà posée ou une catégorie déjà créée ne sont
pas refaites.
"""
import unicodedata

from django.db import migrations, models
from django.utils import timezone

_CHOIX = [
    ('charge', 'Charge'),
    ('goods_purchase', 'Achat de marchandises'),
    ('owner_withdrawal', 'Retrait du propriétaire'),
    ('equipment', 'Équipement'),
]

# Copie figée de `apps/cashbook/natures.py` au 2026-12-08.
_JAMAIS = ('fourniture',)
_MOTS = (
    ('equipment', ('equipement', 'materiel', 'investissement', 'mobilier', 'immobilisation', 'outillage')),
    ('owner_withdrawal', ('retrait', 'prelevement', 'proprietaire', 'patron', 'dividende')),
    ('goods_purchase', ('marchandise', 'approvision', 'reassort', 'ravitaill', 'grossiste', 'fournisseur', 'stock', 'achat')),
)
_PAR_DEFAUT = (
    ('Achat de marchandises', 'GOODS_PURCHASE', 'goods_purchase'),
    ('Retrait du propriétaire', 'OWNER_WITHDRAWAL', 'owner_withdrawal'),
    ('Équipement', 'EQUIPMENT', 'equipment'),
)


def proposer(nom):
    decompose = unicodedata.normalize('NFKD', nom or '')
    texte = ''.join(c for c in decompose if not unicodedata.combining(c)).lower()
    if not texte or any(mot in texte for mot in _JAMAIS):
        return None
    for nature, mots in _MOTS:
        if any(mot in texte for mot in mots):
            return nature
    return None


def classer(apps, schema_editor):
    ExpenseCategory = apps.get_model('cashbook', 'ExpenseCategory')
    Organization = apps.get_model('organizations', 'Organization')
    maintenant = timezone.now()

    for categorie in ExpenseCategory.objects.filter(nature_proposee__isnull=True).iterator():
        proposition = proposer(categorie.name)
        if proposition and categorie.nature == 'charge':
            ExpenseCategory.objects.filter(pk=categorie.pk).update(
                nature_proposee=proposition, updated_at=maintenant,
            )

    for org in Organization.objects.all().iterator():
        existantes = ExpenseCategory.objects.filter(organization_id=org.id)
        for nom, code, nature in _PAR_DEFAUT:
            if existantes.filter(name__iexact=nom).exists():
                continue
            # Une catégorie qui a déjà cette nature, ou à qui on la propose,
            # suffit : en créer une seconde ferait deux places pour un même
            # geste, et le marchand ne saurait pas laquelle employer.
            if existantes.filter(models.Q(nature=nature) | models.Q(nature_proposee=nature)).exists():
                continue
            ExpenseCategory.objects.create(
                organization_id=org.id, name=nom, code=code, nature=nature,
                is_active=True,
            )


def rien(apps, schema_editor):
    """Le schéma recule avec les colonnes ; les catégories créées restent, elles
    peuvent porter des dépenses."""


class Migration(migrations.Migration):

    dependencies = [
        ('cashbook', '0012_devise_jamais_vide'),
        ('organizations', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='expensecategory',
            name='nature',
            field=models.CharField(choices=_CHOIX, default='charge', max_length=20),
        ),
        migrations.AddField(
            model_name='expensecategory',
            name='nature_proposee',
            field=models.CharField(blank=True, choices=_CHOIX, max_length=20, null=True),
        ),
        migrations.RunPython(classer, rien),
    ]
