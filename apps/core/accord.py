"""
L'accord d'un nom avec le nombre qui le précède, en un seul endroit.

« 1 retour », « 3 retours », jamais « retour(s) ». Le singulier vaut SOUS DEUX,
en valeur absolue : c'est la règle de `pluralizeUnit` du noyau (« 1,5 unité »),
et celle des deux écrans. Elle était écrite trois fois côté serveur (rapports,
pré-vol de déploiement, matériel du parrainage) : trois copies finissent par
ne plus accorder pareil.

Module sans dépendance : le parrainage, isolé, peut l'importer.
"""


def accord(nombre, singulier: str, pluriel: str) -> str:
    """Le mot accordé seul. `None` vaut zéro, donc le singulier."""
    return singulier if abs(nombre or 0) < 2 else pluriel


def compte(nombre, singulier: str, pluriel: str) -> str:
    """Le nombre et son mot accordé : « 1 retour », « 3 retours »."""
    return f"{nombre} {accord(nombre, singulier, pluriel)}"
