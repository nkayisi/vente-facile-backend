"""
Le logo d'un établissement : normalisé à l'envoi, servi tel quel aux tickets.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN LOGO ENVOYÉ NE SORTAIT SUR AUCUN TICKET, ET RIEN NE LE DISAIT.           │
│                                                                              │
│ Chaque client le chargeait à sa façon, depuis son URL publique :             │
│ - le back-office le dessinait dans un `canvas`, ce qui exige les en-têtes    │
│   CORS de `/media/` - or le navigateur n'appelle plus jamais l'API en        │
│   direct, si bien que la production n'a aucune raison de les porter ;       │
│ - le terminal devinait le format par l'EXTENSION, n'acceptait que PNG et     │
│   JPEG, et ne réessayait jamais après un échec.                              │
│ Le logo de la plateforme, imprimé à la place, masquait les trois pannes.     │
│                                                                              │
│ Désormais le serveur fait les deux choses qu'aucun client ne sait faire à    │
│ coup sûr : il RÉÉCRIT l'image à l'envoi (PNG, 600 px au plus), et il la REND │
│ en dataURL par `GET /organizations/{id}/receipt-logo/`. Aucun client ne      │
│ touche plus au fichier.                                                      │
└──────────────────────────────────────────────────────────────────────────────┘
"""
import base64
import io
import logging
import uuid

from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework import serializers

logger = logging.getLogger(__name__)

#: Ce qu'on accepte à l'envoi. Au-delà, un fichier de photo d'appareil : on
#: n'imprime pas sur douze millimètres une image de plusieurs mégaoctets.
TAILLE_MAX_ENVOI = 5 * 1024 * 1024

#: Le plus grand côté, en pixels. Une tête de 80 mm chauffe 576 points : 600
#: suffit à la plus large, et garde la dataURL d'un ticket sous la centaine de Ko.
COTE_MAX = 600

#: Les formats lus à l'envoi. Tous sont réécrits en PNG.
#:
#: ⚠ `MPO` EST UN JPEG. Pillow nomme ainsi tout JPEG qui porte plusieurs images
#: (segment APP2 « MPF ») : c'est le cas de nombreuses photos prises au
#: téléphone. Le refuser renverrait « doit être une image JPEG » à qui vient
#: justement d'envoyer un `.jpg`, que le navigateur annonce `image/jpeg`.
FORMATS_ACCEPTES = frozenset({'PNG', 'JPEG', 'MPO', 'WEBP'})

MESSAGE_FORMAT = "Le logo doit être une image PNG, JPEG ou WEBP."
MESSAGE_TAILLE = "Le logo dépasse 5 Mo : choisissez une image plus légère."

#: Durée de vie de la dataURL en cache. Le nom du fichier change à chaque envoi,
#: donc une entrée périmée ne peut pas être servie pour un nouveau logo.
DUREE_CACHE = 24 * 60 * 60


def _png_reduit(image, fond_blanc=False):
    """
    L'image ramenée à `COTE_MAX` et réécrite en PNG. Rend (octets, l, h).

    `fond_blanc` pose la transparence sur du blanc : un ticket est TOUJOURS
    imprimé sur du blanc, et une transparence mal composée par un moteur de
    rendu sort en pavé d'encre sur une tête thermique.
    """
    image = ImageOps.exif_transpose(image)
    transparente = image.mode in ('RGBA', 'LA', 'PA') or (
        image.mode == 'P' and 'transparency' in image.info
    )
    image = image.convert('RGBA' if transparente else 'RGB')
    if transparente and fond_blanc:
        fond = Image.new('RGB', image.size, (255, 255, 255))
        fond.paste(image, mask=image.getchannel('A'))
        image = fond
    image.thumbnail((COTE_MAX, COTE_MAX), Image.LANCZOS)
    sortie = io.BytesIO()
    image.save(sortie, format='PNG', optimize=True)
    return sortie.getvalue(), image.width, image.height


def normaliser_logo(fichier):
    """
    Le fichier envoyé, réécrit en PNG d'au plus `COTE_MAX` pixels de côté.

    ⚠ LE NOM EST NEUF À CHAQUE ENVOI (`logo-<uuid>.png`) : c'est la clé de cache
    des deux clients. Un nom réutilisé ferait ressortir l'ancien logo sur le
    papier d'un client, sans que rien ne le signale.
    """
    if fichier is None:
        return None
    if (getattr(fichier, 'size', 0) or 0) > TAILLE_MAX_ENVOI:
        raise serializers.ValidationError(MESSAGE_TAILLE)
    try:
        fichier.seek(0)
        image = Image.open(fichier)
        format_lu = image.format
        image.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise serializers.ValidationError(MESSAGE_FORMAT)
    if format_lu not in FORMATS_ACCEPTES:
        raise serializers.ValidationError(MESSAGE_FORMAT)

    try:
        octets, _, _ = _png_reduit(image)
    except (OSError, ValueError, SyntaxError):
        # Une image lisible mais que la réécriture refuse (EXIF abîmé, mode
        # exotique) : un refus nommé, jamais un 500 qui ferait recommencer.
        raise serializers.ValidationError(MESSAGE_FORMAT)
    return ContentFile(octets, name=f'logo-{uuid.uuid4().hex}.png')


def logo_du_recu(organization):
    """
    Le logo prêt à imprimer : `{path, data_url, format, width, height}`.

    Sans logo, ou si le fichier est introuvable, `{'path': None}` : le ticket
    sort SANS logo. Il n'y a plus de logo de repli (décision du 2026-11-25).

    ⚠ L'image est relue par Pillow, même normalisée : un logo posé avant la
    normalisation (admin Django) peut être un JPEG de 4 000 pixels, ou un GIF.
    """
    nom = organization.logo.name if organization.logo else ''
    if not nom:
        return {'path': None}

    cle = f'vf:logo-recu:{nom}'
    deja = cache.get(cle)
    if deja is not None:
        return deja

    try:
        with default_storage.open(nom, 'rb') as flux:
            image = Image.open(io.BytesIO(flux.read()))
            image.load()
        octets, largeur, hauteur = _png_reduit(image, fond_blanc=True)
    except Exception:
        # Un fichier perdu ou abîmé ne doit jamais empêcher d'imprimer : le
        # ticket sortira sans logo. On le dit au journal, pas au comptoir.
        logger.warning("Logo illisible pour l'établissement %s : %s", organization.pk, nom)
        return {'path': None}

    resultat = {
        'path': nom,
        'data_url': 'data:image/png;base64,' + base64.b64encode(octets).decode('ascii'),
        'format': 'PNG',
        'width': largeur,
        'height': hauteur,
    }
    cache.set(cle, resultat, DUREE_CACHE)
    return resultat
