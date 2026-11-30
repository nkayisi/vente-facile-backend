"""
L'admin Django du parrainage : LECTURE SEULE.

⚠ Rien ne s'y écrit. Une commission, un versement ou un rattachement modifiés
ici contourneraient le journal du module, les règles de calcul et les refus
nommés de ses services ; un partenaire fermé ici garderait ses jetons. Les
gestes passent par l'API du module, que l'administration de la plateforme
appelle.
"""
from django.contrib import admin

from . import models


class LectureSeule(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


for modele in (
    models.Partner, models.PartnerTerms, models.PartnerClosure, models.FieldAgent,
    models.AgentTerms, models.ReferralCode, models.Attribution, models.PaymentEvaluation,
    models.CommissionLine, models.Payout, models.MonthlyStatement, models.PartnerEvent,
    models.JournalEntry, models.Anomaly, models.PartnersSettings,
    models.MonthlyObjective, models.Prospect, models.PayoutRequest,
    models.EquipmentItem, models.EquipmentPrice, models.EquipmentHolding,
    models.EquipmentStockMovement, models.EquipmentSale, models.EquipmentSaleLine,
    models.EquipmentSequence, models.EquipmentPayment,
):
    admin.site.register(modele, LectureSeule)
