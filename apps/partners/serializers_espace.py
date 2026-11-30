"""
Ce que l'espace du réseau lit et écrit.

┌──────────────────────────────────────────────────────────────────────────────┐
│ UN AGENT NE VOIT JAMAIS UN TAUX (décision du 2026-11-26).                    │
│                                                                              │
│ Sa part est un pourcentage de la commission de SON partenaire : montrer son  │
│ taux, ou l'assiette sur laquelle il s'applique, dirait la part du partenaire.│
│ Il voit ses commissions, ses versements et son reste dû. Le partenaire, lui, │
│ voit son taux et la part de chacun de ses agents.                            │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from rest_framework import serializers

from apps.settings.currency_validation import valider_code_devise
from apps.users.inscription import DEVISE_REQUISE, TELEPHONE_REQUIS

from .models import CommissionLine, FieldAgent, MonthlyStatement, PartnerEvent, Payout, PayoutDetails, Prospect
from .permissions_espace import PARTENAIRE
from .serializers_admin import VersementMixin
from .serializers_argent import OrigineMixin, _creancier, _personne


class CommissionEspaceSerializer(OrigineMixin, serializers.ModelSerializer):
    creditor = serializers.SerializerMethodField()

    class Meta:
        model = CommissionLine
        fields = [
            'id', 'created_at', 'month', 'kind', 'origin', 'organization', 'buyer', 'sale', 'creditor',
            'paid_at', 'payment_amount', 'basis', 'rate', 'amount', 'currency',
        ]

    def get_creditor(self, obj):
        return _creancier(obj)

    def to_representation(self, obj):
        donnees = super().to_representation(obj)
        if self.context.get('role') == 'agent':
            # ⚠ Le montant du paiement est l'ASSIETTE d'un agent direct : à côté
            # de sa commission, il en déduirait son taux. Retiré avec lui.
            for cle in ('rate', 'basis', 'payment_amount'):
                donnees.pop(cle)
        return donnees


class VersementEspaceSerializer(serializers.ModelSerializer):
    creditor = serializers.SerializerMethodField()
    debtor = serializers.SerializerMethodField()
    is_cancelled = serializers.SerializerMethodField()

    class Meta:
        model = Payout
        fields = [
            'id', 'created_at', 'creditor', 'debtor', 'amount', 'currency', 'paid_on', 'method',
            'reference', 'note', 'on_behalf', 'is_cancelled', 'cancelled_at', 'cancel_reason',
        ]

    def get_creditor(self, obj):
        return _creancier(obj)

    def get_debtor(self, obj):
        return _personne(obj.debtor_partner)

    def get_is_cancelled(self, obj):
        return obj.cancelled_at is not None


class VersementEspaceCreateSerializer(serializers.Serializer):
    agent = serializers.UUIDField()
    amount = serializers.CharField(max_length=30)
    currency = serializers.CharField(max_length=3)
    paid_on = serializers.DateField()
    method = serializers.ChoiceField(choices=PayoutDetails.Method.choices, required=False, allow_blank=True)
    reference = serializers.CharField(max_length=100, required=False, allow_blank=True)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True)


class ReleveEspaceSerializer(serializers.ModelSerializer):
    creditor = serializers.SerializerMethodField()

    class Meta:
        model = MonthlyStatement
        fields = [
            'id', 'month', 'creditor', 'currency', 'opening', 'commissions', 'catch_up', 'reversals',
            'payouts', 'closing', 'closed_at',
        ]

    def get_creditor(self, obj):
        return _creancier(obj)


#: Ce qu'un AGENT ne lit jamais dans une nouvelle : le montant d'un paiement
#: est l'assiette de sa commission. Retiré aussi à la LECTURE, pour les
#: nouvelles écrites avant que l'écriture ne le retienne.
CLES_TUES_A_L_AGENT = {PartnerEvent.Kind.FIRST_PAYMENT: ('amount', 'currency')}


class EvenementSerializer(serializers.ModelSerializer):
    class Meta:
        model = PartnerEvent
        fields = ['id', 'kind', 'payload', 'created_at', 'read_at']

    def to_representation(self, instance):
        donnees = super().to_representation(instance)
        membre = getattr(self.context.get('request'), 'membre', None)
        if membre is not None and membre.role != PARTENAIRE:
            tues = CLES_TUES_A_L_AGENT.get(instance.kind, ())
            donnees['payload'] = {k: v for k, v in (donnees['payload'] or {}).items() if k not in tues}
        return donnees


class AgentDuPartenaireSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    phone = serializers.CharField(source='user.phone', read_only=True)
    code = serializers.SerializerMethodField()
    share = serializers.SerializerMethodField()
    equipment_share = serializers.SerializerMethodField()
    is_active = serializers.SerializerMethodField()
    shops_count = serializers.IntegerField(source='boutiques_count', read_only=True, default=0)

    class Meta:
        model = FieldAgent
        fields = [
            'id', 'name', 'first_name', 'last_name', 'email', 'phone', 'zone', 'code', 'share',
            'equipment_share', 'is_active',
            'shops_count', 'created_at',
            'deactivated_at', 'payout_method', 'mm_number', 'mm_operator', 'bank_name', 'bank_account',
            'account_holder',
        ]

    def get_name(self, obj):
        return str(obj)

    def get_code(self, obj):
        from .services import code_lu

        code = code_lu(obj, agent=obj)
        return {'code': code.code, 'used': code.first_used_at is not None} if code else None

    def get_share(self, obj):
        from .services import conditions_lues

        conditions = conditions_lues(obj)
        return None if conditions is None or conditions.rate is None else str(conditions.rate)

    def get_equipment_share(self, obj):
        from .services import conditions_lues

        conditions = conditions_lues(obj)
        return None if conditions is None or conditions.equipment_rate is None else str(conditions.equipment_rate)

    def get_is_active(self, obj):
        return obj.is_active


class AgentEspaceCreateSerializer(VersementMixin):
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    zone = serializers.CharField(max_length=200, required=False, allow_blank=True)
    #: Les deux parts, chacune facultative : vide, l'agent ne touche rien sur
    #: cette source et le partenaire garde tout.
    share = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True, default=None)
    equipment_share = serializers.DecimalField(
        max_digits=5, decimal_places=2, required=False, allow_null=True, default=None,
    )
    code = serializers.CharField(max_length=20, required=False, allow_blank=True)

    def validate(self, attrs):
        return self._verifier_versement(attrs)


class AgentEspaceUpdateSerializer(VersementMixin):
    first_name = serializers.CharField(max_length=150, required=False)
    last_name = serializers.CharField(max_length=150, required=False)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    zone = serializers.CharField(max_length=200, required=False, allow_blank=True)

    def validate(self, attrs):
        return self._verifier_versement(attrs)


class PartSerializer(serializers.Serializer):
    """⚠ Sans défaut : une part ABSENTE reste en vigueur (`services.GARDER`),
    un ``null`` explicite la retire."""

    share = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    equipment_share = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)


class CodeEspaceSerializer(serializers.Serializer):
    #: Vide : un code est tiré au sort.
    code = serializers.CharField(max_length=20, required=False, allow_blank=True)


class InscriptionVendeurSerializer(serializers.Serializer):
    """Le vendeur qu'un agent ou un partenaire inscrit. E-mail obligatoire en v1.

    Les mêmes champs que la page publique : un seul téléphone, celui du
    vendeur (obligatoire, il devient aussi le téléphone de départ de la
    boutique), aucune devise par défaut, et pas de ville, que le propriétaire
    renseigne dans ses paramètres.
    """

    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    phone = serializers.CharField(max_length=20, error_messages=TELEPHONE_REQUIS)
    organization_name = serializers.CharField(max_length=255)
    business_type = serializers.ChoiceField(
        choices=['boutique', 'supermarket', 'pharmacy', 'depot', 'restaurant', 'other'],
        default='boutique',
    )
    currency = serializers.CharField(max_length=3, error_messages=DEVISE_REQUISE)
    country = serializers.CharField(max_length=100, default='RDC')

    def validate_currency(self, valeur):
        return valider_code_devise(valeur)

    def validate_email(self, valeur):
        from django.contrib.auth import get_user_model

        if get_user_model().objects.filter(email__iexact=valeur).exists():
            raise serializers.ValidationError('Un compte avec cet e-mail existe déjà.')
        return valeur


class ProspectSaisieSerializer(serializers.Serializer):
    """Ce qu'une saisie de prospect peut porter (les règles vivent dans `prospects`)."""

    shop_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    contact_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=30, required=False, allow_blank=True)
    area = serializers.CharField(max_length=255, required=False, allow_blank=True)
    city = serializers.CharField(max_length=100, required=False, allow_blank=True)
    business_type = serializers.CharField(max_length=50, required=False, allow_blank=True)
    note = serializers.CharField(max_length=4000, required=False, allow_blank=True)
    follow_up_on = serializers.DateField(required=False, allow_null=True)
    status = serializers.CharField(max_length=20, required=False)


class ProspectSerializer(serializers.ModelSerializer):
    owner = serializers.SerializerMethodField()
    is_mine = serializers.SerializerMethodField()
    converted_organization = serializers.SerializerMethodField()

    class Meta:
        model = Prospect
        fields = [
            'id', 'shop_name', 'contact_name', 'phone', 'area', 'city', 'business_type', 'note',
            'follow_up_on', 'status', 'converted_organization', 'converted_at', 'created_at', 'updated_at',
            'owner', 'is_mine',
        ]

    def get_owner(self, obj):
        if obj.agent_id:
            return {'type': 'agent', 'id': str(obj.agent_id), 'name': str(obj.agent)}
        return {'type': 'partner', 'id': str(obj.partner_id), 'name': str(obj.partner)}

    def get_is_mine(self, obj):
        from .prospects import est_a_lui

        membre = self.context.get('membre')
        return bool(membre) and est_a_lui(obj, membre)

    def get_converted_organization(self, obj):
        o = obj.converted_organization
        return {'id': str(o.pk), 'name': o.name} if o else None
