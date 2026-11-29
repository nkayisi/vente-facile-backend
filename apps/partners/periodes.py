"""
Les périodes des tableaux de bord du parrainage : leurs bornes, leurs seaux, la
période précédente à laquelle on les compare.

┌──────────────────────────────────────────────────────────────────────────────┐
│ BIBLIOTHÈQUE STANDARD SEULE, ET LE JOUR EST DONNÉ.                           │
│                                                                              │
│ Ce module ne lit ni l'horloge, ni la base, ni Django : l'appelant lui passe  │
│ « aujourd'hui » (le jour de Kinshasa, `timezone.localdate()`). C'est ce qui  │
│ permet de l'éprouver sur un 31 mars, un 1er mars ou un 29 février choisis.   │
│ `test_isolation` le tient.                                                   │
└──────────────────────────────────────────────────────────────────────────────┘

Trois périodes GLISSANTES, toutes finissant aujourd'hui (compris) :

| Clé   | Étendue                               | Seau                        |
| ----- | ------------------------------------- | --------------------------- |
| `30j` | les 30 derniers jours                 | le jour (30 seaux)          |
| `3m`  | les 91 derniers jours                 | la semaine de 7 jours (13)  |
| `12m` | les 12 mois calendaires, le dernier en cours | le mois (12)          |

La période précédente a la MÊME LONGUEUR EN JOURS et finit la veille du début :
c'est la seule comparaison qui ne dépende pas du quantième. Pour `12m`, le mois
en cours est partiel : la période précédente compte autant de jours, elle ne
recule pas d'un an jour pour jour.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

CLES = ('30j', '3m', '12m')
DEFAUT = '30j'


@dataclass(frozen=True)
class Periode:
    cle: str
    debut: date
    fin: date
    grain: str
    #: Le premier jour de chaque seau, dans l'ordre.
    seaux: tuple[date, ...] = field(default_factory=tuple)
    debut_precedent: date = date.min
    fin_precedente: date = date.min

    @property
    def jours(self) -> int:
        return (self.fin - self.debut).days + 1

    def seau_de(self, jour: date) -> int | None:
        """L'indice du seau qui contient ce jour, ``None`` hors de la période."""
        if jour < self.debut or jour > self.fin:
            return None
        if self.grain == 'jour':
            return (jour - self.debut).days
        if self.grain == 'semaine':
            return (jour - self.debut).days // 7
        return (jour.year - self.debut.year) * 12 + jour.month - self.debut.month

    def dans_la_precedente(self, jour: date) -> bool:
        return self.debut_precedent <= jour <= self.fin_precedente

    def comme_dict(self) -> dict:
        return {
            'key': self.cle,
            'start': self.debut.isoformat(),
            'end': self.fin.isoformat(),
            'previous_start': self.debut_precedent.isoformat(),
            'previous_end': self.fin_precedente.isoformat(),
            'grain': self.grain,
            'days': self.jours,
        }


def lire_cle(brut: str | None) -> str | None:
    """La clé demandée, ou ``None`` si elle n'existe pas (l'appelant refuse)."""
    if brut in (None, ''):
        return DEFAUT
    return brut if brut in CLES else None


def _premier_du_mois(jour: date) -> date:
    return jour.replace(day=1)


def _mois_avant(jour: date, n: int) -> date:
    """Le premier du mois situé ``n`` mois avant celui de ``jour``."""
    rang = jour.year * 12 + (jour.month - 1) - n
    return date(rang // 12, rang % 12 + 1, 1)


def bornes(cle: str, aujourdhui: date) -> Periode:
    if cle == '30j':
        debut, grain = aujourdhui - timedelta(days=29), 'jour'
        seaux = tuple(debut + timedelta(days=i) for i in range(30))
    elif cle == '3m':
        debut, grain = aujourdhui - timedelta(days=90), 'semaine'
        seaux = tuple(debut + timedelta(days=7 * i) for i in range(13))
    elif cle == '12m':
        debut, grain = _mois_avant(aujourdhui, 11), 'mois'
        seaux = tuple(_mois_avant(aujourdhui, 11 - i) for i in range(12))
    else:
        raise ValueError(f'Période inconnue : {cle}')
    longueur = (aujourdhui - debut).days + 1
    fin_precedente = debut - timedelta(days=1)
    return Periode(
        cle=cle,
        debut=debut,
        fin=aujourdhui,
        grain=grain,
        seaux=seaux,
        debut_precedent=fin_precedente - timedelta(days=longueur - 1),
        fin_precedente=fin_precedente,
    )


def variation(actuel, precedent) -> float | None:
    """L'évolution en pour cent, à une décimale ; ``None`` si le précédent vaut zéro.

    ⚠ Un précédent nul n'est pas « +100 % » : rien ne se compare à rien. L'écran
    dit alors « nouveau » ou ne dit rien, jamais un pourcentage inventé.
    """
    actuel, precedent = Decimal(str(actuel or 0)), Decimal(str(precedent or 0))
    if precedent == 0:
        return None
    brut = (actuel - precedent) / abs(precedent) * 100
    return float(brut.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))


def taux(part, total) -> float | None:
    """Une part en pour cent, à une décimale ; ``None`` sans total."""
    if not total:
        return None
    brut = Decimal(part) / Decimal(total) * 100
    return float(brut.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))


def ecart_points(actuel: float | None, precedent: float | None) -> float | None:
    """L'écart entre deux TAUX, en points : un taux ne varie pas « de 20 % »."""
    if actuel is None or precedent is None:
        return None
    return float((Decimal(str(actuel)) - Decimal(str(precedent))).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))
