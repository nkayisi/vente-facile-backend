"""
Le refus du module : une PHRASE et un CODE, que les deux clients lisent.

⚠ `{"detail": "…", "code": "…"}` et non une `ValidationError` : celle-ci rend
`{"detail": ["…"]}`, une liste que l'écran afficherait entre crochets ; et sans
`code`, un client ne peut pas réagir à un refus précis (« ce code est figé »)
sans comparer des phrases.
"""
from apps.core.exceptions import RefusAvecCorps


class Refus(RefusAvecCorps):
    status_code = 400
    default_detail = 'Action refusée.'
    default_code = 'refus_parrainage'

    def __init__(self, detail, code='refus_parrainage', *, statut=None, **extra):
        super().__init__(detail)
        self.payload = {'detail': str(detail), 'code': code, **extra}
        if statut is not None:
            self.status_code = statut
