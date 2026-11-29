"""
Aides des tests du parrainage.
"""
from django.test import override_settings

from apps.partners.branchement import brancher, debrancher


class AvecParrainage:
    """Allume le module le temps d'un cas, et le rend éteint ensuite.

    ⚠ Le débranchement n'est pas facultatif : un récepteur resté branché fuirait
    dans les tests suivants (qui croiraient le module éteint) et ferait passer
    ou casser des cas pour une raison qui n'est pas la leur.
    """

    def setUp(self):
        super().setUp()
        reglage = override_settings(PARTNERS_ENABLED=True)
        reglage.enable()
        self.addCleanup(reglage.disable)
        brancher()
        self.addCleanup(debrancher)
