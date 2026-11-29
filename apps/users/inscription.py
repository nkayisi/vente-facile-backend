"""
Créer un compte ET son établissement, d'un seul tenant.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN ÉCHEC NE LAISSE PAS DE COMPTE ORPHELIN.                                   │
│                                                                              │
│ L'inscription créait l'utilisateur HORS de toute transaction, puis appelait  │
│ `OrganizationService.create_organization` (atomique, elle) : une devise      │
│ refusée, ou n'importe quelle erreur de la création, laissait un compte sans  │
│ établissement. Son adresse était alors prise, et le marchand qui            │
│ réessayait lisait « Un compte avec cet email existe déjà » pour une          │
│ inscription qu'il n'avait jamais vue réussir. Les deux écritures vivent      │
│ désormais dans la même transaction.                                          │
└──────────────────────────────────────────────────────────────────────────────┘

Deux appelants : le formulaire public (`RegisterWithOrganizationSerializer`) et
tout module qui inscrit un vendeur pour lui (avec un mot de passe provisoire à
changer, ``doit_changer=True``). Ni l'un ni l'autre ne nomme ce que porte
``extension`` : c'est le point d'accroche ``etablissement_cree`` qui le reçoit.
"""
from __future__ import annotations

from django.db import transaction

from .models import User

#: Les refus des champs de la boutique, partagés par les deux inscriptions (la
#: page publique et l'espace d'un partenaire ou d'un agent) : la même phrase,
#: quel que soit le formulaire.
TELEPHONE_REQUIS = {
    'required': 'Le numéro de téléphone est obligatoire.',
    'blank': 'Le numéro de téléphone est obligatoire.',
}
DEVISE_REQUISE = {
    'required': "Choisissez la devise de l'établissement.",
    'blank': "Choisissez la devise de l'établissement.",
}

def numeros_de_l_inscription(personnel: str, boutique: str = '') -> dict:
    """Le numéro du propriétaire et celui de sa boutique, depuis UN seul saisi.

    L'inscription ne demande plus qu'un numéro, avec les informations du
    propriétaire. Il est rangé sur son compte ET sert de téléphone de départ à
    la boutique. Un client antérieur envoie encore ``organization_phone`` : l'un
    remplace l'autre quand il manque, et deux numéros différents restent chacun
    à sa place. Aucun des deux : refus sur ``phone``, le champ que l'écran montre.
    """
    from rest_framework import serializers

    personnel, boutique = (personnel or '').strip(), (boutique or '').strip()
    if not (personnel or boutique):
        raise serializers.ValidationError({'phone': TELEPHONE_REQUIS['required']})
    return {'phone': personnel or boutique, 'organization_phone': boutique or personnel}


#: Seules ces formes de valeur voyagent dans ``extension`` : un champ inconnu est
#: un texte saisi, jamais un objet. Une valeur plus longue est tronquée, pour
#: qu'aucun envoi ne fasse porter n'importe quoi au point d'accroche.
TAILLE_MAX_EXTENSION = 200


def champs_hors_formulaire(initial_data, champs_declares) -> dict:
    """Les champs envoyés que le formulaire ne déclare pas, en texte borné.

    ⚠ Un champ DÉCLARÉ n'y entre jamais : le mot de passe et sa confirmation le
    sont, donc aucun récepteur ne les voit. C'est la seule raison pour laquelle
    on part des champs inconnus plutôt que d'une liste de champs permis.
    """
    if not hasattr(initial_data, 'items'):
        return {}
    extension = {}
    for cle, valeur in initial_data.items():
        if not isinstance(cle, str) or cle in champs_declares:
            continue
        if isinstance(valeur, (list, tuple)):
            valeur = valeur[-1] if valeur else ''
        if valeur is None or isinstance(valeur, bool):
            extension[cle] = valeur
        elif isinstance(valeur, (str, int, float)):
            extension[cle] = str(valeur)[:TAILLE_MAX_EXTENSION]
    return extension


@transaction.atomic
def creer_compte_et_etablissement(
    *,
    compte: dict,
    mot_de_passe: str,
    etablissement: dict,
    doit_changer: bool = False,
    extension: dict | None = None,
    source: str = 'registration',
) -> User:
    """Crée le compte et son établissement ; rend le compte.

    ``compte`` porte les champs du modèle ``User`` (email, prénom, nom,
    téléphone). ``etablissement`` porte ``name`` et ``business_type``, plus les
    champs de l'établissement (téléphone, devise, pays). ``doit_changer`` pose
    ``must_change_password`` : le titulaire changera ce mot de passe à sa
    première connexion, sur le web comme sur le terminal.
    """
    from apps.core.services import OrganizationService

    utilisateur = User.objects.create(**compte)
    utilisateur.set_password(mot_de_passe)
    if doit_changer:
        utilisateur.must_change_password = True
    utilisateur.save()

    donnees = dict(etablissement)
    nom = donnees.pop('name')
    type_activite = donnees.pop('business_type')
    OrganizationService.create_organization(
        user=utilisateur,
        name=nom,
        business_type=type_activite,
        extension=extension,
        source=source,
        **donnees,
    )
    return utilisateur
