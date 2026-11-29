"""
Évalue tout de suite les paiements candidats, sans attendre le balayage.

    python manage.py evaluer_commissions                    # tout, par lots
    python manage.py evaluer_commissions --organization <id>
    python manage.py evaluer_commissions --dry-run          # compte, n'écrit rien

⚠ Module éteint, la commande refuse : elle écrirait des commissions qu'aucun
écran ne montre, sur une configuration qui n'a pas été mise en service.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.partners.evaluation import candidats, evaluer_paiement
from apps.partners.interrupteur import actif


class Command(BaseCommand):
    help = 'Évalue les paiements Mobile Money confirmés qui attendent leurs commissions.'

    def add_arguments(self, parser):
        parser.add_argument('--organization', help="Limite à un établissement (identifiant).")
        parser.add_argument('--dry-run', action='store_true', help="Compte sans rien écrire.")

    def handle(self, *args, **options):
        if not actif():
            raise CommandError('Le parrainage est éteint (PARTNERS_ENABLED=False) : rien à évaluer.')
        organisation = options.get('organization')
        if options['dry_run']:
            nombre = len(list(candidats(None, organization_id=organisation)))
            pluriel = 's' if nombre > 1 else ''
            self.stdout.write(f'{nombre} paiement{pluriel} à évaluer. Rien n’a été écrit.')
            return
        evalues = 0
        while True:
            lot = list(candidats(200, organization_id=organisation))
            if not lot:
                break
            avance = 0
            for paiement in lot:
                if evaluer_paiement(paiement.pk) is not None:
                    evalues += 1
                    avance += 1
            if not avance:
                break
        pluriel = 's' if evalues > 1 else ''
        self.stdout.write(self.style.SUCCESS(f'Évaluation terminée : {evalues} paiement{pluriel} évalué{pluriel}.'))
