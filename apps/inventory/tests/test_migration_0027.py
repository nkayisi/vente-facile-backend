"""
`inventory/0027` sur de vraies lignes : l'en-tête de ticket repris du comptoir.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUI SE PERDRAIT SANS ELLE, ET QUI NE SE VERRAIT QU'À L'IMPRESSION.       │
│                                                                              │
│ L'adresse, le RCCM et le pied de page se réglaient par CAISSE. Les caisses  │
│ supprimées, les tickets d'un marchand qui les avait renseignés sortiraient  │
│ sans - sans message, sans erreur, et sans qu'il puisse savoir pourquoi.     │
│                                                                              │
│ Une base de test est VIDE : le corps d'un `RunPython` ne s'y exécute jamais │
│ et la suite reste verte quoi qu'il contienne. D'où le harnais.              │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from datetime import datetime, timedelta, timezone as tz

from apps.core.tests.migrations_harness import MigrationDataTestCase

TOT = datetime(2026, 1, 1, tzinfo=tz.utc)


class RepriseDesEntetesTests(MigrationDataTestCase):
    migrate_from = ('inventory', '0026_entete_de_ticket_du_depot')
    migrate_to = ('inventory', '0027_reprendre_les_entetes')
    # La migration qui retire la caisse (`sales.0029`) en dépend.
    defaire_les_dependants = True

    def preparer(self, apps):
        Organization = apps.get_model('organizations', 'Organization')
        Branch = apps.get_model('organizations', 'Branch')
        Warehouse = apps.get_model('inventory', 'Warehouse')
        Register = apps.get_model('sales', 'Register')

        org = Organization.objects.create(name='Boutique', slug='boutique')
        succursale = Branch.objects.create(
            organization=org, code='B-1', name='Siège', is_main=True)

        def depot(code, **champs):
            return Warehouse.objects.create(
                organization=org, code=code, name=code, **champs)

        def comptoir(code, entrepot, quand, **champs):
            reg = Register.objects.create(
                organization=org, branch=succursale, code=code, name=code,
                warehouse=entrepot, **champs)
            # `created_at` est `auto_now_add` : il se repose, il ne se passe pas.
            Register.objects.filter(pk=reg.pk).update(created_at=quand)
            return reg

        self.simple = depot('W-SIMPLE')
        comptoir('R-1', self.simple, TOT,
                 receipt_header='Av. du Marché 12', receipt_footer='Merci !')

        # Deux comptoirs qui DISENT AUTRE CHOSE : le plus ancien gagne, et la
        # migration doit le journaliser - le marchand relira ce qu'on a choisi.
        self.ambigu = depot('W-AMBIGU')
        comptoir('R-VIEUX', self.ambigu, TOT, receipt_header='Le premier')
        comptoir('R-JEUNE', self.ambigu, TOT + timedelta(days=30),
                 receipt_header='Le second')

        # Déjà renseigné à la main : on ne défait pas une reprise manuelle.
        self.deja = depot('W-DEJA', receipt_header='Posé à la main')
        comptoir('R-3', self.deja, TOT, receipt_header='Du comptoir')

        # Un comptoir RETIRÉ de la vente ne décide plus de rien.
        self.inactif = depot('W-INACTIF')
        comptoir('R-MORT', self.inactif, TOT, is_active=False,
                 receipt_header='Un comptoir fermé')

        # Rien à reprendre : le dépôt reste vide, l'organisation s'applique.
        self.vide = depot('W-VIDE')
        comptoir('R-4', self.vide, TOT)

    def _depot(self, instance):
        return self.apps_apres.get_model('inventory', 'Warehouse').objects.get(pk=instance.pk)

    def test_l_entete_et_le_pied_suivent(self):
        repris = self._depot(self.simple)
        self.assertEqual(repris.receipt_header, 'Av. du Marché 12')
        self.assertEqual(repris.receipt_footer, 'Merci !')

    def test_entre_deux_comptoirs_le_plus_ancien_gagne(self):
        # On ne FUSIONNE jamais deux en-têtes : ils ne s'additionnent pas.
        self.assertEqual(self._depot(self.ambigu).receipt_header, 'Le premier')

    def test_une_reprise_manuelle_n_est_pas_defaite(self):
        self.assertEqual(self._depot(self.deja).receipt_header, 'Posé à la main')

    def test_un_comptoir_retire_de_la_vente_ne_decide_de_rien(self):
        self.assertEqual(self._depot(self.inactif).receipt_header, '')

    def test_rien_a_reprendre_laisse_le_depot_vide(self):
        # Vide, c'est l'en-tête de l'ORGANISATION qui s'applique : lui poser
        # une chaîne vide n'est pas une perte, c'est l'état normal.
        self.assertEqual(self._depot(self.vide).receipt_header, '')
