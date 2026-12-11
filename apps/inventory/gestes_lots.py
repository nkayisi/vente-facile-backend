"""
Les deux gestes qui touchent un lot SANS bouger le stock : renseigner les
dates d'une marchandise qui n'en a pas, et corriger la date ou le numéro d'un
lot.

La vue (`StockBatchViewSet`) et le journal du terminal (`stock_batch.date`,
`stock_batch.correct`) passent par les MÊMES serializers et les MÊMES
services : la parité n'est pas surveillée, elle est structurelle.

⚠ Une date PASSÉE est acceptée ici, et c'est voulu : renseigner ou corriger,
c'est CONSTATER ce qui est dans le rayon, y compris une marchandise déjà
périmée. La règle « jamais une date passée » ne vaut que pour une ENTRÉE.
"""
from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from apps.core.warehouse_scope import exiger_entrepot_actionnable

from . import lots
from .models import StockBatch, Warehouse

LIGNES_MAX = 50


class LigneDatationSerializer(serializers.Serializer):
    expiry_date = serializers.DateField()
    quantity = serializers.DecimalField(
        max_digits=15, decimal_places=3, min_value=Decimal('0.001'),
    )
    batch_number = serializers.CharField(
        max_length=100, required=False, allow_blank=True, allow_null=True,
    )


class DatationSerializer(serializers.Serializer):
    """`{product, variant?, warehouse, lignes: [{expiry_date, quantity, batch_number?}]}`."""

    product = serializers.UUIDField()
    variant = serializers.UUIDField(required=False, allow_null=True)
    warehouse = serializers.UUIDField()
    lignes = LigneDatationSerializer(many=True)

    def validate_lignes(self, valeur):
        if not valeur:
            raise serializers.ValidationError("Indiquez au moins une date.")
        if len(valeur) > LIGNES_MAX:
            raise serializers.ValidationError(
                f"Au plus {LIGNES_MAX} dates à la fois."
            )
        return valeur

    def validate(self, attrs):
        from apps.products.models import Product, ProductVariant

        organisation = self.context['organization']
        produit = Product.objects.filter(
            organization=organisation, id=attrs['product'],
        ).first()
        if produit is None:
            raise serializers.ValidationError({'product': 'Article introuvable.'})
        variante = None
        if attrs.get('variant'):
            variante = ProductVariant.objects.filter(
                product=produit, id=attrs['variant'],
            ).first()
            if variante is None:
                raise serializers.ValidationError({'variant': 'Variante introuvable.'})
        entrepot = Warehouse.objects.filter(
            organization=organisation, id=attrs['warehouse'],
        ).first()
        if entrepot is None:
            raise serializers.ValidationError({'warehouse': 'Entrepôt introuvable.'})
        attrs['produit'] = produit
        attrs['variante'] = variante
        attrs['entrepot'] = entrepot
        return attrs


class CorrectionSerializer(serializers.Serializer):
    """
    `{expiry_date?, batch_number?, motif?}`. Une clé ABSENTE laisse le champ ;
    `expiry_date: null` retire la date (le lot redevient « sans date »).
    """

    expiry_date = serializers.DateField(required=False, allow_null=True)
    batch_number = serializers.CharField(max_length=100, required=False, allow_blank=True)
    motif = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def validate(self, attrs):
        if 'expiry_date' not in attrs and not (attrs.get('batch_number') or '').strip():
            raise serializers.ValidationError(
                "Indiquez une nouvelle date ou un nouveau numéro de lot."
            )
        return attrs


@transaction.atomic
def dater(*, membership, user, donnees, data=None):
    """Range la part sans date d'une paire en lots datés. Rend les lots."""
    entrepot = donnees['entrepot']
    exiger_entrepot_actionnable(membership, entrepot.id)
    prises = lots.dater(
        organization=membership.organization,
        product=donnees['produit'],
        variant=donnees['variante'],
        warehouse=entrepot,
        lignes=[
            {
                'expiry_date': ligne['expiry_date'],
                'quantity': ligne['quantity'],
                'batch_number': (ligne.get('batch_number') or '').strip() or None,
            }
            for ligne in donnees['lignes']
        ],
        user=user,
        data=data,
    )
    vus, rendus = set(), []
    for prise in prises:
        if prise.lot.id not in vus:
            vus.add(prise.lot.id)
            rendus.append(prise.lot)
    return rendus


@transaction.atomic
def corriger(*, membership, user, lot, donnees, data=None):
    """Corrige la date ou le numéro d'un lot. Rend le lot."""
    exiger_entrepot_actionnable(membership, lot.warehouse_id)
    options = {}
    if 'expiry_date' in donnees:
        options['peremption'] = donnees['expiry_date']
    numero = (donnees.get('batch_number') or '').strip()
    return lots.corriger(
        lot,
        numero=numero or None,
        user=user,
        motif=(donnees.get('motif') or '').strip(),
        data=data,
        **options,
    )


def lot_de_lorg(organisation, identifiant):
    return StockBatch.objects.filter(organization=organisation, id=identifiant).first()
