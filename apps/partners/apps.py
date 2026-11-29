from django.apps import AppConfig


class PartnersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.partners'
    label = 'partners'
    verbose_name = 'Parrainage'

    def ready(self):
        from . import checks  # noqa: F401 - enregistre les contrôles
        from .interrupteur import actif

        if actif():
            from .branchement import brancher

            brancher()
