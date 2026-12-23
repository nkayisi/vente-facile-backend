"""
Le comptage de caisse : l'attendu, l'enregistrement, l'inscription de l'écart.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUI REMPLACE LE Z, ET CE QUI N'EN EST PAS.                                │
│                                                                              │
│ Le Z fermait une session : il partait d'un fonds d'ouverture, n'additionnait │
│ que les règlements des ventes de CETTE session, et se tirait une fois par    │
│ jour, en cessant de vendre. Un comptage est un geste autonome et daté : il   │
│ n'ouvre ni ne ferme rien, il se fait quand on veut, et son attendu est le    │
│ solde du livre de caisse pour le périmètre compté.                           │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ CHACUN COMPTE CE QU'IL A FAIT ENTRER, DANS LES DÉPÔTS QU'IL SERT. L'attendu
  se lit sur les mouvements dont la personne est l'AUTEUR : deux vendeurs d'un
  même tiroir constatent donc deux écarts, chacun sur sa part, et c'est ce que
  la demande a arrêté. Le livre de caisse garde la vue d'ensemble du dépôt.

⚠ LES RÈGLES SONT LE MIROIR DE `@vente-facile/core` (`src/comptage.ts`), que
  les deux clients lisent pour fermer leur bouton. Un seuil ou une phrase
  écrits deux fois feraient constater deux écarts différents sur un tiroir.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import ErrorDetail, ValidationError

from apps.core.clock import maintenant
from apps.core.numbering import PREFIX_CASH_COUNT, allocate_daily_reference

from . import soldes
from .services import TransitionRefusee

#: Les montants d'un tiroir, comme partout ailleurs dans le livre de caisse.
ZERO = Decimal('0.00')
CENTIME = Decimal('0.01')

#: La phrase du Z, mot pour mot : le marchand lit déjà celle-là, et le
#: back-office branche son message de champ dessus.
NOTE_REQUISE = (
    "Une note explicative est obligatoire lorsque le comptage diffère du "
    "solde attendu."
)
AUCUN_COMPTAGE = "Comptez au moins une devise avant d'enregistrer."
MOTIF_REQUIS = "Expliquez l'écart : il entre en caisse et ne se devine pas."
DEJA_INSCRIT = "L'écart de ce comptage a déjà été inscrit en caisse."
AUCUN_ECART = "Ce comptage ne présente aucun écart à inscrire."


class NoteRequise(TransitionRefusee):
    """
    Écart constaté sans explication.

    ⚠ ELLE EST DISTINCTE DE `TransitionRefusee`, PARCE QUE LA RÉPONSE L'EST :
      la vue rend ``{'notes': …}`` et non ``{'detail': …}``, contrat du Z sur
      lequel le back-office branche le message SOUS son champ. Les confondre
      ferait disparaître l'erreur sous le formulaire, là où personne ne la lit.

    ⚠ SON CODE EST À ELLE : c'est lui que « Opérations à corriger » lit pour
      dire au marchand d'expliquer son écart. Un `transition_refused`
      générique ne dirait rien de ce qu'il faut faire.
    """

    def __init__(self, message=NOTE_REQUISE, code='note_requise'):
        super().__init__(message, code=code)


#: Un dépôt demandé qui n'est pas au périmètre d'action du compteur.
ENTREPOT_HORS_PERIMETRE = "Un de ces entrepôts n'est pas le vôtre."


def entrepots_du_comptage(membership, demandes):
    """
    Les dépôts sur lesquels un comptage va porter, ou un refus nommé.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ UN DÉPÔT HORS PÉRIMÈTRE LÈVE, IL N'EST JAMAIS ÉCARTÉ EN SILENCE.         │
    │                                                                          │
    │ Le noyau, lui, l'écarte (`entrepotsDuComptage`, `core/src/comptage.ts`), │
    │ et c'est juste CÔTÉ CLIENT : un identifiant resté dans l'état d'un écran │
    │ après un changement d'affectation ne doit pas casser la page. Ici,       │
    │ l'écarter ferait compter autre chose que ce que le compteur a demandé,   │
    │ sous son nom et sur un document qui porte un numéro définitif.           │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ LA VUE ET LE JOURNAL PASSENT PAR ICI, et c'est ce qui rend la parité
      structurelle : un comptage saisi au back-office et le même acte rejoué
      depuis un terminal portent le même périmètre. Recopier ce corps dans le
      gestionnaire le ferait diverger du jour où la règle d'affectation bouge.

    Rien de demandé : tous ses dépôts d'action ACTIFS. C'est le cas ordinaire,
    et celui d'un vendeur affecté à un seul dépôt, qui n'a rien à choisir.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LE PROPRIÉTAIRE COMPTE SUR TOUS LES DÉPÔTS ACTIFS DE L'ÉTABLISSEMENT.    │
    │                                                                          │
    │ `entrepots_actionnables` rend `None` pour lui : « aucune restriction »,  │
    │ jamais « aucun dépôt ». Rendu tel quel au calcul de l'attendu, où une    │
    │ liste vide signifie « hors dépôt », il faisait ignorer au propriétaire   │
    │ toutes ses ventes rattachées à un dépôt, donc proposer puis inscrire un  │
    │ écart faux. Il reçoit la liste EXPLICITE, celle que les deux clients lui │
    │ envoient et que le comptage fige.                                        │
    │                                                                          │
    │ Un mouvement sans dépôt (une opération d'établissement) n'entre dans     │
    │ aucun tiroir : pour le compter, on demande `warehouses: []`.             │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ LE DÉFAUT EXCLUT LES DÉPÔTS DÉSACTIVÉS, comme `actionnables` des clients
      (« affectés ET actifs ») : un dépôt fermé n'est plus un tiroir qu'on sert.
      Un dépôt DEMANDÉ explicitement reste honoré s'il est à soi, pour relire un
      passé.

    ⚠ UN DÉPÔT DEMANDÉ PAR LE PROPRIÉTAIRE DOIT ÊTRE DE L'ÉTABLISSEMENT : sans
      borne, un identifiant d'une autre organisation se retrouverait figé sur
      le comptage.
    """
    from apps.core.warehouse_scope import entrepots_actionnables
    from apps.inventory.models import Warehouse

    siens = entrepots_actionnables(membership)
    de_l_etablissement = Warehouse.objects.filter(
        organization_id=membership.organization_id
    )
    if demandes is None:
        actifs = de_l_etablissement.filter(is_active=True)
        if siens is not None:
            actifs = actifs.filter(id__in=siens)
        return list(actifs.order_by('created_at').values_list('id', flat=True))

    demandes = [str(d) for d in demandes]
    if siens is not None:
        autorises = {str(d) for d in siens}
    else:
        autorises = {
            str(i)
            for i in de_l_etablissement.filter(id__in=_uuids_lisibles(demandes))
            .values_list('id', flat=True)
        }
    hors = [d for d in demandes if d not in autorises]
    if hors:
        raise ValidationError({'warehouses': ErrorDetail(
            ENTREPOT_HORS_PERIMETRE, code='entrepot_hors_perimetre',
        )})
    return demandes


def _uuids_lisibles(valeurs):
    """Les valeurs qui sont des UUID : une autre sera refusée comme hors périmètre."""
    from uuid import UUID

    lisibles = []
    for valeur in valeurs:
        try:
            lisibles.append(UUID(str(valeur)))
        except ValueError:
            continue
    return lisibles


def q_especes() -> Q:
    """
    Les espèces, et rien d'autre.

    ⚠ `payment_method` ABSENT VAUT ESPÈCES, et ce n'est pas une tolérance :
      c'est la convention du tiroir depuis l'origine (la sortie d'une dépense
      payée en liquide n'a jamais porté de moyen). La lire comme « hors
      caisse » ferait sortir l'argent sans qu'aucun comptage ne le voie.
    """
    from apps.sales.models import PaymentMethod

    return Q(payment_method__isnull=True) | Q(
        payment_method__method_type=PaymentMethod.MethodType.CASH
    )


def mouvements_du_compteur(organization, auteur, entrepots):
    """
    Les mouvements qu'un comptage met en balance : les siens, en espèces.

    `entrepots` est une liste d'identifiants, EXPLICITE : c'est la vue qui
    résout le périmètre (un dépôt désigné, ou tous ceux du compteur), parce
    qu'elle seule connaît l'affectation du membre. Le service ne devine rien.

    ⚠ UNE LISTE VIDE NE VEUT PAS DIRE « TOUS », elle veut dire « hors dépôt ».
      Un membre sans affectation compte ses mouvements d'établissement ; la
      lire comme « tous » lui ferait compter l'argent de toute la boutique.
    """
    from .models import CashMovement

    qs = CashMovement.objects.filter(
        organization=organization,
        created_by=auteur,
        is_cancelled=False,
    ).filter(q_especes())
    if entrepots:
        return qs.filter(warehouse_id__in=list(entrepots))
    return qs.filter(warehouse__isnull=True)


def attendu(organization, auteur, entrepots) -> dict:
    """
    Ce que le tiroir de cette personne devrait contenir, PAR DEVISE.

    ``{devise: {'cash_in', 'cash_out', 'expected'}}``.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ LES ENTRÉES VIENNENT DES MOUVEMENTS, PLUS DES `Payment`.                │
    │                                                                          │
    │ L'attendu du Z lisait `Payment.tendered_amount` parce qu'il ne savait    │
    │ joindre que les ventes d'une session. Or `record_sale_payment_income`    │
    │ écrit déjà ce montant remis, dans la devise du BILLET : un seul passage  │
    │ suffit, et il est plus juste - il voit aussi les apports de fonds, les   │
    │ recouvrements de créances et tout ce qui entre physiquement au tiroir,   │
    │ que l'ancien attendu ignorait.                                           │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ IL N'Y A PLUS DE FONDS D'OUVERTURE. L'attendu est le solde des
      mouvements de l'auteur depuis TOUJOURS, pas depuis une ouverture. Un
      marchand qui avait un fonds en caisse le voit dans son journal comme un
      apport de fonds, ce qu'il est.
    """
    qs = mouvements_du_compteur(organization, auteur, entrepots)
    return {
        devise: {
            'cash_in': t['total_in'],
            'cash_out': t['total_out'],
            'expected': t['net'].quantize(CENTIME),
        }
        for devise, t in soldes.totaux_par_devise(qs).items()
    }


def _ecart(compte, attendu_devise):
    """
    `compte - attendu`, arrondi au centime.

    ⚠ LE ZÉRO NÉGATIF EST RAMENÉ À ZÉRO. `Decimal('-0.004').quantize` rend
      `-0.00`, qui s'écrit « -0,00 » : un tiroir JUSTE sortirait sur le papier
      du marchand avec un manquant de zéro. C'est le défaut « Sorties -0 $ »
      que le bilan de caisse a déjà corrigé, et le noyau le normalise au même
      endroit, pour que les deux surfaces ne disent pas deux choses.
    """
    ecart = (Decimal(compte) - Decimal(attendu_devise)).quantize(CENTIME)
    return ZERO if ecart == ZERO else ecart


@transaction.atomic
def enregistrer_comptage(
    organization, *, auteur, entrepots, comptes, notes='',
    reference=None, count_id=None,
):
    """
    Écrit un comptage : son attendu, ce qui a été compté, et l'écart.

    `comptes` est ``{devise: montant}`` ; une devise absente n'est PAS comptée.

    ⚠ UNE DEVISE NON COMPTÉE N'EST PAS UN REFUS, et c'est délibéré : un tiroir
      peut ne contenir que des francs un jour où personne n'a payé en dollars.
      Exiger les deux ferait saisir un zéro qui AFFIRME un tiroir vide alors
      qu'on ne l'a pas regardé. Ce qu'on refuse, c'est un comptage qui ne
      compte rien.

    ⚠ UNE LIGNE PAR DEVISE AYANT UN ATTENDU OU UN COMPTAGE, et seulement
      celles-là : une devise que l'organisation n'emploie plus depuis deux ans
      ne garde pas une ligne de zéros sur chaque comptage.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ `reference` ET `count_id` VIENNENT DU TERMINAL, ET LES DEUX COMPTENT.    │
    │                                                                          │
    │ Un comptage s'imprime AU COMPTOIR, souvent sans réseau, et le papier     │
    │ porte déjà son numéro : le remplacer ferait que le document du marchand  │
    │ ne désigne plus rien. Et l'identifiant est celui par lequel le terminal  │
    │ route sa fiche et adresse son `cash_count.adjust` : en fabriquer un      │
    │ neuf ferait répondre « Comptage introuvable » à l'inscription d'écart    │
    │ mise en file juste après, donc une quarantaine, pour le geste le plus    │
    │ ordinaire du comptoir hors ligne.                                        │
    └──────────────────────────────────────────────────────────────────────────┘
    """
    from .models import CashCount, CashCountCurrency

    attendus = attendu(organization, auteur, entrepots)
    saisis = {
        code: Decimal(montant)
        for code, montant in (comptes or {}).items()
        if montant is not None
    }
    if not saisis:
        raise TransitionRefusee(AUCUN_COMPTAGE, code='aucun_comptage')

    devises = sorted(set(attendus) | set(saisis))
    lignes = []
    for code in devises:
        prevu = attendus.get(code, {}).get('expected', ZERO)
        compte = saisis.get(code)
        lignes.append({
            'currency': code,
            'expected': prevu,
            'counted': compte,
            'difference': None if compte is None else _ecart(compte, prevu),
        })

    if any(l['difference'] not in (None, ZERO) for l in lignes) and not notes.strip():
        raise NoteRequise(NOTE_REQUISE)

    comptage = CashCount.objects.create(
        organization=organization,
        reference=reference or allocate_daily_reference(
            organization, PREFIX_CASH_COUNT, CashCount
        ),
        counted_at=maintenant(),
        counted_by=auteur,
        notes=notes.strip(),
        **({'id': count_id} if count_id else {}),
    )
    # Le M2M s'écrit APRÈS la ligne : une relation n'existe pas avant son objet.
    if entrepots:
        comptage.warehouses.set(list(entrepots))

    CashCountCurrency.objects.bulk_create([
        CashCountCurrency(organization=organization, count=comptage, **ligne)
        for ligne in lignes
    ])
    return comptage


@transaction.atomic
def inscrire_ecart(comptage, *, auteur, motif):
    """
    Aligne la caisse sur le comptage : un ajustement par devise en écart.

    ┌──────────────────────────────────────────────────────────────────────────┐
    │ C'EST UN SECOND GESTE, ET IL DOIT L'ÊTRE.                               │
    │                                                                          │
    │ Un comptage n'écrit rien en caisse : il constate. Inscrire l'écart fait  │
    │ bouger la trésorerie, donc le bilan, donc le bénéfice de personne mais   │
    │ le solde de tout le monde. L'aligner d'office sur un comptage fait à la  │
    │ légère réécrirait le livre sans que le marchand puisse s'y opposer.      │
    └──────────────────────────────────────────────────────────────────────────┘

    ⚠ LE SENS SUIT L'ÉCART : un MANQUANT sort de la caisse, un EXCÉDENT y
      entre. C'est ce qui fait rejoindre le livre et le tiroir ; l'inverse
      doublerait l'écart au lieu de l'éteindre.

    ⚠ IDEMPOTENT par `adjusted` : un renvoi de l'acte depuis le journal d'un
      terminal ne sort pas l'argent deux fois.
    """
    from .services import _movement

    if comptage.adjusted:
        raise TransitionRefusee(DEJA_INSCRIT, code='ecart_deja_inscrit')
    if not (motif or '').strip():
        raise TransitionRefusee(MOTIF_REQUIS, code='motif_requis')

    ecarts = [
        ligne for ligne in comptage.currencies.all()
        if ligne.difference not in (None, ZERO)
    ]
    if not ecarts:
        raise TransitionRefusee(AUCUN_ECART, code='aucun_ecart')

    # ⚠ UN SEUL DÉPÔT S'IMPUTE. Un écart constaté sur deux dépôts à la fois est
    #   factuellement indéterminé : on ne sait pas où l'argent a manqué. On le
    #   pose alors SANS dépôt, c'est-à-dire en opération d'établissement, et le
    #   gérant d'un seul dépôt ne le verra pas dans son livre - ce qui est
    #   exact, puisqu'il ne porte pas sur son seul dépôt.
    depots = list(comptage.warehouses.all())
    depot = depots[0] if len(depots) == 1 else None

    mouvements = []
    for ligne in ecarts:
        manquant = ligne.difference < ZERO
        mouvements.append(_movement(
            comptage.organization,
            direction='out' if manquant else 'in',
            movement_type='adjustment',
            amount=abs(ligne.difference),
            currency=ligne.currency,
            description=f"Écart de comptage {comptage.reference}",
            notes=motif.strip(),
            warehouse=depot,
            user=auteur,
        ))

    comptage.adjusted = True
    comptage.save(update_fields=['adjusted', 'updated_at'])
    return mouvements
