"""
Les formes de l'argent : rattachements, commissions, versements, relevés.

⚠ MONTANTS EN CHAÎNES, ET TOUJOURS AVEC LEUR DEVISE : un montant sans devise ne
veut rien dire ici, la même ligne pouvant valoir des francs ou des dollars.

⚠ Ce que le RÉSEAU lit d'une boutique est borné (voir `lectures.py`) : ces formes
sont celles de l'administration, qui voit le plan et le statut, jamais les ventes.
"""
from rest_framework import serializers

from .lectures import origine_de
from .models import Anomaly, Attribution, CommissionLine, MonthlyStatement, Payout, PayoutDetails


def _motif(valeur):
    from .serializers_admin import LONGUEUR_MOTIF, MOTIF_OBLIGATOIRE

    valeur = (valeur or '').strip()
    if len(valeur) < LONGUEUR_MOTIF:
        raise serializers.ValidationError(MOTIF_OBLIGATOIRE)
    return valeur


def _personne(titulaire):
    if titulaire is None:
        return None
    return {'id': str(titulaire.pk), 'name': str(titulaire)}


def _creancier(obj):
    if obj.creditor_partner_id:
        return {'type': 'partner', **_personne(obj.creditor_partner)}
    return {'type': 'agent', **_personne(obj.creditor_agent)}


class AttributionSerializer(serializers.ModelSerializer):
    organization = serializers.SerializerMethodField()
    partner = serializers.SerializerMethodField()
    agent = serializers.SerializerMethodField()
    code = serializers.SerializerMethodField()
    usage = serializers.SerializerMethodField()
    subscription = serializers.SerializerMethodField()
    is_open = serializers.SerializerMethodField()

    class Meta:
        model = Attribution
        fields = [
            'id', 'organization', 'partner', 'agent', 'code', 'source', 'valid_from', 'valid_to',
            'is_open', 'reason', 'created_at', 'usage', 'subscription',
        ]

    def get_organization(self, obj):
        o = obj.organization
        return {
            'id': str(o.pk), 'name': o.name, 'city': o.city or '', 'phone': o.phone or '',
            'created_at': o.created_at,
        }

    def get_partner(self, obj):
        return _personne(obj.partner)

    def get_agent(self, obj):
        return _personne(obj.agent)

    def get_code(self, obj):
        return obj.code.code if obj.code_id else None

    def get_usage(self, obj):
        jours = getattr(obj, 'jours_actifs_30j', None)
        return {'active_days_30': jours, 'last_sale': getattr(obj, 'derniere_vente', None)}

    def get_subscription(self, obj):
        statut = getattr(obj, 'abonnement_statut', None)
        return {'status': statut, 'plan': getattr(obj, 'abonnement_plan', None)} if statut else None

    def get_is_open(self, obj):
        return obj.valid_to is None


class AttacherSerializer(serializers.Serializer):
    organization = serializers.UUIDField()
    partner = serializers.UUIDField(required=False, allow_null=True)
    agent = serializers.UUIDField(required=False, allow_null=True)
    since = serializers.DateTimeField()
    reason = serializers.CharField(max_length=1000)

    def validate_reason(self, valeur):
        return _motif(valeur)

    def validate(self, attrs):
        if bool(attrs.get('partner')) == bool(attrs.get('agent')):
            raise serializers.ValidationError({'partner': 'Désignez un partenaire OU un agent.'})
        return attrs


class CorrigerSerializer(serializers.Serializer):
    partner = serializers.UUIDField(required=False, allow_null=True)
    agent = serializers.UUIDField(required=False, allow_null=True)
    effective_from = serializers.DateTimeField(required=False, allow_null=True)
    reason = serializers.CharField(max_length=1000)

    def validate_reason(self, valeur):
        return _motif(valeur)

    def validate(self, attrs):
        if attrs.get('partner') and attrs.get('agent'):
            raise serializers.ValidationError({'partner': 'Désignez un partenaire OU un agent, pas les deux.'})
        return attrs


class OrigineMixin(serializers.Serializer):
    """Les champs que l'origine d'une ligne décide (abonnement ou matériel)."""

    organization = serializers.SerializerMethodField()
    buyer = serializers.SerializerMethodField()
    sale = serializers.SerializerMethodField()
    payment_reference = serializers.SerializerMethodField()
    paid_at = serializers.SerializerMethodField()

    def _origine(self, obj):
        cache = getattr(obj, '_origine_lue', None)
        if cache is None:
            cache = obj._origine_lue = origine_de(obj)
        return cache

    def get_organization(self, obj):
        return self._origine(obj)['organization']

    def get_buyer(self, obj):
        return self._origine(obj)['label']

    def get_sale(self, obj):
        return self._origine(obj)['sale']

    def get_payment_reference(self, obj):
        return self._origine(obj)['reference']

    def get_paid_at(self, obj):
        instant = self._origine(obj)['paid_at']
        return serializers.DateTimeField().to_representation(instant) if instant else None


class CommissionSerializer(OrigineMixin, serializers.ModelSerializer):
    creditor = serializers.SerializerMethodField()
    debtor = serializers.SerializerMethodField()

    class Meta:
        model = CommissionLine
        fields = [
            'id', 'created_at', 'month', 'kind', 'origin', 'creditor', 'debtor', 'organization', 'buyer', 'sale',
            'payment_reference', 'paid_at', 'payment_amount', 'basis', 'rate', 'amount', 'currency',
        ]

    def get_creditor(self, obj):
        return _creancier(obj)

    def get_debtor(self, obj):
        return _personne(obj.debtor_partner)


class PayoutSerializer(serializers.ModelSerializer):
    creditor = serializers.SerializerMethodField()
    debtor = serializers.SerializerMethodField()
    recorded_by = serializers.CharField(source='recorded_by.email', read_only=True, default=None)
    is_cancelled = serializers.SerializerMethodField()

    class Meta:
        model = Payout
        fields = [
            'id', 'created_at', 'creditor', 'debtor', 'amount', 'currency', 'paid_on', 'method',
            'reference', 'note', 'month', 'on_behalf', 'recorded_by', 'is_cancelled',
            'cancelled_at', 'cancel_reason',
        ]

    def get_creditor(self, obj):
        return _creancier(obj)

    def get_debtor(self, obj):
        return _personne(obj.debtor_partner)

    def get_is_cancelled(self, obj):
        return obj.cancelled_at is not None


class PayoutCreateSerializer(serializers.Serializer):
    partner = serializers.UUIDField(required=False, allow_null=True)
    agent = serializers.UUIDField(required=False, allow_null=True)
    #: Une CHAÎNE : « 12 500 » se lit, et un nombre JavaScript perdrait des unités.
    amount = serializers.CharField(max_length=30)
    currency = serializers.CharField(max_length=3)
    paid_on = serializers.DateField()
    method = serializers.ChoiceField(choices=PayoutDetails.Method.choices, required=False, allow_blank=True)
    reference = serializers.CharField(max_length=100, required=False, allow_blank=True)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True)


class ReglerDemandeSerializer(serializers.Serializer):
    """Régler une demande de versement : sans montant, tout le montant demandé."""

    amount = serializers.CharField(max_length=30, required=False, allow_blank=True)
    paid_on = serializers.DateField()
    method = serializers.ChoiceField(choices=PayoutDetails.Method.choices, required=False, allow_blank=True)
    reference = serializers.CharField(max_length=100, required=False, allow_blank=True)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True)


class DemanderVersementSerializer(serializers.Serializer):
    """Demander un versement : sans montant, tout ce qui est dû dans la devise."""

    currency = serializers.CharField(max_length=3)
    amount = serializers.CharField(max_length=30, required=False, allow_blank=True)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True)


class StatementSerializer(serializers.ModelSerializer):
    creditor = serializers.SerializerMethodField()

    class Meta:
        model = MonthlyStatement
        fields = [
            'id', 'month', 'creditor', 'currency', 'opening', 'commissions', 'catch_up', 'reversals',
            'payouts', 'closing', 'closed_at',
        ]

    def get_creditor(self, obj):
        return _creancier(obj)


class AnomalySerializer(serializers.ModelSerializer):
    class Meta:
        model = Anomaly
        fields = ['id', 'kind', 'payload', 'created_at', 'resolved_at', 'note']


class ResoudreSerializer(serializers.Serializer):
    note = serializers.CharField(max_length=2000)

    def validate_note(self, valeur):
        valeur = (valeur or '').strip()
        if len(valeur) < 5:
            raise serializers.ValidationError('Dites ce qui a été fait : la note est gardée.')
        return valeur
