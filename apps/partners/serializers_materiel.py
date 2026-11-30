"""
Les sérialiseurs du matériel : catalogue, stock confié, ventes, paiements.

⚠ CE QUE L'AGENT NE VOIT JAMAIS : un taux, une assiette, ni la part du
partenaire. Une vente porte son total (le vendeur le connaît, c'est le prix
qu'il a annoncé) ; ses commissions ne sont rendues qu'à l'administration et au
partenaire. `vente_espace` retire le reste pour l'agent.
"""
from rest_framework import serializers

from .models import (
    DEVISES_MATERIEL, OPERATEURS_MOBILE_MONEY, EquipmentHolding, EquipmentItem, EquipmentPayment, EquipmentSale,
    EquipmentStockMovement,
)
from .versements import en_devise

GENRES_ARTICLE = dict(EquipmentItem.Kind.choices)
GENRES_MOUVEMENT = dict(EquipmentStockMovement.Kind.choices)
STATUTS_VENTE = dict(EquipmentSale.Status.choices)
CANAUX = dict(EquipmentSale.Channel.choices)


def detenteur(partenaire, agent) -> dict:
    """Le partenaire ou l'agent qui détient (ou a vendu), et s'il est encore actif."""
    if partenaire is not None:
        return {
            'type': 'partner', 'id': str(partenaire.pk), 'name': str(partenaire),
            'is_active': partenaire.closed_at is None, 'partner': None,
        }
    return {
        'type': 'agent', 'id': str(agent.pk), 'name': str(agent), 'is_active': agent.is_active,
        'partner': {'id': str(agent.partner_id), 'name': str(agent.partner)} if agent.partner_id else None,
    }


def _prix(article) -> list:
    return [
        {'currency': p.currency, 'amount': en_devise(p.amount, p.currency)}
        for p in sorted(article.prices.all(), key=lambda p: p.currency)
    ]


class ArticleSerializer(serializers.ModelSerializer):
    kind_label = serializers.SerializerMethodField()
    prices = serializers.SerializerMethodField()
    held_units = serializers.SerializerMethodField()

    class Meta:
        model = EquipmentItem
        fields = ['id', 'name', 'kind', 'kind_label', 'description', 'is_active', 'prices', 'held_units', 'created_at']

    def get_kind_label(self, obj):
        return GENRES_ARTICLE.get(obj.kind, obj.kind)

    def get_prices(self, obj):
        return _prix(obj)

    def get_held_units(self, obj):
        """Le total confié au réseau (annoté par la liste) ; ``None`` ailleurs."""
        return getattr(obj, 'confie', None)


class ArticleCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    kind = serializers.ChoiceField(choices=EquipmentItem.Kind.choices)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    price_usd = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None)
    price_cdf = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None)


class ArticleUpdateSerializer(serializers.Serializer):
    """⚠ Sans valeur par défaut : une clé absente garde la valeur en vigueur."""

    name = serializers.CharField(max_length=150, required=False)
    kind = serializers.ChoiceField(choices=EquipmentItem.Kind.choices, required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    is_active = serializers.BooleanField(required=False)


class PrixSerializer(serializers.Serializer):
    currency = serializers.ChoiceField(choices=DEVISES_MATERIEL)
    #: ``null`` retire le prix : l'article cesse d'être vendable dans cette devise.
    amount = serializers.CharField(allow_null=True, allow_blank=True)


class ArticleBrefMixin:
    @staticmethod
    def article(obj):
        return {'id': str(obj.item_id), 'name': obj.item.name, 'kind': obj.item.kind, 'is_active': obj.item.is_active}


class DetentionSerializer(ArticleBrefMixin, serializers.ModelSerializer):
    item = serializers.SerializerMethodField()
    holder = serializers.SerializerMethodField()

    class Meta:
        model = EquipmentHolding
        fields = ['id', 'item', 'holder', 'units', 'updated_at']

    def get_item(self, obj):
        """L'article et ses PRIX : ce qu'un détenteur peut vendre, et dans quelles devises.

        ⚠ Sans eux, chaque écran chargeait le catalogue à part, page par page, et
        un article au-delà de la première page s'affichait sans prix (donc ne se
        vendait plus). Les vues préchargent ``item__prices``.
        """
        return {**self.article(obj), 'prices': _prix(obj.item)}

    def get_holder(self, obj):
        return detenteur(obj.holder_partner, obj.holder_agent)


class MouvementSerializer(ArticleBrefMixin, serializers.ModelSerializer):
    item = serializers.SerializerMethodField()
    holder = serializers.SerializerMethodField()
    kind_label = serializers.SerializerMethodField()
    sale = serializers.SerializerMethodField()
    recorded_by = serializers.SerializerMethodField()

    class Meta:
        model = EquipmentStockMovement
        fields = [
            'id', 'created_at', 'item', 'holder', 'units', 'balance_after', 'kind', 'kind_label', 'group_id',
            'sale', 'reason', 'recorded_by', 'recorded_by_role', 'on_behalf',
        ]

    def get_item(self, obj):
        return self.article(obj)

    def get_holder(self, obj):
        return detenteur(obj.holder_partner, obj.holder_agent)

    def get_kind_label(self, obj):
        return GENRES_MOUVEMENT.get(obj.kind, obj.kind)

    def get_sale(self, obj):
        return {'id': str(obj.sale_id), 'number': obj.sale.number} if obj.sale_id else None

    def get_recorded_by(self, obj):
        return obj.recorded_by.email if obj.recorded_by_id else None


class MouvementEspaceSerializer(MouvementSerializer):
    """Une ligne du grand livre lue depuis l'espace du réseau.

    ⚠ Sans l'adresse de qui l'a écrite : c'est souvent un compte de
    l'administration, que le réseau n'a pas à connaître (`vente_espace` retire
    ``declared_by`` pour la même raison). Le rôle (``recorded_by_role``) reste.
    """

    def get_recorded_by(self, obj):
        return None


class MouvementStockSerializer(serializers.Serializer):
    """Remettre, reprendre (``units`` positif) ou ajuster (``units`` signé)."""

    item = serializers.UUIDField()
    partner = serializers.UUIDField(required=False, allow_null=True)
    agent = serializers.UUIDField(required=False, allow_null=True)
    units = serializers.CharField()
    reason = serializers.CharField(required=False, allow_blank=True, default='', max_length=1000)


class TransfertSerializer(serializers.Serializer):
    item = serializers.UUIDField()
    agent = serializers.UUIDField()
    units = serializers.CharField()
    direction = serializers.ChoiceField(choices=[('to_agent', 'Vers mon agent'), ('to_partner', 'Vers moi')])
    reason = serializers.CharField(required=False, allow_blank=True, default='', max_length=1000)


class LigneDemandeeSerializer(serializers.Serializer):
    item = serializers.UUIDField()
    units = serializers.CharField()


class VenteDemandeSerializer(serializers.Serializer):
    """Une vente : des articles et des nombres d'appareils, JAMAIS un prix."""

    lines = LigneDemandeeSerializer(many=True, allow_empty=False)
    currency = serializers.ChoiceField(choices=DEVISES_MATERIEL)
    organization = serializers.UUIDField(required=False, allow_null=True)
    buyer_name = serializers.CharField(required=False, allow_blank=True, default='', max_length=255)
    buyer_phone = serializers.CharField(required=False, allow_blank=True, default='', max_length=30)
    note = serializers.CharField(required=False, allow_blank=True, default='', max_length=2000)

    def lignes(self):
        return [{'item': str(l['item']), 'units': l['units']} for l in self.validated_data['lines']]


class VenteAdminSerializer(VenteDemandeSerializer):
    """L'administration nomme le vendeur, et peut dater la vente au passé."""

    partner = serializers.UUIDField(required=False, allow_null=True)
    agent = serializers.UUIDField(required=False, allow_null=True)
    sold_on = serializers.DateField(required=False, allow_null=True)
    reference = serializers.CharField(required=False, allow_blank=True, default='', max_length=100)


class ApercuSerializer(VenteDemandeSerializer):
    partner = serializers.UUIDField(required=False, allow_null=True)
    agent = serializers.UUIDField(required=False, allow_null=True)
    sold_on = serializers.DateField(required=False, allow_null=True)


class EncaisserSerializer(serializers.Serializer):
    reference = serializers.CharField(required=False, allow_blank=True, default='', max_length=100)
    note = serializers.CharField(required=False, allow_blank=True, default='', max_length=2000)


class AnnulerVenteSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=1000)


class LierAcheteurSerializer(serializers.Serializer):
    organization = serializers.UUIDField(allow_null=True)


class PayerSerializer(serializers.Serializer):
    operator = serializers.ChoiceField(choices=[(o, o) for o in OPERATEURS_MOBILE_MONEY])
    customer_number = serializers.CharField(max_length=20)


class PaiementSerializer(serializers.ModelSerializer):
    class Meta:
        model = EquipmentPayment
        fields = [
            'id', 'reference', 'amount', 'currency', 'operator', 'status', 'created_at', 'paid_at',
            'failure_reason', 'initiated_by_role',
        ]


def _acheteur(vente) -> dict:
    """``name`` est ce qu'on affiche (la boutique liée, sinon le client libre) ;
    ``free_name`` est le client libre lui-même, vide pour une vente faite à une
    boutique : c'est lui qui dit si retirer le lien laisserait un acheteur."""
    organisation = vente.buyer_organization
    return {
        'organization': {'id': str(organisation.pk), 'name': organisation.name} if organisation else None,
        'name': organisation.name if organisation else vente.buyer_name,
        'free_name': vente.buyer_name,
        'phone': vente.buyer_phone,
    }


class VenteSerializer(serializers.ModelSerializer):
    seller = serializers.SerializerMethodField()
    buyer = serializers.SerializerMethodField()
    status_label = serializers.SerializerMethodField()
    channel_label = serializers.SerializerMethodField()
    total = serializers.SerializerMethodField()
    units = serializers.SerializerMethodField()

    class Meta:
        model = EquipmentSale
        fields = [
            'id', 'number', 'status', 'status_label', 'channel', 'channel_label', 'seller', 'buyer', 'currency',
            'total', 'units', 'sold_at', 'confirmed_at', 'cancelled_at', 'outcome', 'created_at',
        ]

    def get_seller(self, obj):
        return detenteur(obj.seller_partner, obj.seller_agent)

    def get_buyer(self, obj):
        return _acheteur(obj)

    def get_status_label(self, obj):
        return STATUTS_VENTE.get(obj.status, obj.status)

    def get_channel_label(self, obj):
        return CANAUX.get(obj.channel, '') if obj.channel else None

    def get_total(self, obj):
        return en_devise(obj.total, obj.currency)

    def get_units(self, obj):
        """Le nombre d'appareils de la vente (annoté par la liste)."""
        n = getattr(obj, 'nombre_appareils', None)
        return n if n is not None else sum(l.units for l in obj.lines.all())


class VenteDetailSerializer(VenteSerializer):
    lines = serializers.SerializerMethodField()
    payments = serializers.SerializerMethodField()
    commissions = serializers.SerializerMethodField()
    declared_by = serializers.SerializerMethodField()

    class Meta(VenteSerializer.Meta):
        fields = VenteSerializer.Meta.fields + [
            'lines', 'payments', 'commissions', 'note', 'cash_reference', 'declared_by', 'declared_by_role',
            'cancel_reason', 'cancelled_by_role', 'evaluated_at',
        ]

    def get_lines(self, obj):
        return [
            {
                'item': {'id': str(l.item_id), 'name': l.item.name, 'kind': l.item.kind},
                'units': l.units,
                'unit_price': en_devise(l.unit_price, obj.currency),
                'line_total': en_devise(l.line_total, obj.currency),
            }
            for l in obj.lines.all()
        ]

    def get_payments(self, obj):
        return PaiementSerializer(obj.payments.all(), many=True).data

    def get_commissions(self, obj):
        return [
            {
                # Le seul nom : `detenteur()` lirait aussi le partenaire de l'agent, une requête par ligne.
                'creditor': str(l.creditor_partner or l.creditor_agent),
                'creditor_type': 'partner' if l.creditor_partner_id else 'agent',
                'debtor': str(l.debtor_partner) if l.debtor_partner_id else None,
                'kind': l.kind,
                'basis': en_devise(l.basis, l.currency),
                'rate': str(l.rate),
                'amount': en_devise(l.amount, l.currency),
                'month': l.month,
            }
            for l in obj.commission_lines.all()
        ]

    def get_declared_by(self, obj):
        return obj.declared_by.email if obj.declared_by_id else None


def vente_espace(donnees: dict, *, role, est_le_vendeur: bool) -> dict:
    """Ce qu'un membre du réseau lit d'une vente.

    ⚠ L'agent ne lit ni un taux ni une assiette : de ses commissions, il ne
    garde que les SIENNES, et leur montant. Le partenaire lit tout ce qui le
    concerne, la part de son agent comprise (c'est lui qui la doit).
    """
    donnees = dict(donnees)
    commissions = donnees.pop('commissions', None)
    if commissions is not None:
        if role == 'agent':
            donnees['commissions'] = [
                {'amount': c['amount'], 'kind': c['kind'], 'month': c['month']}
                for c in commissions if c['creditor_type'] == 'agent'
            ]
        else:
            donnees['commissions'] = commissions
    donnees.pop('declared_by', None)
    donnees['is_mine'] = est_le_vendeur
    return donnees
