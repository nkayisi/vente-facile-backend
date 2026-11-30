from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import EtatView, VerificationCodeView
from .views_moko import RappelMokoMaterielView
from .views_espace import (
    AgentsEspaceViewSet,
    ARelancerEspaceView,
    CommissionsEspaceViewSet,
    DemandesVersementEspaceViewSet,
    DisponibiliteCodeView,
    EtablissementsView,
    EvenementsEspaceViewSet,
    InscriptionVendeurView,
    MoiView,
    MonCodeView,
    ObjectifsEspaceViewSet,
    ProspectsEspaceViewSet,
    RelevesEspaceViewSet,
    SoldesEspaceView,
    TableauDeBordEspaceView,
    VersementsEspaceViewSet,
)
from .views_admin_argent import (
    AdminAnomalyViewSet,
    AdminAttributionViewSet,
    AdminCommissionViewSet,
    AdminDemandeVersementViewSet,
    AdminEtablissementsLibresViewSet,
    AdminPayoutViewSet,
    AdminSoldesView,
    AdminStatementViewSet,
)
from .views_admin_pilotage import AdminARelancerViewSet, AdminObjectifViewSet, AdminTableauDeBordView
from .views_admin_materiel import (
    AdminArticleViewSet,
    AdminMouvementViewSet,
    AdminStockViewSet,
    AdminVenteViewSet,
)
from .views_espace_materiel import (
    CatalogueEspaceViewSet,
    MouvementsEspaceViewSet,
    StockEspaceViewSet,
    VentesEspaceViewSet,
)
from .views_admin import (
    AdminAgentViewSet,
    AdminJournalViewSet,
    AdminPartnerViewSet,
    AdminReglagesView,
)

app_name = 'partners'

admin = DefaultRouter()
admin.include_root_view = False
admin.register('partenaires', AdminPartnerViewSet, basename='admin-partenaire')
admin.register('agents', AdminAgentViewSet, basename='admin-agent')
admin.register('journal', AdminJournalViewSet, basename='admin-journal')
admin.register('rattachements', AdminAttributionViewSet, basename='admin-rattachement')
admin.register('etablissements-libres', AdminEtablissementsLibresViewSet, basename='admin-libre')
admin.register('commissions', AdminCommissionViewSet, basename='admin-commission')
admin.register('versements', AdminPayoutViewSet, basename='admin-versement')
admin.register('releves', AdminStatementViewSet, basename='admin-releve')
admin.register('anomalies', AdminAnomalyViewSet, basename='admin-anomalie')
admin.register('a-relancer', AdminARelancerViewSet, basename='admin-a-relancer')
admin.register('objectifs', AdminObjectifViewSet, basename='admin-objectif')
admin.register('demandes-versement', AdminDemandeVersementViewSet, basename='admin-demande-versement')
admin.register('materiel/articles', AdminArticleViewSet, basename='admin-materiel-article')
admin.register('materiel/stock', AdminStockViewSet, basename='admin-materiel-stock')
admin.register('materiel/mouvements', AdminMouvementViewSet, basename='admin-materiel-mouvement')
admin.register('materiel/ventes', AdminVenteViewSet, basename='admin-materiel-vente')

espace = DefaultRouter()
espace.include_root_view = False
espace.register('commissions', CommissionsEspaceViewSet, basename='espace-commission')
espace.register('releves', RelevesEspaceViewSet, basename='espace-releve')
espace.register('versements', VersementsEspaceViewSet, basename='espace-versement')
espace.register('agents', AgentsEspaceViewSet, basename='espace-agent')
espace.register('evenements', EvenementsEspaceViewSet, basename='espace-evenement')
espace.register('objectifs', ObjectifsEspaceViewSet, basename='espace-objectif')
espace.register('prospects', ProspectsEspaceViewSet, basename='espace-prospect')
espace.register('demandes-versement', DemandesVersementEspaceViewSet, basename='espace-demande-versement')
espace.register('materiel/catalogue', CatalogueEspaceViewSet, basename='espace-materiel-catalogue')
espace.register('materiel/stock', StockEspaceViewSet, basename='espace-materiel-stock')
espace.register('materiel/mouvements', MouvementsEspaceViewSet, basename='espace-materiel-mouvement')
espace.register('materiel/ventes', VentesEspaceViewSet, basename='espace-materiel-vente')

urlpatterns = [
    path('etat/', EtatView.as_view(), name='etat'),
    path('codes/<str:code>/verifier/', VerificationCodeView.as_view(), name='verifier-code'),
    path('moko/rappel/', RappelMokoMaterielView.as_view(), name='moko-rappel'),
    path('admin/reglages/', AdminReglagesView.as_view(), name='admin-reglages'),
    path('admin/soldes/', AdminSoldesView.as_view(), name='admin-soldes'),
    path('admin/tableau-de-bord/', AdminTableauDeBordView.as_view(), name='admin-tableau-de-bord'),
    path('admin/', include(admin.urls)),
    path('espace/moi/', MoiView.as_view(), name='espace-moi'),
    path('espace/etablissements/', EtablissementsView.as_view(), name='espace-etablissements'),
    path('espace/a-relancer/', ARelancerEspaceView.as_view(), name='espace-a-relancer'),
    path('espace/soldes/', SoldesEspaceView.as_view(), name='espace-soldes'),
    path('espace/tableau-de-bord/', TableauDeBordEspaceView.as_view(), name='espace-tableau-de-bord'),
    path('espace/code/', MonCodeView.as_view(), name='espace-code'),
    path('espace/codes/disponibilite/', DisponibiliteCodeView.as_view(), name='espace-code-disponible'),
    path('espace/inscriptions/', InscriptionVendeurView.as_view(), name='espace-inscriptions'),
    path('espace/', include(espace.urls)),
]
