"""
Le modèle du parrainage.

┌──────────────────────────────────────────────────────────────────────────────┐
│ L'ARGENT NE SE RATURE PAS.                                                   │
│                                                                              │
│ Aucune table d'argent n'a de suppression : une évaluation, une ligne de      │
│ commission, un versement ou un relevé clos ne disparaissent jamais. Une      │
│ erreur se CONTREPASSE (ligne négative dans le mois courant), un versement    │
│ s'ANNULE (trace gardée). Les mois clos ne changent jamais.                   │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ Les clés vers les modèles du reste de la plateforme portent
``related_name='+'`` : le parrainage lit l'établissement et le paiement, mais
ne leur ajoute aucun accesseur. Seuls les comptes (`User`) reçoivent
``partner_profile`` et ``field_agent_profile``, que la connexion lit.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import TimeStampedModel, UUIDModel

from .stockage import stockage_prive

TAUX = {'max_digits': 5, 'decimal_places': 2}
MONTANT = {'max_digits': 14, 'decimal_places': 2}


def _un_seul_creancier():
    return (
        Q(creditor_partner__isnull=False, creditor_agent__isnull=True)
        | Q(creditor_partner__isnull=True, creditor_agent__isnull=False)
    )


class PayoutDetails(models.Model):
    """Où verser ce qui est dû : Mobile Money ou compte bancaire."""

    class Method(models.TextChoices):
        MOBILE_MONEY = 'mobile_money', 'Mobile Money'
        BANK = 'bank', 'Virement bancaire'

    class Operator(models.TextChoices):
        # Les opérateurs que Moko sert (`MokoInitiateSerializer.MOKO_METHODS`).
        AIRTEL = 'airtel', 'Airtel Money'
        ORANGE = 'orange', 'Orange Money'
        MPESA = 'mpesa', 'M-Pesa'
        AFRICELL = 'africell', 'Afrimoney'

    payout_method = models.CharField(max_length=20, choices=Method.choices, blank=True)
    mm_number = models.CharField(max_length=20, blank=True)
    mm_operator = models.CharField(max_length=20, choices=Operator.choices, blank=True)
    bank_name = models.CharField(max_length=120, blank=True)
    bank_account = models.CharField(max_length=60, blank=True)
    account_holder = models.CharField(max_length=150, blank=True)

    class Meta:
        abstract = True


class Partner(UUIDModel, TimeStampedModel, PayoutDetails):
    """Un partenaire de terrain : une personne, un compte dédié, un contrat.

    Le nom, l'e-mail et le téléphone vivent sur le compte (`User`) : une seule
    source. Le contrat et le taux vivent dans `PartnerTerms`, jamais ici : un
    changement de taux n'efface pas l'ancien, il en ouvre un nouveau.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='partner_profile',
    )
    zone = models.CharField(max_length=200, blank=True)
    id_number = models.CharField('pièce ou RCCM', max_length=100, blank=True)
    id_document = models.FileField(
        upload_to='parrainage/pieces/', storage=stockage_prive, blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    #: Début de la fermeture en cours, ``None`` si le partenaire est ouvert.
    #: L'historique complet est dans `PartnerClosure` : c'est lui que lisent les
    #: règles, pour qu'un partenaire réactivé ne touche rien sur la période fermée.
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'partenaire'
        ordering = ['-created_at']

    def __str__(self):
        return self.user.full_name or self.user.email

    @property
    def is_open(self):
        return self.closed_at is None


class PartnerTerms(UUIDModel, TimeStampedModel):
    """Le taux et le contrat d'un partenaire, à partir de ``valid_from``.

    ⚠ JAMAIS ANTIDATÉ : un nouveau taux, ou une prolongation, vaut pour les
    paiements SUIVANTS. Antidater ferait recalculer des commissions déjà dues,
    voire versées.

    ``contract_end`` nul : un contrat à DURÉE INDÉTERMINÉE. Il ne finit pas, donc
    il ne passe jamais en lecture seule et chaque paiement y rapporte. Le début,
    lui, est toujours connu.
    """

    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='terms')
    valid_from = models.DateTimeField()
    rate = models.DecimalField(**TAUX)
    contract_start = models.DateField()
    contract_end = models.DateField(null=True, blank=True)
    reason = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )

    class Meta:
        ordering = ['partner', 'valid_from']
        constraints = [
            models.UniqueConstraint(fields=['partner', 'valid_from'], name='partners_terms_unique_debut'),
            models.CheckConstraint(
                condition=Q(rate__gt=0) & Q(rate__lte=100), name='partners_terms_taux_borne',
            ),
            models.CheckConstraint(
                condition=Q(contract_end__isnull=True) | Q(contract_end__gte=models.F('contract_start')),
                name='partners_terms_contrat_ordonne',
            ),
        ]


class PartnerClosure(UUIDModel, TimeStampedModel):
    """Une période où le partenaire était fermé (fraude, rupture).

    Pendant elle, aucune commission ; à sa fin (réactivation), rien n'est
    rattrapé.
    """

    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='closures')
    closed_at = models.DateTimeField()
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    close_reason = models.TextField()
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    reopen_reason = models.TextField(blank=True)

    class Meta:
        ordering = ['partner', 'closed_at']
        constraints = [
            models.UniqueConstraint(
                fields=['partner'], condition=Q(reopened_at__isnull=True),
                name='partners_fermeture_une_seule_ouverte',
            ),
            models.CheckConstraint(
                condition=Q(reopened_at__isnull=True) | Q(reopened_at__gt=models.F('closed_at')),
                name='partners_fermeture_ordonnee',
            ),
        ]


class FieldAgent(UUIDModel, TimeStampedModel, PayoutDetails):
    """Un agent de terrain, d'un partenaire ou de la plateforme (``partner`` nul).

    ⚠ ``partner`` NE CHANGE JAMAIS : un agent ne passe pas d'un partenaire à un
    autre. S'il change, on lui crée une nouvelle fiche et un nouveau code ; ses
    anciens établissements restent à l'ancien partenaire.
    """

    class Role(models.TextChoices):
        PARTNER = 'partner', 'Partenaire'
        ADMIN = 'admin', 'Administration'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='field_agent_profile',
    )
    partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='agents',
    )
    zone = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    #: Désactivation INDIVIDUELLE, définitive : sa part s'arrête, son partenaire
    #: garde tout. Distincte d'une fermeture du partenaire (`suspended_with_partner`).
    deactivated_at = models.DateTimeField(null=True, blank=True)
    deactivated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    deactivated_by_role = models.CharField(max_length=20, choices=Role.choices, blank=True)
    deactivation_reason = models.TextField(blank=True)
    #: Fermé PAR la fermeture de son partenaire ; rouvre avec lui.
    suspended_with_partner = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'agent de terrain'
        ordering = ['-created_at']

    def __str__(self):
        return self.user.full_name or self.user.email

    @property
    def is_direct(self):
        return self.partner_id is None

    @property
    def is_active(self):
        return self.deactivated_at is None and not self.suspended_with_partner


class AgentTerms(UUIDModel, TimeStampedModel):
    """Le taux d'un agent : une PART de la commission de son partenaire, ou un
    pourcentage du paiement pour un agent direct (avec ses dates de contrat)."""

    agent = models.ForeignKey(FieldAgent, on_delete=models.PROTECT, related_name='terms')
    valid_from = models.DateTimeField()
    rate = models.DecimalField(**TAUX)
    contract_start = models.DateField(null=True, blank=True)
    contract_end = models.DateField(null=True, blank=True)
    reason = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )

    class Meta:
        ordering = ['agent', 'valid_from']
        constraints = [
            models.UniqueConstraint(fields=['agent', 'valid_from'], name='partners_aterms_unique_debut'),
            models.CheckConstraint(
                condition=Q(rate__gt=0) & Q(rate__lte=100), name='partners_aterms_taux_borne',
            ),
            models.CheckConstraint(
                condition=(
                    Q(contract_start__isnull=True) | Q(contract_end__isnull=True)
                    | Q(contract_end__gte=models.F('contract_start'))
                ),
                name='partners_aterms_contrat_ordonne',
            ),
        ]


class ReferralCode(UUIDModel, TimeStampedModel):
    """Un code de parrainage. Jamais supprimé, donc jamais réattribué.

    Remplaçable tant qu'aucun établissement ne l'a employé (l'ancien est alors
    retiré, ``retired_at``) ; figé dès sa première utilisation (``first_used_at``).
    """

    code = models.CharField(max_length=12)
    key = models.CharField(max_length=12, unique=True)
    partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='codes',
    )
    agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='codes',
    )
    is_custom = models.BooleanField(default=False)
    first_used_at = models.DateTimeField(null=True, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'code de parrainage'
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(partner__isnull=False, agent__isnull=True)
                    | Q(partner__isnull=True, agent__isnull=False)
                ),
                name='partners_code_un_seul_titulaire',
            ),
            models.UniqueConstraint(
                fields=['partner'], condition=Q(retired_at__isnull=True, partner__isnull=False),
                name='partners_code_un_par_partenaire',
            ),
            models.UniqueConstraint(
                fields=['agent'], condition=Q(retired_at__isnull=True, agent__isnull=False),
                name='partners_code_un_par_agent',
            ),
            models.CheckConstraint(
                condition=~Q(first_used_at__isnull=False, retired_at__isnull=False),
                name='partners_code_utilise_jamais_retire',
            ),
            # ⚠ UN CODE S'ÉCRIT EN MAJUSCULES, SANS SÉPARATEUR, ET C'EST LA BASE QUI LE
            # DIT. `services.poser_code` le garantit déjà ; une écriture qui le
            # contournerait contournerait aussi l'unicité de la clé et le journal :
            # on la REFUSE plutôt que de la corriger en silence dans `save()`.
            models.CheckConstraint(
                condition=Q(code__regex=r'^[A-Z0-9]{4,12}$'),
                name='partners_code_majuscules',
            ),
            models.CheckConstraint(
                condition=Q(key__regex=r'^[A-Z0-9]{4,12}$'),
                name='partners_cle_majuscules',
            ),
        ]

    def __str__(self):
        return self.code


class Attribution(UUIDModel, TimeStampedModel):
    """Qui a amené un établissement, et depuis quand ses paiements comptent.

    Une PÉRIODE : une correction ferme la période (``valid_to``) et en ouvre une
    nouvelle ; une seule est ouverte à la fois par établissement.
    """

    class Source(models.TextChoices):
        REGISTRATION = 'registration', 'Inscription avec un code'
        AGENT_REGISTRATION = 'agent_registration', "Inscrit par l'agent"
        PARTNER_REGISTRATION = 'partner_registration', 'Inscrit par le partenaire'
        ADMIN_ATTACH = 'admin_attach', "Rattaché par l'administration"
        ADMIN_CORRECTION = 'admin_correction', "Corrigé par l'administration"

    organization = models.ForeignKey(
        'organizations.Organization', on_delete=models.PROTECT, related_name='+',
    )
    partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='attributions',
    )
    agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='attributions',
    )
    code = models.ForeignKey(
        ReferralCode, on_delete=models.PROTECT, null=True, blank=True, related_name='attributions',
    )
    source = models.CharField(max_length=30, choices=Source.choices)
    #: Les paiements confirmés à partir de cet instant comptent.
    valid_from = models.DateTimeField()
    valid_to = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    replaces = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['-valid_from']
        indexes = [models.Index(fields=['organization', 'valid_from'], name='partners_attr_org_debut')]
        constraints = [
            models.UniqueConstraint(
                fields=['organization'], condition=Q(valid_to__isnull=True),
                name='partners_attr_une_ouverte',
            ),
            models.CheckConstraint(
                condition=Q(partner__isnull=False) | Q(agent__isnull=False),
                name='partners_attr_un_titulaire',
            ),
            # ⚠ `>=` et non `>` : une correction COMPLÈTE (le mauvais titulaire
            # depuis le premier jour) ferme l'ancienne période à l'instant même
            # où elle commençait. Une période de longueur nulle ne couvre rien.
            models.CheckConstraint(
                condition=Q(valid_to__isnull=True) | Q(valid_to__gte=models.F('valid_from')),
                name='partners_attr_periode_ordonnee',
            ),
        ]


class PaymentEvaluation(UUIDModel, TimeStampedModel):
    """Le verdict d'UN paiement pour UN rattachement, rendu une seule fois."""

    class Outcome(models.TextChoices):
        COMMISSIONED = 'commissioned', 'Commission due'
        OUTSIDE_CONTRACT = 'outside_contract', 'Hors contrat'
        PARTNER_INACTIVE = 'partner_inactive', 'Partenaire fermé'
        AGENT_INACTIVE = 'agent_inactive', 'Agent désactivé'
        ZERO_AMOUNT = 'zero_amount', 'Montant nul'

    payment = models.ForeignKey(
        'subscriptions.SubscriptionPayment', on_delete=models.PROTECT, related_name='+',
    )
    attribution = models.ForeignKey(Attribution, on_delete=models.PROTECT, related_name='evaluations')
    outcome = models.CharField(max_length=30, choices=Outcome.choices)
    rules_version = models.PositiveSmallIntegerField()
    amount = models.DecimalField(**MONTANT)
    currency = models.CharField(max_length=3)
    decimals = models.PositiveSmallIntegerField()
    paid_at = models.DateTimeField()
    reference = models.CharField(max_length=100, blank=True)
    reversed_at = models.DateTimeField(null=True, blank=True)
    reversal_reason = models.TextField(blank=True)

    class Meta:
        ordering = ['-paid_at']
        constraints = [
            models.UniqueConstraint(
                fields=['payment', 'attribution'], name='partners_eval_une_par_paiement',
            ),
            models.CheckConstraint(condition=~Q(currency=''), name='partners_eval_devise'),
        ]


class CommissionLine(UUIDModel, TimeStampedModel):
    """Une somme due, d'un débiteur à un créancier, dans la devise du paiement."""

    class Kind(models.TextChoices):
        NORMAL = 'normal', 'Commission'
        CATCH_UP = 'catch_up', 'Rattrapage'
        REVERSAL = 'reversal', 'Contrepassation'

    evaluation = models.ForeignKey(PaymentEvaluation, on_delete=models.PROTECT, related_name='lines')
    #: ``None`` : la plateforme doit.
    debtor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='lines_owed',
    )
    creditor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='lines_earned',
    )
    creditor_agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='lines_earned',
    )
    payment_amount = models.DecimalField(**MONTANT)
    basis = models.DecimalField(**MONTANT)
    rate = models.DecimalField(**TAUX)
    amount = models.DecimalField(**MONTANT)
    currency = models.CharField(max_length=3)
    decimals = models.PositiveSmallIntegerField()
    #: Premier jour du mois où la ligne est ENREGISTRÉE (Kinshasa) : un mois clos
    #: ne change jamais, un rattrapage tombe dans le mois courant.
    month = models.DateField()
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.NORMAL)
    reverses = models.OneToOneField(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='reversed_by',
    )

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(condition=_un_seul_creancier(), name='partners_ligne_un_creancier'),
            models.CheckConstraint(condition=~Q(currency=''), name='partners_ligne_devise'),
            models.CheckConstraint(
                condition=Q(kind='reversal', amount__lt=0) | (~Q(kind='reversal') & Q(amount__gt=0)),
                name='partners_ligne_signe',
            ),
        ]


class Payout(UUIDModel, TimeStampedModel):
    """Un versement enregistré : de la plateforme (ou d'un partenaire) à un créancier."""

    creditor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='payouts_received',
    )
    creditor_agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='payouts_received',
    )
    debtor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='payouts_made',
    )
    amount = models.DecimalField(**MONTANT)
    currency = models.CharField(max_length=3)
    paid_on = models.DateField()
    method = models.CharField(max_length=20, choices=PayoutDetails.Method.choices, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    note = models.TextField(blank=True)
    month = models.DateField()
    #: Enregistré par l'administration POUR LE COMPTE d'un partenaire fermé.
    on_behalf = models.BooleanField(default=False)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    cancel_reason = models.TextField(blank=True)

    class Meta:
        ordering = ['-paid_on', '-created_at']
        constraints = [
            models.CheckConstraint(condition=_un_seul_creancier(), name='partners_versement_un_creancier'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='partners_versement_positif'),
            models.CheckConstraint(condition=~Q(currency=''), name='partners_versement_devise'),
        ]


class MonthlyStatement(UUIDModel, TimeStampedModel):
    """La photo d'un mois clos, par créancier et par devise. Jamais réécrite."""

    creditor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='statements',
    )
    creditor_agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='statements',
    )
    currency = models.CharField(max_length=3)
    month = models.DateField()
    opening = models.DecimalField(**MONTANT)
    commissions = models.DecimalField(**MONTANT)
    catch_up = models.DecimalField(**MONTANT)
    reversals = models.DecimalField(**MONTANT)
    payouts = models.DecimalField(**MONTANT)
    closing = models.DecimalField(**MONTANT)
    closed_at = models.DateTimeField()

    class Meta:
        ordering = ['-month']
        constraints = [
            models.CheckConstraint(condition=_un_seul_creancier(), name='partners_releve_un_creancier'),
            models.UniqueConstraint(
                fields=['creditor_partner', 'currency', 'month'],
                condition=Q(creditor_partner__isnull=False), name='partners_releve_unique_partenaire',
            ),
            models.UniqueConstraint(
                fields=['creditor_agent', 'currency', 'month'],
                condition=Q(creditor_agent__isnull=False), name='partners_releve_unique_agent',
            ),
        ]


def _un_seul_titulaire():
    return Q(partner__isnull=False, agent__isnull=True) | Q(partner__isnull=True, agent__isnull=False)


class MonthlyObjective(UUIDModel, TimeStampedModel):
    """L'objectif d'un mois pour un partenaire ou un agent.

    ⚠ JAMAIS SUPPRIMÉ : un objectif se remplace (une ligne par sujet et par mois)
    et deux cibles à zéro valent « pas d'objectif ». Un mois passé est figé : on
    juge un mois sur l'objectif qu'il avait.
    """

    partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='objectives',
    )
    agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='objectives',
    )
    #: Le 1er du mois visé.
    month = models.DateField()
    shops_registered = models.PositiveIntegerField(default=0)
    shops_paying = models.PositiveIntegerField(default=0)
    set_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    set_by_role = models.CharField(max_length=20)

    class Meta:
        ordering = ['-month']
        constraints = [
            models.CheckConstraint(condition=_un_seul_titulaire(), name='partners_objectif_un_titulaire'),
            models.CheckConstraint(condition=Q(month__day=1), name='partners_objectif_premier_du_mois'),
            models.UniqueConstraint(
                fields=['partner', 'month'], condition=Q(partner__isnull=False),
                name='partners_objectif_unique_partenaire',
            ),
            models.UniqueConstraint(
                fields=['agent', 'month'], condition=Q(agent__isnull=False),
                name='partners_objectif_unique_agent',
            ),
        ]


class Prospect(UUIDModel, TimeStampedModel):
    """Une boutique à convaincre, dans le carnet d'un partenaire ou d'un agent.

    ⚠ `converted_organization`, et surtout pas `organization` : un champ de ce nom
    rangerait le carnet parmi les données d'un ÉTABLISSEMENT, que la remise à zéro
    d'un essai efface. Un prospect appartient à celui qui l'a démarché.
    """

    class Status(models.TextChoices):
        NEW = 'new', 'Nouveau'
        INTERESTED = 'interested', 'Intéressé'
        FOLLOW_UP = 'follow_up', 'À revoir'
        CONVERTED = 'converted', 'Inscrit'
        LOST = 'lost', 'Perdu'

    partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='prospects',
    )
    agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='prospects',
    )
    shop_name = models.CharField(max_length=255)
    contact_name = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    area = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    business_type = models.CharField(max_length=50, blank=True)
    note = models.TextField(blank=True)
    follow_up_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEW)
    converted_organization = models.ForeignKey(
        'organizations.Organization', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    converted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(condition=_un_seul_titulaire(), name='partners_prospect_un_titulaire'),
            models.CheckConstraint(
                condition=(
                    Q(status='converted', converted_organization__isnull=False, converted_at__isnull=False)
                    | (~Q(status='converted') & Q(converted_organization__isnull=True, converted_at__isnull=True))
                ),
                name='partners_prospect_conversion_complete',
            ),
            models.UniqueConstraint(
                fields=['converted_organization'], condition=Q(converted_organization__isnull=False),
                name='partners_prospect_converti_une_fois',
            ),
        ]
        indexes = [models.Index(fields=['status', 'follow_up_on'], name='partners_prospect_a_revoir')]

    def __str__(self):
        return self.shop_name


class PayoutRequest(UUIDModel, TimeStampedModel):
    """Une demande de versement, faite par un créancier à celui qui lui doit.

    ⚠ UNE DEMANDE N'EST PAS UN DÛ : elle ne change aucun solde. Seul le versement
    qui la règle en change un, et `versements.enregistrer_versement` refuse
    toujours au-delà du reste dû.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'En attente'
        SETTLED = 'settled', 'Réglée'
        REFUSED = 'refused', 'Refusée'
        CANCELLED = 'cancelled', 'Annulée'

    creditor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='payout_requests',
    )
    creditor_agent = models.ForeignKey(
        FieldAgent, on_delete=models.PROTECT, null=True, blank=True, related_name='payout_requests',
    )
    #: Le débiteur au jour de la demande ; vide : la plateforme.
    debtor_partner = models.ForeignKey(
        Partner, on_delete=models.PROTECT, null=True, blank=True, related_name='payout_requests_to_settle',
    )
    amount = models.DecimalField(**MONTANT)
    currency = models.CharField(max_length=3)
    note = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    decision_reason = models.TextField(blank=True)
    payout = models.OneToOneField(
        Payout, on_delete=models.PROTECT, null=True, blank=True, related_name='request',
    )

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(condition=_un_seul_creancier(), name='partners_demande_un_creancier'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='partners_demande_positive'),
            models.CheckConstraint(condition=~Q(currency=''), name='partners_demande_devise'),
            models.CheckConstraint(
                condition=Q(status='settled', payout__isnull=False) | (~Q(status='settled') & Q(payout__isnull=True)),
                name='partners_demande_reglee_par_un_versement',
            ),
            models.UniqueConstraint(
                fields=['creditor_partner', 'currency'],
                condition=Q(status='pending', creditor_partner__isnull=False),
                name='partners_demande_unique_partenaire',
            ),
            models.UniqueConstraint(
                fields=['creditor_agent', 'currency'],
                condition=Q(status='pending', creditor_agent__isnull=False),
                name='partners_demande_unique_agent',
            ),
        ]


class PartnerEvent(UUIDModel, TimeStampedModel):
    """Un événement montré dans l'espace d'un partenaire ou d'un agent."""

    class Kind(models.TextChoices):
        SHOP_REGISTERED = 'shop_registered', 'Boutique inscrite'
        FIRST_PAYMENT = 'first_payment', 'Premier paiement'
        TRIAL_EXPIRING = 'trial_expiring', "Essai qui expire"
        PAYOUT_RECEIVED = 'payout_received', 'Versement reçu'
        PAYOUT_REQUESTED = 'payout_requested', 'Versement demandé'
        PAYOUT_REFUSED = 'payout_refused', 'Demande de versement refusée'

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    kind = models.CharField(max_length=30, choices=Kind.choices)
    dedup_key = models.CharField(max_length=100)
    payload = models.JSONField(default=dict, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['recipient', 'kind', 'dedup_key'], name='partners_evenement_unique',
            ),
        ]


class JournalEntry(UUIDModel, TimeStampedModel):
    """Le journal du module : qui a fait quoi, avant et après, et pourquoi.

    ⚠ Propre au module, et c'est délibéré : les acteurs sont aussi des
    partenaires et des agents, qui ne sont pas des administrateurs de la
    plateforme. Écrit DANS la transaction de l'acte : un acte refusé n'écrit rien.
    La cible est un TEXTE : le journal survit à ce qu'il décrit.
    """

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    actor_email = models.EmailField(blank=True)
    actor_role = models.CharField(max_length=20)
    action = models.CharField(max_length=40)
    target_type = models.CharField(max_length=30)
    target_id = models.CharField(max_length=64, blank=True)
    target_repr = models.CharField(max_length=255, blank=True)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    reason = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['target_type', 'target_id'], name='partners_journal_cible')]


class Anomaly(UUIDModel, TimeStampedModel):
    """Ce que le module n'a pas pu faire, et qui demande un regard humain."""

    class Kind(models.TextChoices):
        ATTRIBUTION_FAILED = 'attribution_failed', 'Rattachement impossible'
        EVALUATION_FAILED = 'evaluation_failed', 'Évaluation impossible'
        PAYMENT_NO_LONGER_COMPLETED = 'payment_no_longer_completed', "Paiement qui n'est plus encaissé"

    kind = models.CharField(max_length=40, choices=Kind.choices)
    payload = models.JSONField(default=dict, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    note = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']


class PartnersSettings(models.Model):
    """Le réglage À CHAUD du module (second niveau de l'interrupteur).

    Fermer les nouveaux parrainages retire le champ du code et l'inscription
    depuis l'espace ; les commissions des rattachements existants continuent.
    """

    key = models.CharField(max_length=20, primary_key=True, default='global', editable=False)
    new_referrals_open = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'réglages du parrainage'

    @classmethod
    def courants(cls):
        return cls.objects.get_or_create(key='global')[0]
