"""
Tirage des données vers un client hors ligne, par curseurs.

Ce que remplace ce module, et pourquoi.

`SyncPullService` découpait chaque table par `[:1000]` **sans `ORDER BY`**. Sur
PostgreSQL, l'ordre d'une requête non ordonnée n'est pas défini : au-delà de
mille lignes, la tranche était arbitraire, elle changeait d'un appel à l'autre,
et les lignes hors tranche n'étaient JAMAIS rattrapées puisque le point de
reprise avançait quand même. Une organisation de 1 200 produits en perdait 200,
définitivement, sans qu'aucun message ne le signale.

Trois principes ici :

1. **Le curseur est un couple `(updated_at, id)`**, pas un horodatage seul. Deux
   lignes écrites dans la même milliseconde seraient sinon soit sautées, soit
   renvoyées en boucle.
2. **`updated_at` ne recule jamais** (`auto_now`). Une ligne modifiée pendant un
   tirage se déplace donc vers la fin de l'ordre : elle sera revue, jamais
   sautée. La reprise est sûre à toute page.
3. **Le point de reprise n'avance que si la table est tirée en entier.** C'est au
   client d'en décider, d'où `has_more` : il conserve son curseur tant que le
   serveur annonce des pages restantes.

Réserve LEVÉE, mais à ne pas rouvrir : `queryset.update()` ne déclenche pas
`auto_now` et rend donc une écriture invisible au tirage, définitivement et sur
tous les terminaux. Cette réserve était écrite ici depuis le lot 2, et les NEUF
sites du dépôt l'ignoraient : les points de fidélité, le catalogue en lot, la
devise principale, les deux mixins d'écriture en masse et les règlements. Le
défaut a été relevé en base, pas déduit (704,13 points côté serveur, 372,65 sur
le terminal, même horodatage).

Toute écriture en masse passe désormais par
[`apps.core.bulk.bulk_update_rows`](../core/bulk.py), et
`apps/core/tests/test_bulk_write_visibility.py` refuse tout `update()` nu sur un
queryset, en lisant l'AST du dépôt. Une règle qu'il faut se rappeler à chaque
appel finit par être oubliée.
"""
import base64
import ipaddress
import json
from dataclasses import dataclass, field
from hashlib import blake2s
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from django.apps import apps
from django.conf import settings
from django.core.files.storage import default_storage
from django.db.models import FileField, Q
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.api_permissions import IsTenantMember, _get_membership
from apps.core.warehouse_scope import (
    LECTURE,
    TOUT,
    borner_visibilite,
    empreinte_perimetre,
    entrepots_lisibles,
    est_borne_par_auteur,
    filter_cash_movement_queryset,
    filter_stock_transfer_queryset,
)

# Plafond par page. Ce n'est plus une troncature : au-delà, `has_more` invite le
# client à redemander. Il n'y a plus de perte possible.
DEFAULT_PAGE_SIZE = 500
MAX_PAGE_SIZE = 2000


# --------------------------------------------------------------------- curseur


def encode_cursor(updated_at, row_id):
    """Curseur opaque. Opaque volontairement : sa forme doit pouvoir changer."""
    payload = {'t': updated_at.isoformat(), 'i': str(row_id)}
    raw = json.dumps(payload, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def decode_cursor(cursor):
    """Retourne `(datetime, id)` ou `None` si le curseur est absent/illisible."""
    if not cursor:
        return None
    try:
        padded = cursor + '=' * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode('utf-8'))
        return datetime.fromisoformat(payload['t']), payload['i']
    except Exception:
        # Un curseur corrompu repart du début plutôt que de faire échouer la
        # synchronisation : le pire cas est de retirer des lignes déjà connues,
        # et l'application cliente les écrase à l'identique.
        return None


#: Marqueur : toutes les colonnes concrètes du modèle.
ALL = ('*',)

#: Ne voyagent jamais. `organization` est implicite : le client n'en connaît
#: qu'une.
#:
#: Les colonnes de FICHIER, elles, voyagent - mais jamais leur contenu : c'est
#: leur URL publique qui descend, résolue par `_url_absolue`. Le commentaire
#: d'origine affirmait ici que « les fichiers ne se transportent pas dans une
#: charge JSON », ce qui était vrai des octets et faux de la référence, et
#: laissait croire qu'il n'y avait rien à résoudre.
NEVER_SENT = {'organization', 'password'}


def resolve_fields(model, declared):
    """
    Colonnes réellement lues.

    `ALL` plutôt qu'une liste écrite à la main : ~400 colonnes recopiées, c'est
    autant d'occasions de se tromper, et un champ ajouté au backend n'aurait
    jamais atteint le mobile sans qu'on y pense. Ce qui ne doit pas voyager est
    déclaré une fois, dans `NEVER_SENT`.
    """
    if declared != ALL:
        return tuple(declared)

    names = []
    for f in model._meta.concrete_fields:
        if f.name in NEVER_SENT:
            continue
        # Une clé étrangère voyage par son identifiant, jamais par son objet.
        names.append(f.attname)
    return tuple(names)


# -------------------------------------------------------------------- registre


@dataclass(frozen=True)
class PullTable:
    """Une table exposée au client, et la façon exacte de la lire."""

    name: str
    model: str
    #: Colonnes exposées, ou `ALL` pour toutes les colonnes concrètes.
    fields: tuple = ALL
    #: Comment borner à l'organisation : nom du champ, `'id'` pour
    #: l'organisation elle-même, `None` pour un référentiel global.
    org_field: str = 'organization'
    #: La table porte `is_deleted`/`deleted_at`, donc des pierres tombales.
    soft_delete: bool = False
    #: Chemin de l'entrepôt, pour borner au périmètre du membre. `''` si la
    #: table EST l'entrepôt.
    warehouse_path: str = None
    #: Les lignes SANS entrepôt restent visibles. Miroir de
    #: `warehouse_scope_include_null` du viewset correspondant : les ventes
    #: anciennes sans dépôt sont visibles au web, elles doivent l'être ici.
    warehouse_include_null: bool = False
    #: Champ de l'auteur, quand la visibilité de la table en dépend. Miroir de
    #: `author_scope_field` du viewset : un membre sans `sales.view_all` ne
    #: tire que ses propres lignes (voir `borne_par_auteur`).
    author_field: str = None
    #: Règle de périmètre nommée, pour les deux tables qui n'en ont pas de
    #: simple : `'transfer'` (source OU destination) et `'cash_movement'`
    #: (vente, dépense, ou session). Les deux corps vivent dans
    #: `apps.core.warehouse_scope`, partagés avec les vues.
    scope: str = None
    #: Enfants remplacés en bloc avec leur parent. Réservé aux tables sans
    #: suppression douce, dont aucune suppression ne se propagerait autrement.
    children: tuple = field(default_factory=tuple)
    #: Révision PROPRE à cette table, mêlée à son jeton de périmètre quand elle
    #: est non nulle.
    #:
    #: ┌────────────────────────────────────────────────────────────────────┐
    #: │ UN ENFANT AJOUTÉ NE DESCEND PAS POUR LES LIGNES DÉJÀ TIRÉES.       │
    #: │                                                                    │
    #: │ Les enfants voyagent DANS la page de leur parent. Un terminal en   │
    #: │ service a déjà tiré ses sessions de caisse : leur `updated_at` est │
    #: │ derrière son curseur, et leurs fonds par devise ne descendraient   │
    #: │ qu'à la prochaine écriture de chaque session - c'est-à-dire jamais │
    #: │ pour les sessions closes. Monter la révision change le jeton de    │
    #: │ CETTE table seule : le terminal l'efface et la retire en entier.   │
    #: │                                                                    │
    #: │ ⚠ Pas `SCOPE_RULE_VERSION`, qui ferait re-tirer TOUT le parc (les  │
    #: │ ventes comprises) pour un enfant ajouté à une petite table.        │
    #: └────────────────────────────────────────────────────────────────────┘
    revision: int = 0
    #: Capacité qu'un client doit DÉCLARER pour voir cette table au manifeste
    #: et à la sonde (`capacites=` en paramètre, ou dans le corps de la sonde).
    #:
    #: ┌────────────────────────────────────────────────────────────────────┐
    #: │ UNE TABLE INCONNUE FAIT ÉCHOUER LE TIRAGE D'UN TERMINAL ANCIEN.    │
    #: │                                                                    │
    #: │ Il insère les lignes d'une table qu'il n'a pas : « no such table », │
    #: │ en rouge, à chaque cycle. Une table nouvelle n'est donc listée     │
    #: │ qu'au client qui déclare la connaître ; les autres continuent comme │
    #: │ avant. La page elle-même reste servie à qui la demande.            │
    #: └────────────────────────────────────────────────────────────────────┘
    capacite: str = None

    def get_model(self):
        app_label, model_name = self.model.split('.')
        return apps.get_model(app_label, model_name)

    @property
    def est_bornee(self) -> bool:
        """Le périmètre de cette table dépend-il des affectations du membre ?

        C'est ce qui décide si son jeton de périmètre doit bouger quand un
        magasinier reçoit un second dépôt. Une table d'organisation - le
        catalogue, les clients - n'a pas à être re-tirée pour cela.
        """
        return self.warehouse_path is not None or self.scope is not None


@dataclass(frozen=True)
class PullChild:
    """Enfant tiré avec son parent et remplacé en bloc côté client."""

    #: Clé sous laquelle l'enfant s'imbrique dans le parent : `items`.
    name: str
    #: Nom de la table locale : `sale_items`. Distinct de `name`, qui n'est
    #: qu'une clé de charge utile ; les confondre engendrerait une table
    #: nommée « items », sans rapport avec ce qu'elle contient.
    table: str
    model: str
    parent_field: str
    fields: tuple = ALL

    def get_model(self):
        app_label, model_name = self.model.split('.')
        return apps.get_model(app_label, model_name)


# ------------------------------------------------------------------ conversion


def _coerce(value):
    """
    Rend une valeur transportable en JSON.

    Les décimales partent en CHAÎNE, jamais en flottant : un panier en francs
    congolais à sept chiffres perd ses unités en virgule flottante, et le client
    applique la même discipline de son côté.
    """
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, 'isoformat'):  # date
        return value.isoformat()
    return value


def _rows(queryset, fields):
    return [
        {key: _coerce(val) for key, val in row.items()}
        for row in queryset.values(*fields)
    ]


def _champs_fichier(model):
    """
    Les colonnes de ce modele qui portent un fichier.

    Memoise sur la classe : le registre est fige au demarrage, et resoudre la
    liste a chaque page couterait une introspection par ligne tiree.
    """
    cache = _CHAMPS_FICHIER_CACHE.get(model)
    if cache is None:
        cache = tuple(
            f.attname
            for f in model._meta.concrete_fields
            if isinstance(f, FileField)
        )
        _CHAMPS_FICHIER_CACHE[model] = cache
    return cache


_CHAMPS_FICHIER_CACHE = {}


def est_adresse_locale(base):
    """
    Vrai si `base` désigne la machine qui l'écrit (127.0.0.0/8, ::1, 0.0.0.0,
    `localhost`).

    Publique : `verifier_deploiement` la lit aussi, pour dire en production
    qu'une telle adresse ne joint ni un terminal ni Moko. ⚠ Toute la plage de
    bouclage compte (`127.0.1.1` est l'adresse par défaut d'un hôte Debian), pas
    seulement `127.0.0.1`.
    """
    try:
        hote = (urlsplit(base).hostname or '').lower()
    except ValueError:
        return False
    if hote == 'localhost' or hote.endswith('.localhost'):
        return True
    try:
        ip = ipaddress.ip_address(hote)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def origine_des_fichiers(request=None):
    """
    L'origine qui préfixe les fichiers servis localement (`/media/...`).

    +--------------------------------------------------------------------------+
    | `PUBLIC_BACKEND_URL` VALAIT `http://127.0.0.1:8000` EN DÉVELOPPEMENT.    |
    |                                                                          |
    | Sur un téléphone, 127.0.0.1 est le téléphone lui-même : aucune photo     |
    | d'article ne s'affichait, et rien ne le disait (le composant d'image     |
    | échoue en silence). Une adresse LOCALE n'est donc jamais retenue : on    |
    | prend à sa place l'origine de la requête, c'est-à-dire une adresse que   |
    | le terminal vient de joindre - et sans S3, `/media/` est servi par ce    |
    | même Django (`app/urls.py`).                                             |
    |                                                                          |
    | ⚠ Une adresse PUBLIQUE garde la priorité : c'est celle que Moko joint    |
    |   pour ses rappels, donc la production la porte déjà, et elle ne dépend  |
    |   pas d'un en-tête `Host` qu'un proxy pourrait réécrire.                 |
    +--------------------------------------------------------------------------+
    """
    base = (getattr(settings, 'PUBLIC_BACKEND_URL', '') or '').rstrip('/')
    if base and not est_adresse_locale(base):
        return base
    if request is not None:
        try:
            return request.build_absolute_uri('/').rstrip('/')
        except Exception:
            pass
    return base


def _url_absolue(nom, base=None):
    """
    L'URL publique d'un fichier range, depuis sa cle de stockage.

    +--------------------------------------------------------------------------+
    | LE TIRAGE ENVOYAIT UNE CLE DE STOCKAGE, PAS UNE URL.                     |
    |                                                                          |
    | `queryset.values()` rend la COLONNE BRUTE d'un `FileField` -             |
    | « products/abc.jpg » - sans jamais construire de `FieldFile`. Ni         |
    | `MEDIA_URL`, ni hote, ni signature : la valeur ne designe rien pour un   |
    | client. Le terminal la traitait pourtant comme une URL finie et la       |
    | passait telle quelle a son composant d'image, qui echouait en silence et |
    | retombait sur son icone de repli. Les photos d'articles n'ont donc       |
    | JAMAIS paru sur mobile, sans qu'aucune erreur ne le signale.             |
    |                                                                          |
    | La resolution appartient au SERVEUR, et a lui seul : c'est lui qui sait  |
    | si `django-storages` est actif (l'URL est alors absolue et porte le      |
    | domaine du seau) ou si les fichiers sont servis localement sous          |
    | `/media/` (l'URL est alors relative, et il faut la prefixer). Un client  |
    | qui devinerait ce prefixe se tromperait le jour d'une bascule vers S3.   |
    +--------------------------------------------------------------------------+
    """
    if not nom:
        return nom
    try:
        url = default_storage.url(nom)
    except Exception:
        # Un nom de fichier abime ne doit pas arreter le tirage de toute une
        # table, sur tous les terminaux a la fois. On rend la valeur telle
        # quelle : l'image manquera, la synchronisation passera.
        return nom
    if url.startswith(('http://', 'https://', '//')):
        return url
    if base is None:
        base = origine_des_fichiers()
    return f'{base}{url}' if base else url


def _resoudre_fichiers(rows, model, base=None):
    """Reecrit sur place les colonnes de fichier en URL publique."""
    champs = _champs_fichier(model)
    if not champs:
        return rows
    if base is None:
        base = origine_des_fichiers()
    for row in rows:
        for champ in champs:
            if champ in row:
                row[champ] = _url_absolue(row[champ], base)
    return rows




# --------------------------------------------------------------------- lecture


def _scope_to_org(queryset, table, organization):
    """Borne à l'organisation. Un référentiel global n'est pas borné."""
    if table.org_field is None:
        return queryset
    if table.org_field == 'id':
        return queryset.filter(id=organization.id)
    return queryset.filter(**{table.org_field: organization})


def borne_par_auteur(table, membership) -> bool:
    """
    Ce membre ne tire-t-il QUE ses propres lignes de cette table ?

    La règle est celle des vues (`est_borne_par_auteur`, en LECTURE) : un
    membre sans `sales.view_all` ne voit que son travail, la case « consulter
    tous les entrepôts » ouvre tous les auteurs. Le tirage portait sa propre
    copie de la règle, limitée aux ventes et aux devis : un caissier détenait
    sur son terminal les dépenses de ses collègues que le back-office lui
    refusait.
    """
    if not table.author_field or membership is None:
        return False
    return est_borne_par_auteur(membership, LECTURE)


def _scope_to_warehouses(queryset, table, membership):
    """
    Le périmètre de LECTURE d'un membre sur cette table, par les mêmes corps
    que les vues : entrepôt, puis auteur.

    Tous les chemins du tirage passent par ici - la page, les pierres tombales,
    la sonde `pull/changed/` et les décomptes du manifeste : une borne posée sur
    un seul d'entre eux ferait annoncer « rien de neuf » sur une table amputée.

    ⚠ « Aucun entrepôt assigné » rend `.none()`, comme toutes les vues : un
    membre mal configuré ne détient pas l'organisation dans un SQLite non
    chiffré.
    """
    if membership is None:
        return queryset

    # ┌──────────────────────────────────────────────────────────────────┐
    # │ LE TIRAGE LIT `TOUT`, PAS LE DÉFAUT.                             │
    # │                                                                  │
    # │ Le défaut d'une liste (un caissier ne voit que ses ventes, la    │
    # │ case « consulter tous » ne montre que ses entrepôts) est appliqué │
    # │ par le TERMINAL, sur sa base locale : c'est ce qui permet à ses   │
    # │ filtres d'élargir hors ligne. Le tirage descend donc tout ce que  │
    # │ le membre a le DROIT de lire, ni plus ni moins.                   │
    # └──────────────────────────────────────────────────────────────────┘
    if table.scope == 'transfer':
        return filter_stock_transfer_queryset(
            queryset, membership, nature=LECTURE, etendue=TOUT
        )
    if table.scope == 'cash_movement':
        return filter_cash_movement_queryset(
            queryset, membership, nature=LECTURE, etendue=TOUT
        )
    if table.warehouse_path is None and not table.author_field:
        return queryset

    if table.warehouse_path is None:
        champ_entrepot = None
    elif table.warehouse_path == '':
        # La table EST l'entrepôt : on borne sur son propre identifiant.
        champ_entrepot = 'id'
    else:
        champ_entrepot = table.warehouse_path
    return borner_visibilite(
        queryset,
        membership,
        nature=LECTURE,
        etendue=TOUT,
        warehouse_field=champ_entrepot,
        author_field=table.author_field,
        include_null_warehouse=table.warehouse_include_null,
    )


#: Révision de la RÈGLE de périmètre du tirage.
#:
#: À incrémenter dès que `_scope_to_warehouses` change ce qu'une table laisse
#: passer, même sans toucher à son `warehouse_path` : ajouter une tolérance
#: NULL, une branche de rôle, ou resserrer le cas « aucun entrepôt assigné »
#: modifie le périmètre sans modifier sa description. Sans ce numéro, le jeton
#: ne bougerait pas et les terminaux garderaient une base tirée sous l'ancienne
#: règle, définitivement.
SCOPE_RULE_VERSION = 2

#: Le jeton d'une table que rien ne borne. Constant par choix : y mêler le rôle
#: ou les entrepôts ferait re-tirer `products` et `customers` le jour où un
#: magasinier reçoit un second dépôt, pour un périmètre qui n'a pas bougé.
SCOPE_TOKEN_ORG = 'org'


def scope_token(table, membership):
    """
    L'empreinte du périmètre sous lequel CE membre lit CETTE table.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LE CURSEUR NE DIT PAS SOUS QUEL PÉRIMÈTRE IL A ÉTÉ OBTENU.              │
    │                                                                          │
    │ Et c'est une perte de données silencieuse. Le périmètre est appliqué     │
    │ AVANT le curseur (`read_page`) : quand il s'élargit - un magasinier      │
    │ reçoit un second dépôt, `assign_default_warehouse` rattache un membre -  │
    │ les lignes devenues éligibles portent un `updated_at` ANTÉRIEUR au point │
    │ de reprise. `_after_cursor` les écarte, et elles ne descendront JAMAIS.  │
    │                                                                          │
    │ Pire, la sonde `pull/changed/` applique exactement la même séquence :    │
    │ elle répond « rien de neuf », et le terminal affiche « Complet, à        │
    │ l'instant » sur une table amputée. La fraîcheur ment sans le savoir.     │
    │                                                                          │
    │ Le client range ce jeton à côté du curseur. À la moindre différence, il  │
    │ EFFACE la table et la retire en entier - voir la réserve sur             │
    │ l'effacement dans `sync/pull.ts`.                                        │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    # ⚠ LA BORNE D'AUTEUR SUFFIXE LE JETON, ELLE NE CHANGE PAS SA RÈGLE.
    #   Elle ne vaut que pour un membre borné : le gérant et le propriétaire
    #   gardent leur jeton, sans quoi tout le parc re-tirerait ses ventes et ses
    #   devis pour un périmètre qui n'a pas bougé. Un caissier, lui, voit son
    #   jeton changer UNE fois : son terminal efface les ventes des collègues
    #   qu'il détenait, et retire les siennes. Le jeton nomme l'AUTEUR : un
    #   terminal partagé qui change de caissier ne garde pas les ventes du
    #   précédent.
    #   C'est aussi pourquoi `SCOPE_RULE_VERSION` ne bouge pas.
    if borne_par_auteur(table, membership):
        base = _jeton_entrepot(table, membership)
        jeton = blake2s(
            f'{base}|auteur|{table.author_field}|{membership.user_id}'.encode('utf-8'),
            digest_size=8,
        ).hexdigest()
    else:
        jeton = _jeton_entrepot(table, membership)
    # ⚠ Une révision NULLE ne touche à rien : c'est ce qui garde le jeton de
    #   toutes les autres tables tel qu'il était.
    if table.revision:
        jeton = blake2s(
            f'{jeton}|revision|{table.revision}'.encode('utf-8'), digest_size=8,
        ).hexdigest()
    return jeton


def _jeton_entrepot(table, membership):
    """Le jeton du périmètre d'ENTREPÔT, tel qu'il était avant la borne d'auteur."""
    if not table.est_bornee or membership is None:
        return SCOPE_TOKEN_ORG

    # `None` (propriétaire : aucune restriction) et `[]` (aucun accès) sont deux
    # situations OPPOSÉES : les écrire pareil donnerait le même jeton, donc
    # aucune reprise, au moment exact où le périmètre bascule de l'un à l'autre.
    # ⚠ LE PÉRIMÈTRE DE LECTURE : la case « consulter tous les entrepôts »
    # fait passer `portee` à « tous », donc le jeton change de lui-même quand
    # le propriétaire la coche ou la décoche, et le terminal retire ses tables.
    ids = entrepots_lisibles(membership)
    portee = 'tous' if ids is None else ','.join(sorted(str(i) for i in ids))
    # ⚠ `None` est écrit EN DUR là où vivait `creator_field` : le retirer de la
    # chaîne aurait changé le jeton de TOUTES les tables bornées, donc fait
    # re-tirer tout le parc pour des règles inchangées. Les tables dont la
    # règle change le doivent à leur `revision`.
    brut = (
        f'{SCOPE_RULE_VERSION}|{membership.role}|{portee}'
        f'|{table.warehouse_path}|{table.warehouse_include_null}'
        f'|None|{table.scope}'
    )
    return blake2s(brut.encode('utf-8'), digest_size=8).hexdigest()


def _after_cursor(queryset, cursor, column='updated_at'):
    """Prédicat de reprise sur le couple `(colonne, id)`."""
    if cursor is None:
        return queryset
    moment, row_id = cursor
    return queryset.filter(
        Q(**{f'{column}__gt': moment})
        | Q(**{column: moment}, id__gt=row_id)
    )


def _attach_children(table, rows, base_fichiers=None):
    """
    Ajoute les enfants, en UNE requête par type d'enfant.

    Les lignes de vente et les règlements n'ont pas de suppression douce : aucune
    pierre tombale ne circule, donc une suppression ne se propagerait jamais.
    Plutôt que trois migrations sur des tables chaudes, on les tire imbriqués et
    le client remplace l'ensemble. La cohérence entre une vente et ses lignes
    devient structurelle, au lieu d'être espérée.
    """
    if not table.children or not rows:
        return

    parent_ids = [row['id'] for row in rows]
    by_id = {row['id']: row for row in rows}

    for child in table.children:
        model = child.get_model()
        grouped = {pid: [] for pid in parent_ids}
        queryset = model.objects.filter(**{f'{child.parent_field}__in': parent_ids})
        for item in _resoudre_fichiers(
            _rows(queryset, resolve_fields(model, child.fields)), model, base_fichiers
        ):
            parent = item.get(f'{child.parent_field}_id')
            if parent in grouped:
                grouped[parent].append(item)
        for pid, items in grouped.items():
            by_id[pid][child.name] = items


def read_page(table, organization, membership, cursor, limit, base_fichiers=None):
    """
    Une page de la table, plus le curseur de la suivante.

    L'ordre `(updated_at, id)` est imposé : sans lui, la pagination sur
    PostgreSQL rend des tranches arbitraires, ce qui était le défaut central de
    l'ancien tirage.
    """
    model = table.get_model()

    # `_base_manager` : le gestionnaire par défaut masque les lignes supprimées,
    # or le client a besoin de les connaître pour les retirer.
    queryset = _scope_to_org(model._base_manager.all(), table, organization)

    queryset = _scope_to_warehouses(queryset, table, membership)
    if table.soft_delete:
        queryset = queryset.filter(is_deleted=False)
    queryset = _after_cursor(queryset, cursor).order_by('updated_at', 'id')

    # `updated_at` et `id` composent le curseur : ils doivent être lus, même si
    # la table ne les expose pas au client. On les retire ensuite.
    fields = resolve_fields(model, table.fields)
    columns = tuple(dict.fromkeys(fields + ('id', 'updated_at')))

    # Une ligne de plus que la page : sa présence dit s'il en reste, sans
    # compter la table entière à chaque appel.
    page = list(queryset.values(*columns)[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]

    next_cursor = (
        encode_cursor(page[-1]['updated_at'], page[-1]['id']) if page else None
    )

    exposed = set(fields)
    rows = _resoudre_fichiers(
        [
            {key: _coerce(val) for key, val in row.items() if key in exposed}
            for row in page
        ],
        model,
        base_fichiers,
    )

    _attach_children(table, rows, base_fichiers)
    return rows, next_cursor, has_more


def read_tombstones(table, organization, membership, cursor, limit):
    """
    Identifiants supprimés depuis le curseur.

    Sa propre pagination, sur `deleted_at` : mélanger suppressions et écritures
    dans un seul curseur ferait sauter les unes ou les autres.
    """
    if not table.soft_delete:
        return [], None, False

    model = table.get_model()
    queryset = _scope_to_org(model._base_manager.all(), table, organization)
    # `deleted_at__isnull=False` n'est pas une précaution de style : le curseur
    # des suppressions EST cet horodatage, et `encode_cursor` appelle
    # `.isoformat()` dessus. Une ligne marquée supprimée sans date faisait donc
    # répondre 500 à `GET /sync/pull/`, ce qui bloque la synchronisation de
    # toute la table, sur tous les terminaux, jusqu'à correction manuelle.
    # `soft_delete()` pose toujours les deux champs ; le cas n'est atteignable
    # qu'en écrivant `is_deleted` autrement, par l'admin Django ou un
    # `queryset.update()`. C'est un défaut de données, mais il ne doit pas
    # pouvoir arrêter le tirage.
    queryset = queryset.filter(is_deleted=True, deleted_at__isnull=False)
    queryset = _scope_to_warehouses(queryset, table, membership)
    queryset = _after_cursor(queryset, cursor, column='deleted_at')
    queryset = queryset.order_by('deleted_at', 'id')

    page = list(queryset.values('id', 'deleted_at')[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]

    next_cursor = (
        encode_cursor(page[-1]['deleted_at'], page[-1]['id']) if page else None
    )
    return [str(row['id']) for row in page], next_cursor, has_more


# ------------------------------------------------------------ tables exposées

#: Enfants d'une vente. Sans suppression douce, aucune pierre tombale ne
#: circulerait : on les remplace en bloc avec leur parent.
SALE_CHILDREN = (
    PullChild(name='items', table='sale_items', model='sales.SaleItem',
              parent_field='sale'),
    PullChild(name='payments', table='payments', model='sales.Payment',
              parent_field='sale'),
)

#: Lignes d'un transfert et d'un ajustement. Comme les lignes de vente, elles
#: n'ont pas de suppression douce : elles sont tirées IMBRIQUÉES dans leur
#: parent et remplacées en bloc. Autrement, une ligne retirée d'un transfert
#: resterait à jamais en base locale, et le terminal afficherait un transfert
#: dont le contenu ne correspondrait plus à ce que le serveur expédie.
TRANSFER_CHILDREN = (
    PullChild(name='items', table='stock_transfer_items',
              model='inventory.StockTransferItem', parent_field='transfer'),
)

ADJUSTMENT_CHILDREN = (
    PullChild(name='items', table='stock_adjustment_items',
              model='inventory.StockAdjustmentItem', parent_field='adjustment'),
)

#: Feuille de comptage d'une session d'inventaire. Elle descend AVEC sa session
#: parce que c'est ce qui rend le comptage possible hors ligne : le magasinier
#: ouvre la session, et il a déjà toutes ses lignes, avec le stock théorique
#: figé au démarrage.
RETURN_CHILDREN = (
    PullChild(name='items', table='sale_return_items',
              model='sales.SaleReturnItem', parent_field='sale_return'),
)

QUOTATION_CHILDREN = (
    PullChild(name='items', table='quotation_items',
              model='sales.QuotationItem', parent_field='quotation'),
)

INVENTORY_CHILDREN = (
    PullChild(name='counts', table='inventory_counts',
              model='inventory.InventoryCount', parent_field='session'),
)

#: Lignes d'une réquisition. Elles descendent AVEC elle, comme les lignes de
#: vente : `RequisitionItem` n'a pas de suppression douce, donc une ligne
#: retirée resterait à jamais en base locale si elle descendait seule.
#: Le fonds de caisse PAR DEVISE d'une session (lot L13). Imbriqué dans sa
#: session : il n'est écrit qu'à l'ouverture et à la clôture, deux actes qui
#: sauvegardent aussi la session, donc son `updated_at` la fait redescendre.
#: Sans lui, le terminal ne pouvait ni proposer le fonds hérité d'une devise
#: secondaire, ni compter cette devise dans l'attendu de clôture.
SESSION_CHILDREN = (
    PullChild(name='currency_balances', table='register_session_currency_balances',
              model='sales.RegisterSessionCurrencyBalance', parent_field='session'),
)

REQUISITION_CHILDREN = (
    PullChild(name='items', table='requisition_items',
              model='purchases.RequisitionItem', parent_field='requisition'),
)

#: Ordre de tirage. Les référentiels d'abord : le point de vente s'ouvre dès que
#: l'organisation, les moyens de paiement, les produits et les stocks sont là,
#: le reste continue en arrière-plan.
PULL_TABLES = (
    # -- identité et paramètres, indispensables au premier écran
    PullTable('organizations', 'organizations.Organization', org_field='id', soft_delete=True),
    # `revision=1` (2026-12-09) : `expiry_warning_days` est une colonne neuve, et
    # l'ajouter ne déplace aucun `updated_at` : sans révision, un terminal déjà
    # synchronisé ne la recevrait jamais et garderait la fenêtre par défaut.
    PullTable('organization_settings', 'settings.OrganizationSettings', revision=1),
    PullTable('currencies', 'settings.Currency', org_field=None),
    PullTable('organization_currencies', 'settings.OrganizationCurrency'),
    # ⚠ COLONNES FIGÉES : un terminal ancien insère les colonnes du manifeste
    # sans les connaître. `consult_all_warehouses` y ferait échouer le tirage
    # de la table. Le périmètre s'applique au SERVEUR, le terminal n'en a pas
    # besoin en colonne : il le lit dans sa charge de réveil.
    #
    # ⚠ ET JAMAIS `organization_id` : `ALL` l'écarte (`NEVER_SENT`), donc AUCUN
    # terminal ne l'a dans son schéma. La première version figée le nommait, et
    # le tirage de `memberships` et `quotations` échouait sur tout terminal
    # (« table has no column named organization_id »).
    # `test_manifeste_colonnes` refuse une liste figée plus large que `ALL`.
    PullTable('memberships', 'organizations.OrganizationMembership',
              fields=('id', 'created_at', 'updated_at', 'user_id', 'role', 'is_active', 'invited_by_id', 'joined_at', 'extra_permissions')),

    # -- les gens
    #
    # Les utilisateurs sont bornés par leur APPARTENANCE : un compte peut
    # servir plusieurs établissements, et tirer la table entière en donnerait
    # la liste à n'importe quel caissier. `unique_together` sur
    # (user, organization) garantit qu'une jointure ne duplique aucune ligne,
    # ce dont la pagination dépend.
    #
    # Les COLONNES sont restreintes, et cela n'est pas cosmétique : ni mot de
    # passe, ni jeton, ni drapeau `is_superuser` ne doivent atteindre un
    # terminal, qui peut être volé et dont la base n'est pas chiffrée.
    PullTable('users', 'users.User', org_field='memberships__organization',
              fields=('id', 'updated_at', 'email', 'first_name', 'last_name',
                      'phone', 'is_active', 'date_joined')),

    # Les appareils enrôlés, pour que le marchand voie SON parc et puisse
    # reconnaître un terminal perdu. `token_hash` reste au serveur.
    PullTable('devices', 'users.Device',
              fields=('id', 'updated_at', 'user_id', 'name', 'platform',
                      'model', 'os_version', 'app_version', 'device_code',
                      'created_at', 'last_seen_at', 'expires_at',
                      'revoked_at')),

    # -- référentiels du catalogue
    # Suppression douce depuis le 2026-11-13 : sans pierre tombale, une unité
    # supprimée au back-office restait proposée au comptoir, pour toujours.
    PullTable('units', 'products.Unit', soft_delete=True),
    PullTable('categories', 'products.Category', soft_delete=True),
    PullTable('brands', 'products.Brand', soft_delete=True),
    # `revision=1` (2026-12-16, lot C5) : les deux colonnes d'en-tête de ticket
    # sont nées en `inventory/0026` et remplies par `0027`, qui NE TOUCHE PAS
    # `updated_at` - et c'est écrit dans son encadré. Sans révision, un dépôt que
    # le marchand n'a pas modifié depuis resterait derrière le curseur de chaque
    # terminal, qui imprimerait ses tickets sans en-tête. Une ligne par dépôt :
    # le re-tirage ne coûte rien.
    PullTable('warehouses', 'inventory.Warehouse', soft_delete=True, warehouse_path='',
              revision=1),
    PullTable('stock_locations', 'inventory.StockLocation', warehouse_path='warehouse_id'),
    PullTable('payment_methods', 'sales.PaymentMethod'),

    # -- ce qui fait vendre
    # `revision=1` (2026-11-25) : les photos descendaient préfixées d'une adresse
    # locale (`PUBLIC_BACKEND_URL` à 127.0.0.1), injoignable d'un téléphone. Les
    # lignes déjà tirées gardaient cette URL : la révision fait effacer puis
    # retirer CETTE table une fois, et les photos réapparaissent.
    PullTable('products', 'products.Product', soft_delete=True, revision=1),
    PullTable('product_variants', 'products.ProductVariant', soft_delete=True),
    PullTable('price_lists', 'products.PriceList'),
    PullTable('product_prices', 'products.ProductPrice'),
    PullTable('stocks', 'inventory.Stock', warehouse_path='warehouse_id'),
    # L'assortiment : où chaque article est DISPONIBLE, avec ou sans stock. Une
    # ligne par paire pour toute sa vie (retirer pose une pierre tombale,
    # rendre de nouveau disponible restaure la même ligne). `products` reste
    # tirée en entier : c'est ce qui permet de dire, hors ligne, « cet article
    # existe ailleurs ».
    PullTable('product_availabilities', 'inventory.ProductAvailability', soft_delete=True,
              warehouse_path='warehouse_id', capacite='assortiment'),
    PullTable('stock_batches', 'inventory.StockBatch', warehouse_path='warehouse_id'),

    # -- clients et fidélité
    PullTable('customers', 'contacts.Customer', soft_delete=True),
    PullTable('customer_balances', 'contacts.CustomerBalance'),
    PullTable('customer_transactions', 'contacts.CustomerTransaction'),
    PullTable('suppliers', 'contacts.Supplier', soft_delete=True),
    PullTable('loyalty_programs', 'settings.LoyaltyProgram'),
    PullTable('customer_loyalty', 'settings.CustomerLoyalty'),
    # ⚠ LE REGISTRE DE LA CAGNOTTE DESCEND, ET SON PREMIER TIRAGE PORTE TOUT
    #   L'HISTORIQUE. Volume du même ordre que `customer_transactions`, déjà
    #   tirée sans borne : une ligne par vente réglée. C'est le prix d'un
    #   onglet « Cagnotte » qui se lit au comptoir, sans réseau - la fiche d'un
    #   client ne peut pas exiger la 2G pour dire ce qu'il a gagné.
    #
    #   Table d'ORGANISATION : ni périmètre entrepôt, ni suppression douce, donc
    #   son jeton de périmètre est constant et un magasinier qui reçoit un
    #   second dépôt ne la re-tire pas.
    PullTable('loyalty_transactions', 'settings.LoyaltyTransaction'),

    # -- caisse et ventes
    PullTable('registers', 'sales.Register', soft_delete=True, warehouse_path='warehouse_id'),
    # `RegisterSessionViewSet` borne par `register__warehouse_id` : sans cette
    # ligne, tout terminal détenait les sessions de caisse de l'organisation.
    PullTable('register_sessions', 'sales.RegisterSession',
              warehouse_path='register__warehouse_id',
              children=SESSION_CHILDREN, revision=1),
    # ⚠ `warehouse_include_null` : `SaleViewSet` le porte, donc une vente
    # ancienne sans entrepôt est visible au back-office. Sans lui ici, elle
    # était introuvable sur le terminal qui l'avait peut-être encaissée.
    PullTable('sales', 'sales.Sale', soft_delete=True, warehouse_path='warehouse_id',
              warehouse_include_null=True, author_field='sold_by',
              children=SALE_CHILDREN),
    PullTable('stock_movements', 'inventory.StockMovement', warehouse_path='warehouse_id'),

    # -- retours et devis
    #
    # Ni l'un ni l'autre n'avait d'écran, nulle part : le terminal crée la
    # référence. Leurs lignes descendent IMBRIQUÉES, comme celles d'une vente -
    # elles n'ont pas de suppression douce.
    #
    # Un RETOUR n'a pas d'entrepôt à lui : il en hérite de sa vente d'origine.
    # Écrire `warehouse_id` ici lève un `FieldError`, donc un 500 sur le tirage
    # de la table, sur la sonde `pull/changed/` ET sur `pull/manifest/?counts=1`
    # - c'est-à-dire la PREMIÈRE synchronisation d'un terminal, bloquée net,
    # pour tout membre non-owner ayant un entrepôt assigné. Un `owner` sort du
    # périmètre avant le filtre : les tests qui n'ouvrent qu'une session de
    # propriétaire ne touchent jamais cette ligne.
    PullTable('sale_returns', 'sales.SaleReturn', soft_delete=True,
              warehouse_path='original_sale__warehouse_id',
              # Miroir de `SaleReturnViewSet`, qui tolère le NULL lui aussi.
              warehouse_include_null=True, author_field='created_by',
              children=RETURN_CHILDREN, revision=1),
    # Bornés par ENTREPÔT puis par AUTEUR, comme `QuotationViewSet`. Un devis
    # porte désormais son entrepôt : sans lui, « Voir tout » ne pouvait pas le
    # borner aux entrepôts du membre, et un gérant lisait les devis de toute
    # l'organisation. ⚠ Colonnes FIGÉES : `warehouse_id` n'est pas exposé (un
    # terminal ancien échouerait à l'insérer) ; il borne au serveur.
    PullTable('quotations', 'sales.Quotation', soft_delete=True,
              fields=('id', 'created_at', 'updated_at', 'is_deleted', 'deleted_at', 'reference', 'customer_id', 'status', 'subtotal', 'tax_amount', 'discount_amount', 'total', 'valid_until', 'notes', 'terms', 'created_by_id', 'converted_sale_id'),
              warehouse_path='warehouse_id', warehouse_include_null=True,
              author_field='created_by', children=QUOTATION_CHILDREN, revision=1),

    # -- opérations de stock
    #
    # Un TRANSFERT n'est PAS borné par `warehouse_path` : il relie deux
    # entrepôts, et le borner sur l'un des deux cacherait au magasinier de
    # destination les transferts qu'on lui expédie - c'est-à-dire précisément
    # ceux qu'il doit réceptionner. Le périmètre est celui de l'organisation.
    # ⚠ Le OU, jamais une borne sur l'un des deux dépôts : c'est la règle
    # écrite ci-dessus. Mais « ne pas borner du tout » n'en était pas la
    # traduction - le terminal détenait les transferts de toute
    # l'organisation, là où `StockTransferViewSet` borne en OU.
    PullTable('stock_transfers', 'inventory.StockTransfer', soft_delete=True,
              scope='transfer', children=TRANSFER_CHILDREN),
    # Réquisitions (T12). Bornées par l'entrepôt POUR lequel on demande : un
    # magasinier ne voit pas ce qui manque dans un dépôt qui ne lui est pas
    # confié. Elles descendent parce qu'une réquisition se saisit au fond d'un
    # dépôt, et qu'approuvée par le gérant elle doit revenir au demandeur.
    PullTable('requisitions', 'purchases.Requisition', soft_delete=True,
              warehouse_path='warehouse_id', children=REQUISITION_CHILDREN),
    PullTable('stock_adjustments', 'inventory.StockAdjustment', soft_delete=True,
              warehouse_path='warehouse_id', children=ADJUSTMENT_CHILDREN),
    PullTable('inventory_sessions', 'inventory.InventorySession', soft_delete=True,
              warehouse_path='warehouse_id', children=INVENTORY_CHILDREN),

    # -- livre de caisse
    PullTable('income_categories', 'cashbook.IncomeCategory'),
    # Révision 1 : la nature des catégories (cashbook/0013). Un `AddField` avec
    # défaut ne touche pas `updated_at` : sans révision, les terminaux garderaient
    # leurs lignes sans nature ni proposition jusqu'à la prochaine écriture.
    PullTable('expense_categories', 'cashbook.ExpenseCategory', revision=1),
    # Bornées par entrepôt PUIS par auteur (la permission `sales.view_all`),
    # comme `ExpenseViewSet` et `CashMovementViewSet`. Révision 1 : la règle
    # d'auteur suivait le RÔLE, elle suit désormais la permission et la case.
    PullTable('expenses', 'cashbook.Expense',
              warehouse_path='warehouse_id', author_field='created_by', revision=1),
    # Révision 2 (2026-12-16, lot C5) : la colonne `warehouse` née en C1 décide
    # désormais du filtre par dépôt du terminal, et la révision 1 est
    # antérieure à son remplissage. Sans ce second re-tirage, un gérant perdrait
    # de son livre de caisse LOCAL tout mouvement qui ne tenait son dépôt que
    # de sa session - le serveur, lui, les garde (l'union de C1). Un écart
    # silencieux entre deux surfaces, sur de l'argent, vaut un re-tirage.
    PullTable('cash_movements', 'cashbook.CashMovement', scope='cash_movement',
              revision=2),
)

PULL_TABLES_BY_NAME = {table.name: table for table in PULL_TABLES}


def capacites_du_client(request) -> set:
    """
    Les capacités que le client DÉCLARE : `?capacites=a,b`, ou `capacites` dans
    le corps (liste ou chaîne). Une valeur illisible vaut « aucune ».
    """
    brut = request.query_params.get('capacites')
    if brut is None and isinstance(getattr(request, 'data', None), dict):
        brut = request.data.get('capacites')
    if isinstance(brut, str):
        brut = brut.split(',')
    if not isinstance(brut, (list, tuple)):
        return set()
    return {str(c).strip() for c in brut if str(c).strip()}


def tables_du_client(request):
    """Les tables que CE client sait recevoir : celles sans capacité, plus les siennes."""
    capacites = capacites_du_client(request)
    return [t for t in PULL_TABLES if t.capacite is None or t.capacite in capacites]


def describe_table(table, row_count=None):
    """
    Forme d'une table au manifeste.

    Extraite de la vue parce que `dump_pull_manifest` la rend aussi : le schéma
    local du terminal est engendré depuis ce manifeste, et deux descriptions
    auraient fini par décrire deux schémas.
    """
    return {
        'name': table.name,
        'has_tombstones': table.soft_delete,
        'row_count': row_count,
        'columns': describe_columns(table.get_model(), table.fields),
        'children': [
            {
                'name': c.name,
                'table': c.table,
                'parent_field': f'{c.parent_field}_id',
                'columns': describe_columns(c.get_model(), c.fields),
            }
            for c in table.children
        ],
    }


# ------------------------------------------------- description pour le client

#: Type de chaque colonne, tel que le client doit la ranger.
#:
#: Une décimale est du TEXTE, jamais un flottant : un panier en francs congolais
#: à sept chiffres perd ses unités en virgule flottante. La règle vaut des deux
#: côtés du réseau, et c'est ce tableau qui la fait respecter sans y penser.
FIELD_KINDS = {
    'DecimalField': 'decimal',
    'UUIDField': 'text',
    'CharField': 'text',
    'TextField': 'text',
    'SlugField': 'text',
    'EmailField': 'text',
    'URLField': 'text',
    'GenericIPAddressField': 'text',
    'FileField': 'text',
    'ImageField': 'text',
    'JSONField': 'json',
    'BooleanField': 'boolean',
    'IntegerField': 'integer',
    'PositiveIntegerField': 'integer',
    'PositiveSmallIntegerField': 'integer',
    'SmallIntegerField': 'integer',
    'BigIntegerField': 'integer',
    'FloatField': 'real',
    'DateTimeField': 'datetime',
    'DateField': 'date',
    'TimeField': 'text',
    'DurationField': 'text',
}


def describe_columns(model, declared):
    """
    Colonnes et types, pour que le client engendre son schéma au lieu de le
    recopier. Quatre cents colonnes écrites à la main, c'est autant d'occasions
    de se tromper, et un champ ajouté ici n'atteindrait jamais le mobile.
    """
    exposed = set(resolve_fields(model, declared))
    columns = []
    for f in model._meta.concrete_fields:
        if f.attname not in exposed:
            continue
        columns.append({
            'name': f.attname,
            'kind': FIELD_KINDS.get(type(f).__name__, 'text'),
            'null': bool(f.null),
            'pk': bool(f.primary_key),
        })
    return columns


# ------------------------------------------------------------------------ vue

#: Version du contrat de tirage. Le client la compare à la sienne et refuse de
#: continuer si le serveur a pris de l'avance : mieux vaut demander une mise à
#: jour que d'écrire des colonnes qu'on ne sait pas lire.
PULL_SCHEMA_VERSION = 1


class SyncPullView(APIView):
    """
    `GET /api/v1/sync/pull/?table=&cursor=&deleted_cursor=&limit=`

    Une table, une page. Le client reboucle tant que `has_more` est vrai, et ne
    déplace son point de reprise qu'une fois la table tirée en entier.

    Volontairement exempté du contrôle d'abonnement : un marchand dont
    l'abonnement a expiré doit pouvoir consulter ses données. C'est l'écriture
    qui se ferme, pas la lecture.
    """

    permission_classes = [IsAuthenticated, IsTenantMember]

    @extend_schema(
        summary="Tirer une page d'une table",
        parameters=[
            OpenApiParameter('table', str, description="Nom de la table à tirer."),
            OpenApiParameter('cursor', str, description="Curseur opaque de la page précédente."),
            OpenApiParameter('deleted_cursor', str, description="Curseur des suppressions."),
            OpenApiParameter('limit', int, description=f"Défaut {DEFAULT_PAGE_SIZE}, plafond {MAX_PAGE_SIZE}."),
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        name = request.query_params.get('table')
        table = PULL_TABLES_BY_NAME.get(name)
        if table is None:
            return Response(
                {
                    'detail': f"Table inconnue : {name}",
                    'code': 'unknown_table',
                    'available': sorted(PULL_TABLES_BY_NAME),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            limit = int(request.query_params.get('limit', DEFAULT_PAGE_SIZE))
        except (TypeError, ValueError):
            limit = DEFAULT_PAGE_SIZE
        limit = max(1, min(limit, MAX_PAGE_SIZE))

        membership = _get_membership(request)
        organization = membership.organization

        rows, next_cursor, has_more = read_page(
            table,
            organization,
            membership,
            decode_cursor(request.query_params.get('cursor')),
            limit,
            base_fichiers=origine_des_fichiers(request),
        )
        deleted_ids, next_deleted, deleted_more = read_tombstones(
            table,
            organization,
            membership,
            decode_cursor(request.query_params.get('deleted_cursor')),
            limit,
        )

        return Response({
            'table': table.name,
            'rows': rows,
            'deleted_ids': deleted_ids,
            # Rendus tels quels quand il n'y a plus rien : le client conserve
            # ainsi sa position au lieu de repartir du début au tirage suivant.
            'next_cursor': next_cursor or request.query_params.get('cursor'),
            'next_deleted_cursor': next_deleted or request.query_params.get('deleted_cursor'),
            'has_more': has_more or deleted_more,
            'server_time': timezone.now().isoformat(),
            'schema_version': PULL_SCHEMA_VERSION,
        })


class SyncChangedTablesView(APIView):
    """
    `POST /api/v1/sync/pull/changed/`

    Quelles tables ont du neuf depuis les curseurs du client.

    Corps attendu : ``{"cursors": {"products": "<curseur>", ...}}``. Une table
    absente du dictionnaire, ou dont le curseur est nul, est réputée jamais
    tirée, donc modifiée.

    Réponse : ``{"changed": ["stocks", "sales"], "tables": 31}``.

    **Pourquoi cet endpoint existe.** Le tirage complet parcourait les trente
    et une tables du manifeste, une requête HTTP séquentielle chacune, MÊME
    QUAND RIEN N'AVAIT CHANGÉ. Observé en journal : vingt et une réponses
    consécutives de 250 à 300 octets, c'est-à-dire « rien de neuf » répété
    vingt et une fois. Sur un réseau mobile congolais à 300 ms de latence, cela
    fait une dizaine de secondes d'attente pour zéro donnée. Une sonde unique
    ramène ce cas à UN aller-retour.

    **Pourquoi un POST, et pourquoi la comparaison est faite ici.** Le curseur
    est opaque par choix (voir `encode_cursor`) : sa forme doit pouvoir
    changer. Laisser le client comparer des horodatages l'obligerait à le
    décoder, et exposerait la décision à la dérive d'horloge du terminal, qui
    n'est pas garantie sur un téléphone d'occasion. Le serveur compare, avec sa
    propre horloge et le curseur qu'il a lui-même émis. Trente et un curseurs
    ne tiennent pas dans une chaîne de requête, d'où le corps.

    Le coût est une sonde d'existence par table, servie par l'index
    ``(organization, updated_at, id)`` déjà posé pour la pagination.
    """

    permission_classes = [IsAuthenticated, IsTenantMember]

    @extend_schema(
        summary="Tables ayant du neuf depuis les curseurs du client",
        request=OpenApiTypes.OBJECT,
        responses={200: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        cursors = request.data.get('cursors') or {}
        deleted_cursors = request.data.get('deleted_cursors') or {}
        if not isinstance(cursors, dict) or not isinstance(deleted_cursors, dict):
            return Response(
                {
                    'detail': "`cursors` et `deleted_cursors` doivent être des objets.",
                    'code': 'invalid_cursors',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        membership = _get_membership(request)
        organization = membership.organization

        tables = tables_du_client(request)
        changed = [
            table.name for table in tables
            if _table_has_changes(
                table, organization, membership,
                # La PRÉSENCE de la clé dit « j'ai déjà tiré cette table », sa
                # valeur dit jusqu'où. Les deux sont nécessaires : une table
                # vide se tire entièrement et rend un curseur nul. Confondre ce
                # nul avec « jamais tirée » ferait redemander toutes les tables
                # vides à chaque synchronisation, et sur une jeune organisation
                # elles sont la majorité : la sonde n'économiserait plus rien.
                connue=table.name in cursors,
                raw_cursor=cursors.get(table.name),
                raw_deleted_cursor=deleted_cursors.get(table.name),
            )
        ]

        return Response({
            'changed': changed,
            'tables': len(tables),
            'server_time': timezone.now().isoformat(),
            'schema_version': PULL_SCHEMA_VERSION,
            # ⚠ La sonde ne voit pas un PÉRIMÈTRE qui change : une table dont le
            #   périmètre s'élargit n'a « rien de neuf ». Cette empreinte dit au
            #   terminal de relire son manifeste (donc ses jetons) et ses droits,
            #   même sous le plancher de cinq minutes.
            'perimetre_version': empreinte_perimetre(membership),
        })


def _table_has_changes(
    table, organization, membership, *, connue, raw_cursor, raw_deleted_cursor,
) -> bool:
    """
    Une seule question, posée à l'index : reste-t-il quelque chose après ces
    curseurs ?

    Une table absente de ``cursors`` n'a jamais été tirée : elle est modifiée
    par définition. Un curseur illisible retombe sur le même cas, par le
    ``None`` de `decode_cursor`, et c'est le bon parti pris : rendre « rien de
    neuf » sur un curseur qu'on ne sait pas lire ferait manquer des données en
    silence, alors qu'un tirage de trop ne coûte que du temps.

    **Les deux curseurs sont distincts, et il faut les deux.** Les écritures
    avancent sur ``updated_at``, les suppressions sur ``deleted_at``, chacune
    à son rythme : `read_page` et `read_tombstones` les paginent séparément
    pour cette raison. Sonder les pierres tombales avec le curseur des
    écritures manquerait toutes celles situées entre les deux, dans le cas
    très ordinaire d'une table beaucoup écrite et peu supprimée. La ligne
    supprimée resterait alors visible sur le terminal, indéfiniment.
    """
    if not connue:
        return True

    # Un curseur nul sur une table déjà tirée signifie « elle était vide ».
    # `_after_cursor(qs, None)` ne filtre alors rien, et la sonde répond donc
    # « du neuf » dès qu'une première ligne apparaît. C'est exactement voulu.
    cursor = decode_cursor(raw_cursor)

    model = table.get_model()

    ecritures = _scope_to_org(model._base_manager.all(), table, organization)
    ecritures = _scope_to_warehouses(ecritures, table, membership)
    if table.soft_delete:
        ecritures = ecritures.filter(is_deleted=False)
    if _after_cursor(ecritures, cursor).exists():
        return True

    if not table.soft_delete:
        return False

    # Nul : aucune suppression encore reçue, toute pierre tombale est nouvelle.
    deleted_cursor = decode_cursor(raw_deleted_cursor)

    tombes = _scope_to_org(model._base_manager.all(), table, organization)
    tombes = _scope_to_warehouses(tombes, table, membership)
    # Même filtre que `read_tombstones`. Sans lui, la sonde annoncerait « du
    # neuf » pour une pierre tombale sans date, que le tirage ne rendra jamais :
    # le client repartirait en boucle sur une table qui ne bouge plus.
    tombes = tombes.filter(is_deleted=True, deleted_at__isnull=False)
    return _after_cursor(tombes, deleted_cursor, column='deleted_at').exists()


class SyncManifestView(APIView):
    """
    `GET /api/v1/sync/pull/manifest/`

    Ordre de tirage et forme de chaque table. Le client ne code pas cette liste
    en dur : ajouter une table au serveur suffit à la faire descendre, sans
    republier l'application.
    """

    permission_classes = [IsAuthenticated, IsTenantMember]

    @extend_schema(
        summary="Tables à tirer, dans l'ordre",
        parameters=[
            OpenApiParameter(
                'counts', bool,
                description="Ajoute le nombre de lignes par table, pour afficher une "
                            "progression chiffrée pendant la première synchronisation.",
            ),
            OpenApiParameter(
                'capacites', str,
                description="Capacités du client, séparées par des virgules "
                            "(`assortiment`) : une table qui en exige une n'est listée "
                            "qu'au client qui la déclare.",
            ),
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        # Les décomptes coûtent 31 requêtes : on ne les rend que sur demande,
        # c'est-à-dire au début d'une synchronisation complète. Sans eux,
        # l'écran d'attente ne saurait afficher qu'une roue, et une roue ne dit
        # pas si l'on en a pour dix secondes ou pour dix minutes.
        with_counts = request.query_params.get('counts') in ('1', 'true', 'yes')
        # Le jeton de périmètre dépend du MEMBRE : il ne peut pas vivre dans
        # `describe_table`, que `dump_pull_manifest` rend aussi, sans session.
        membership = _get_membership(request)
        tables = tables_du_client(request)
        counts = {}
        if with_counts:
            organization = membership.organization
            for t in tables:
                model = t.get_model()
                queryset = _scope_to_org(model._base_manager.all(), t, organization)
                queryset = _scope_to_warehouses(queryset, t, membership)
                if t.soft_delete:
                    queryset = queryset.filter(is_deleted=False)
                counts[t.name] = queryset.count()

        return Response({
            'schema_version': PULL_SCHEMA_VERSION,
            'default_page_size': DEFAULT_PAGE_SIZE,
            'tables': [
                # `scope_token` porte le PÉRIMÈTRE, `schema_version` la FORME du
                # contrat. Les confondre ferait re-tirer tout le parc au moindre
                # ajout de colonne, et ne rattraperait pas un changement
                # d'affectation, qui ne touche aucune colonne.
                {**describe_table(t, counts.get(t.name)),
                 'scope_token': scope_token(t, membership)}
                for t in tables
            ],
        })
