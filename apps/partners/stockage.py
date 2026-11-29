"""
Le stockage PRIVÉ des pièces d'identité des partenaires.

┌──────────────────────────────────────────────────────────────────────────────┐
│ `/media/` EST PUBLIC : une pièce d'identité n'y va pas.                      │
│                                                                              │
│ Le stockage par défaut de la plateforme est servi tel quel (fichiers locaux  │
│ montés sous `/media/`, ou S3 sans signature d'URL). Une pièce scannée y      │
│ serait lisible par quiconque devine son chemin. Elle vit donc dans un        │
│ dossier qu'AUCUNE route ne sert, et seule l'administration la lit, par une   │
│ vue qui journalise chaque consultation. Ce stockage refuse même de fabriquer │
│ une adresse (`url`).                                                         │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Le dossier se lit À CHAQUE USAGE, et ce n'est pas un détail : Django évalue
un stockage « appelable » une seule fois, au chargement du modèle. Un dossier
figé là ignorerait `PARTNERS_PRIVATE_ROOT` changé ensuite, et les tests
écriraient dans le dossier du projet.

⚠ En production, `PARTNERS_PRIVATE_ROOT` doit vivre sur un volume persistant :
le dossier d'un conteneur disparaît à son remplacement.
"""
import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class StockagePrive(FileSystemStorage):
    @property
    def base_location(self):
        return str(getattr(settings, 'PARTNERS_PRIVATE_ROOT', settings.BASE_DIR / 'prive'))

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        raise NotImplementedError("Une pièce d'identité n'a pas d'adresse publique.")


def stockage_prive():
    """Une fonction et non une instance : la migration la nomme par son chemin."""
    return StockagePrive()
