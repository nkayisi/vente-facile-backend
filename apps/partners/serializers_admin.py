"""
Les formes que l'administration lit et écrit.

⚠ Les taux et montants voyagent en CHAÎNES (règle `DecimalField` de DRF) : le
back-office les déclare `string`, et `pnpm check:api-decimals` le vérifie.
"""
from rest_framework import serializers

from .models import FieldAgent, JournalEntry, Partner, PartnerClosure, PayoutDetails
from django.utils import timezone

from .services import code_lu, conditions_lues

LONGUEUR_MOTIF = 5
MOTIF_OBLIGATOIRE = 'Le motif est obligatoire pour ce geste : il est gardé au journal.'


class JourFacultatif(serializers.DateField):
    """Un jour qu'on peut laisser vide : ``""`` se lit comme ``None``.

    ⚠ Le ``DateField`` de DRF refuse ``""`` même avec ``allow_null`` (format
    invalide) : un formulaire qui envoie un champ vide se ferait refuser une fin
    de contrat qu'on voulait justement laisser ouverte.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault('required', False)
        kwargs.setdefault('allow_null', True)
        kwargs.setdefault('default', None)
        super().__init__(**kwargs)

    def validate_empty_values(self, data):
        if isinstance(data, str) and not data.strip():
            return True, None
        return super().validate_empty_values(data)


class MotifSerializer(serializers.Serializer):
    """Le motif d'un geste qui arrête quelqu'un (fermer, désactiver)."""

    reason = serializers.CharField(max_length=1000, allow_blank=True, default='')

    def __init__(self, *args, requis=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.requis = requis

    def validate_reason(self, valeur):
        valeur = (valeur or '').strip()
        if self.requis and len(valeur) < LONGUEUR_MOTIF:
            raise serializers.ValidationError(MOTIF_OBLIGATOIRE)
        return valeur


class VersementMixin(serializers.Serializer):
    """Les coordonnées de versement : complètes pour le moyen choisi, ou absentes."""

    payout_method = serializers.ChoiceField(
        choices=PayoutDetails.Method.choices, required=False, allow_blank=True,
    )
    mm_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    mm_operator = serializers.ChoiceField(
        choices=PayoutDetails.Operator.choices, required=False, allow_blank=True,
    )
    bank_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    bank_account = serializers.CharField(max_length=60, required=False, allow_blank=True)
    account_holder = serializers.CharField(max_length=150, required=False, allow_blank=True)

    def _verifier_versement(self, attrs):
        methode = attrs.get('payout_method', getattr(self.instance, 'payout_method', '') or '')
        def lu(champ):
            return attrs.get(champ, getattr(self.instance, champ, '') or '')
        if methode == PayoutDetails.Method.MOBILE_MONEY and not (lu('mm_number') and lu('mm_operator')):
            raise serializers.ValidationError({'mm_number': 'Le numéro et l\'opérateur Mobile Money sont obligatoires.'})
        if methode == PayoutDetails.Method.BANK and not (lu('bank_name') and lu('bank_account')):
            raise serializers.ValidationError({'bank_account': 'La banque et le compte sont obligatoires.'})
        return attrs


def _versement(obj):
    return {champ: getattr(obj, champ) for champ in (
        'payout_method', 'mm_number', 'mm_operator', 'bank_name', 'bank_account', 'account_holder',
    )}


def Taux(**kw):
    """Un taux facultatif : vide, la source ne rapporte rien."""
    return serializers.DecimalField(max_digits=5, decimal_places=2, allow_null=True, **kw)


def _taux(valeur):
    return None if valeur is None else str(valeur)


class ConditionsLecture(serializers.Serializer):
    valid_from = serializers.DateTimeField()
    rate = Taux()
    equipment_rate = Taux()
    contract_start = serializers.DateField(allow_null=True)
    contract_end = serializers.DateField(allow_null=True)
    reason = serializers.CharField()


class FermetureLecture(serializers.ModelSerializer):
    class Meta:
        model = PartnerClosure
        fields = ['closed_at', 'close_reason', 'reopened_at', 'reopen_reason']


def _code(titulaire, **kw):
    code = code_lu(titulaire, **kw)
    if code is None:
        return None
    return {'code': code.code, 'is_custom': code.is_custom, 'used': code.first_used_at is not None}


class PartnerListSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='user.full_name')
    email = serializers.EmailField(source='user.email')
    phone = serializers.CharField(source='user.phone')
    code = serializers.SerializerMethodField()
    rate = serializers.SerializerMethodField()
    equipment_rate = serializers.SerializerMethodField()
    contract_start = serializers.SerializerMethodField()
    contract_end = serializers.SerializerMethodField()
    contract_ended = serializers.SerializerMethodField()
    is_open = serializers.BooleanField(read_only=True)
    agents_count = serializers.IntegerField(read_only=True, default=0)
    shops_count = serializers.IntegerField(source='boutiques_count', read_only=True, default=0)

    class Meta:
        model = Partner
        fields = [
            'id', 'name', 'email', 'phone', 'zone', 'code', 'rate', 'equipment_rate', 'contract_start',
            'contract_end', 'contract_ended', 'is_open', 'closed_at', 'agents_count', 'shops_count',
            'created_at',
        ]

    def _conditions(self, obj):
        return conditions_lues(obj)

    def get_code(self, obj):
        return _code(obj, partenaire=obj)

    def get_rate(self, obj):
        c = self._conditions(obj)
        return _taux(c.rate) if c else None

    def get_equipment_rate(self, obj):
        c = self._conditions(obj)
        return _taux(c.equipment_rate) if c else None

    def get_contract_start(self, obj):
        c = self._conditions(obj)
        return c.contract_start.isoformat() if c else None

    def get_contract_end(self, obj):
        # ⚠ Nul pour un contrat à durée indéterminée.
        c = self._conditions(obj)
        return c.contract_end.isoformat() if c and c.contract_end else None

    def get_contract_ended(self, obj):
        # La règle de `services.contrat_termine`, sur les conditions déjà lues :
        # bornes incluses, jour de Kinshasa ; un contrat sans fin n'est jamais échu.
        c = self._conditions(obj)
        return c is not None and c.contract_end is not None and timezone.localdate() > c.contract_end


class AgentBrefSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='user.full_name')
    email = serializers.EmailField(source='user.email')
    phone = serializers.CharField(source='user.phone')
    code = serializers.SerializerMethodField()
    rate = serializers.SerializerMethodField()
    equipment_rate = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)
    is_direct = serializers.BooleanField(read_only=True)
    partner_id = serializers.UUIDField(read_only=True)
    partner_name = serializers.SerializerMethodField()
    shops_count = serializers.IntegerField(source='boutiques_count', read_only=True, default=0)

    class Meta:
        model = FieldAgent
        fields = [
            'id', 'name', 'email', 'phone', 'zone', 'code', 'rate', 'equipment_rate', 'is_active', 'is_direct',
            'partner_id', 'partner_name', 'deactivated_at', 'suspended_with_partner', 'shops_count',
            'created_at',
        ]

    def get_code(self, obj):
        return _code(obj, agent=obj)

    def get_rate(self, obj):
        c = conditions_lues(obj)
        return _taux(c.rate) if c else None

    def get_equipment_rate(self, obj):
        c = conditions_lues(obj)
        return _taux(c.equipment_rate) if c else None

    def get_partner_name(self, obj):
        return obj.partner.user.full_name if obj.partner_id else None


class AgentDetailSerializer(AgentBrefSerializer):
    payout = serializers.SerializerMethodField()
    terms = serializers.SerializerMethodField()
    deactivation_reason = serializers.CharField(read_only=True)
    deactivated_by_role = serializers.CharField(read_only=True)

    class Meta(AgentBrefSerializer.Meta):
        fields = [
            *AgentBrefSerializer.Meta.fields, 'payout', 'terms', 'deactivation_reason',
            'deactivated_by_role',
        ]

    def get_payout(self, obj):
        return _versement(obj)

    def get_terms(self, obj):
        return ConditionsLecture(obj.terms.order_by('-valid_from'), many=True).data


class PartnerDetailSerializer(PartnerListSerializer):
    first_name = serializers.CharField(source='user.first_name')
    last_name = serializers.CharField(source='user.last_name')
    id_number = serializers.CharField()
    has_document = serializers.SerializerMethodField()
    payout = serializers.SerializerMethodField()
    terms = serializers.SerializerMethodField()
    closures = FermetureLecture(many=True, read_only=True)
    agents = AgentBrefSerializer(many=True, read_only=True)

    class Meta(PartnerListSerializer.Meta):
        fields = [
            *PartnerListSerializer.Meta.fields, 'first_name', 'last_name', 'id_number',
            'has_document', 'payout', 'terms', 'closures', 'agents',
        ]

    def get_has_document(self, obj):
        return bool(obj.id_document)

    def get_payout(self, obj):
        return _versement(obj)

    def get_terms(self, obj):
        return ConditionsLecture(obj.terms.order_by('-valid_from'), many=True).data


class _CreationCompte(VersementMixin):
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    zone = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    #: Les deux taux, chacun facultatif : vide, rien sur cette source. Le
    #: service exige au moins l'un des deux (`aucun_taux`).
    rate = Taux(required=False, default=None)
    equipment_rate = Taux(required=False, default=None)
    code = serializers.CharField(max_length=40, required=False, allow_blank=True, default='')

    def validate(self, attrs):
        return self._verifier_versement(attrs)

    def versement(self):
        return {c: self.validated_data[c] for c in (
            'payout_method', 'mm_number', 'mm_operator', 'bank_name', 'bank_account', 'account_holder',
        ) if c in self.validated_data}


class PartnerCreateSerializer(_CreationCompte):
    id_number = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    contract_start = serializers.DateField()
    #: Vide : un contrat à durée indéterminée.
    contract_end = JourFacultatif()


class AgentCreateSerializer(_CreationCompte):
    contract_start = JourFacultatif()
    contract_end = JourFacultatif()


class _ModificationFiche(VersementMixin):
    first_name = serializers.CharField(max_length=150, required=False)
    last_name = serializers.CharField(max_length=150, required=False)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    zone = serializers.CharField(max_length=200, required=False, allow_blank=True)

    def validate(self, attrs):
        return self._verifier_versement(attrs)


class PartnerUpdateSerializer(_ModificationFiche):
    id_number = serializers.CharField(max_length=100, required=False, allow_blank=True)


class AgentUpdateSerializer(_ModificationFiche):
    pass


class ConditionsSerializer(serializers.Serializer):
    #: ⚠ Sans défaut : une clé ABSENTE reste hors de `validated_data`, et le
    #: service garde alors le taux en vigueur (`services.GARDER`). Un ``null``
    #: explicite retire le taux.
    rate = Taux(required=False)
    equipment_rate = Taux(required=False)
    contract_start = JourFacultatif()
    contract_end = JourFacultatif()
    reason = serializers.CharField(max_length=1000, required=False, allow_blank=True, default='')


class CodeSerializer(serializers.Serializer):
    #: Vide : un code est tiré.
    code = serializers.CharField(max_length=40, required=False, allow_blank=True, default='')


class ReglagesSerializer(serializers.Serializer):
    new_referrals_open = serializers.BooleanField()


class JournalSerializer(serializers.ModelSerializer):
    class Meta:
        model = JournalEntry
        fields = [
            'id', 'created_at', 'actor_email', 'actor_role', 'action', 'target_type', 'target_id',
            'target_repr', 'before', 'after', 'reason', 'ip_address',
        ]
