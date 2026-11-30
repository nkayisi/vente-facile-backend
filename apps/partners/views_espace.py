"""
L'espace du réseau : `/api/v1/partners/espace/…`, pour le partenaire et l'agent.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CHACUN NE VOIT QUE CE QUI EST À LUI.                                         │
│                                                                              │
│ Le partenaire : ses établissements (ceux de ses agents compris), ce qu'il    │
│ gagne, ce qu'il doit à ses agents, ses agents. L'agent : ses établissements, │
│ ses commissions, ses versements, et JAMAIS un taux (`serializers_espace`).   │
│ Personne ne voit un montant de vente : seulement le niveau d'usage.          │
└──────────────────────────────────────────────────────────────────────────────┘

⚠ `ModuleActif` EN TÊTE, comme partout dans le module : éteint, l'espace
n'existe pour personne (404).
"""
from datetime import date

from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.api_mixins import ExportResponseMixin
from apps.core.bulk import bulk_update_rows

from . import codes as regles_codes, demandes, documents, objectifs, pilotage, prospects, relances, services, versements
from .evaluation import mois_de
from .journal import Acte, Role, consigner
from .lectures import RELATIONS_ORIGINE, avec_abonnement, avec_niveau_d_usage, soldes, tableau_des_soldes
from .models import (
    AgentTerms,
    Attribution,
    CommissionLine,
    FieldAgent,
    MonthlyObjective,
    MonthlyStatement,
    PartnerEvent,
    Prospect,
    PartnersSettings,
    Payout,
    PayoutRequest,
    ReferralCode,
)
from .permissions import ModuleActif
from .permissions_espace import AGENT, PARTENAIRE, TOUS, MembreDuReseau, contrat_echu
from .refus import Refus
from .tri import FILTRES, trier
from .views_admin_argent import _uuid_ou_none
from .serializers_admin import MotifSerializer
from .serializers_argent import DemanderVersementSerializer, ReglerDemandeSerializer
from .serializers_espace import (
    AgentDuPartenaireSerializer,
    AgentEspaceCreateSerializer,
    AgentEspaceUpdateSerializer,
    CodeEspaceSerializer,
    CommissionEspaceSerializer,
    EvenementSerializer,
    InscriptionVendeurSerializer,
    PartSerializer,
    ProspectSaisieSerializer,
    ProspectSerializer,
    ReleveEspaceSerializer,
    VersementEspaceCreateSerializer,
    VersementEspaceSerializer,
)

GARDES = [ModuleActif, IsAuthenticated, MembreDuReseau]
SANS_SUPPRESSION = ['get', 'post', 'patch', 'head', 'options']
SEUL_PARTENAIRE = frozenset({PARTENAIRE})


def _role(membre):
    return Role.PARTENAIRE if membre.role == PARTENAIRE else Role.AGENT


def _code_de(membre):
    code = services.code_vivant(partenaire=membre.partenaire, agent=membre.agent)
    if code is None:
        return None
    return {'code': code.code, 'used': code.first_used_at is not None, 'is_custom': code.is_custom}


def _ses_rattachements(membre):
    if membre.role == PARTENAIRE:
        return Attribution.objects.filter(partner=membre.partenaire)
    return Attribution.objects.filter(agent=membre.agent)


def _ses_lignes(membre):
    if membre.role == PARTENAIRE:
        return CommissionLine.objects.filter(creditor_partner=membre.partenaire)
    return CommissionLine.objects.filter(creditor_agent=membre.agent)


class MoiView(APIView):
    permission_classes = GARDES
    roles_par_action = {'get': TOUS}

    def get(self, request):
        m = request.membre
        compte = m.titulaire.user
        reponse = {
            'role': m.role,
            'name': str(m.titulaire),
            'email': compte.email,
            'phone': compte.phone or '',
            'zone': m.titulaire.zone,
            'code': _code_de(m),
            'referrals_open': PartnersSettings.courants().new_referrals_open,
            'read_only': contrat_echu(m),
            'unread_events': PartnerEvent.objects.filter(recipient=compte, read_at__isnull=True).count(),
        }
        if m.role == PARTENAIRE:
            conditions = services.conditions_courantes(m.partenaire)
            reponse['contract'] = {
                'rate': None if conditions.rate is None else str(conditions.rate),
                'equipment_rate': None if conditions.equipment_rate is None else str(conditions.equipment_rate),
                'start': conditions.contract_start, 'end': conditions.contract_end,
            } if conditions else None
        else:
            reponse['partner'] = {'name': str(m.agent.partner)} if m.agent.partner_id else None
        return Response(reponse)


class TableauDeBordEspaceView(APIView):
    """L'accueil du partenaire ou de l'agent : `?periode=30j|3m|12m`.

    ⚠ L'agent reçoit `pilotage.tableau_agent`, dont les clés sont figées par un
    test : ni taux, ni assiette, ni part, ni encaissé.
    """

    permission_classes = GARDES
    roles_par_action = {'get': TOUS}

    def get(self, request):
        from .views_admin_pilotage import periode_demandee

        m = request.membre
        periode = periode_demandee(request)
        if m.role == PARTENAIRE:
            return Response(pilotage.tableau_partenaire(m.partenaire, periode, timezone.localdate()))
        return Response(pilotage.tableau_agent(m.agent, periode))


class ARelancerEspaceView(APIView):
    """Mes boutiques à relancer (essai qui finit, retard, inactivité), les plus urgentes d'abord.

    ⚠ Pas de montant : la raison et l'usage suffisent pour savoir quoi faire.
    """

    permission_classes = GARDES
    roles_par_action = {'get': TOUS}

    def get(self, request):
        m = request.membre
        aujourdhui = timezone.localdate()
        raison = request.query_params.get('raison')
        if raison and raison not in relances.RAISONS:
            raise Refus(f"Raison inconnue. Choisissez parmi : {', '.join(relances.RAISONS)}.", 'raison_inconnue')
        qs = relances.annoter(_ses_rattachements(m), aujourdhui).select_related('organization', 'agent__user')
        if raison:
            qs = qs.filter(**{relances.CHAMP_DE_RAISON[raison]: True})
        qs = trier(qs, request, relances.TRIS, relances.TRI_DEFAUT)
        return Response([
            relances.ligne(a, avec_titulaire=False, avec_agent=m.role == PARTENAIRE, aujourdhui=aujourdhui) for a in qs
        ])


class EtablissementsView(APIView):
    """Les établissements amenés : leur fiche, leur plan, leur usage, ce qu'ils rapportent."""

    permission_classes = GARDES
    roles_par_action = {'get': TOUS}
    tris = {
        'depuis': ('valid_from',),
        'nom': ('organization__name',),
        'jours_actifs': ('jours_actifs_30j',),
        'derniere_vente': ('derniere_vente',),
    }

    def get(self, request):
        m = request.membre
        p = request.query_params
        base = _ses_rattachements(m).select_related('organization', 'agent__user')
        terme = (p.get('q') or '').strip()
        if terme:
            base = base.filter(Q(organization__name__icontains=terme) | Q(organization__city__icontains=terme))
        if p.get('ouvert') in ('true', '1'):
            # Les seules boutiques qu'on peut encore choisir comme acheteuse d'un appareil.
            base = base.filter(valid_to__isnull=True)
        if m.role == PARTENAIRE and p.get('agent'):
            base = base.filter(agent__isnull=True) if p['agent'] == 'moi' else base.filter(agent_id=_uuid_ou_none(p['agent']))
        qs = avec_abonnement(avec_niveau_d_usage(base))
        if p.get('statut') == 'aucun':
            qs = qs.filter(abonnement_statut__isnull=True)
        elif p.get('statut'):
            qs = qs.filter(abonnement_statut=p['statut'])
        qs = trier(qs, request, self.tris, ('-valid_from',))
        gains = {}
        # ⚠ Les seules lignes d'ABONNEMENT : une vente de matériel n'a pas de
        # rattachement, et ne dit pas ce qu'une boutique a rapporté.
        abonnements = _ses_lignes(m).filter(origin=CommissionLine.Origin.SUBSCRIPTION)
        for rangee in abonnements.values('evaluation__attribution__organization_id', 'currency').annotate(
            t=Sum('amount'),
        ):
            gains.setdefault(str(rangee['evaluation__attribution__organization_id']), []).append(
                {'currency': rangee['currency'], 'amount': str(rangee['t'])},
            )
        lignes = []
        for a in qs:
            o = a.organization
            ligne = {
                'id': str(a.pk),
                'organization': {
                    'id': str(o.pk), 'name': o.name, 'city': o.city or '', 'phone': o.phone or '',
                    'created_at': o.created_at,
                },
                'since': a.valid_from,
                'is_open': a.valid_to is None,
                'subscription': {'status': a.abonnement_statut, 'plan': a.abonnement_plan}
                if a.abonnement_statut else None,
                'usage': {'active_days_30': a.jours_actifs_30j, 'last_sale': a.derniere_vente},
                'earned': gains.get(str(o.pk), []),
            }
            if m.role == PARTENAIRE:
                ligne['agent'] = {'id': str(a.agent_id), 'name': str(a.agent)} if a.agent_id else None
            lignes.append(ligne)
        return Response(lignes)


class CommissionsEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = CommissionEspaceSerializer
    roles_par_action = {'list': TOUS}
    filter_backends = FILTRES
    # ⚠ Jamais `rate` ni `basis` : un agent ne trie pas sur ce qu'il ne voit pas.
    tris = {'cree': ('created_at',), 'mois': ('month', 'created_at'), 'montant': ('amount',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        m = self.request.membre
        qs = _ses_lignes(m)
        # Le partenaire voit aussi ce qu'il DOIT à ses agents (`?sens=du`).
        if m.role == PARTENAIRE and self.request.query_params.get('sens') == 'du':
            qs = CommissionLine.objects.filter(debtor_partner=m.partenaire)
        return qs.select_related(
            *RELATIONS_ORIGINE, 'creditor_partner__user', 'creditor_agent__user',
        ).order_by('-created_at')

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'role': self.request.membre.role}


class SoldesEspaceView(APIView):
    """Mon reste dû, par devise ; pour un partenaire, aussi ce qu'il doit à chacun de ses agents."""

    permission_classes = GARDES
    roles_par_action = {'get': TOUS}

    def get(self, request):
        m = request.membre
        reponse = {'mine': soldes(partenaire=m.partenaire, agent=m.agent)}
        if m.role == PARTENAIRE:
            tableau = tableau_des_soldes(
                CommissionLine.objects.filter(debtor_partner=m.partenaire),
                Payout.objects.filter(debtor_partner=m.partenaire, cancelled_at__isnull=True),
            )
            agents = {str(a.pk): a for a in m.partenaire.agents.select_related('user')}
            reponse['owed_to_agents'] = [
                {'agent': {'id': ident, 'name': str(agents[ident])}, 'balances': valeurs}
                for (genre, ident), valeurs in tableau.items() if genre == 'agent' and ident in agents
            ]
        return Response(reponse)


def _mois_demande(brut):
    """« 2026-10 » ou « 2026-10-01 » devient le 1er du mois ; illisible : ``None``."""
    try:
        annee, mois = (int(x) for x in (brut or '').strip().split('-')[:2])
        return date(annee, mois, 1)
    except (TypeError, ValueError):
        return None


class RelevesEspaceViewSet(ExportResponseMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = ReleveEspaceSerializer
    # Lire son relevé reste permis après la fin du contrat : c'est une LECTURE.
    roles_par_action = {'list': TOUS, 'export': TOUS}
    filter_backends = FILTRES
    tris = {'mois': ('month',), 'cloture': ('closed_at',)}
    tri_defaut = ('-month',)

    def get_queryset(self):
        m = self.request.membre
        filtre = {'creditor_partner': m.partenaire} if m.role == PARTENAIRE else {'creditor_agent': m.agent}
        return MonthlyStatement.objects.filter(**filtre).select_related(
            'creditor_partner__user', 'creditor_agent__user',
        )

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        """Le relevé d'un mois CLOS, en PDF, classeur ou CSV (``?month=AAAA-MM``).

        ⚠ Un mois en cours n'a pas de relevé : ses chiffres bougent encore, et un
        papier qui changerait d'un jour à l'autre ne prouverait rien.
        """
        fmt = self.get_export_format(request)
        mois = _mois_demande(request.query_params.get('month'))
        if mois is None:
            raise Refus('Choisissez le mois du relevé (AAAA-MM).', 'mois_requis')
        if mois >= mois_de(timezone.now()):
            raise Refus(
                "Ce mois n'est pas encore clos : son relevé sera prêt le 1er du mois suivant.",
                'mois_non_clos',
            )
        m = request.membre
        releves = list(self.get_queryset().filter(month=mois))
        if not releves:
            raise Refus("Aucun relevé pour ce mois : rien n'a bougé et rien ne restait dû.", 'introuvable', statut=404)
        lignes, saisis, annules = versements.mouvements_du_mois(
            partenaire=m.partenaire if m.role == PARTENAIRE else None,
            agent=m.agent if m.role != PARTENAIRE else None,
            devises=[r.currency for r in releves], mois=mois,
        )
        lignes = lignes.select_related(*RELATIONS_ORIGINE)
        titulaire = m.partenaire if m.role == PARTENAIRE else m.agent
        spec = documents.releve(
            titulaire=str(titulaire), mois=mois, releves=releves, lignes=lignes, versements=saisis,
            annules=annules, voit_l_assiette=m.role == PARTENAIRE,
        )
        return self.render_export(spec, f'releve-parrainage-{mois:%Y-%m}', fmt)


class VersementsEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = VersementEspaceSerializer
    roles_par_action = {'list': TOUS, 'create': SEUL_PARTENAIRE, 'annuler': SEUL_PARTENAIRE}
    #: Ce qu'il doit à ses agents reste dû après la fin de son contrat.
    ecriture_apres_contrat = ('create', 'annuler')
    filter_backends = FILTRES
    tris = {'date': ('paid_on', 'created_at'), 'montant': ('amount',)}
    tri_defaut = ('-paid_on', '-created_at')

    def get_queryset(self):
        m = self.request.membre
        if m.role == PARTENAIRE:
            # `?sens=recus` : ce que Vente Facile m'a versé ; `?sens=verses` : ce que
            # j'ai versé à mes agents. Sans `sens`, les deux.
            sens = self.request.query_params.get('sens')
            if sens == 'recus':
                qs = Payout.objects.filter(creditor_partner=m.partenaire)
            elif sens == 'verses':
                qs = Payout.objects.filter(debtor_partner=m.partenaire)
            else:
                qs = Payout.objects.filter(Q(creditor_partner=m.partenaire) | Q(debtor_partner=m.partenaire))
        else:
            qs = Payout.objects.filter(creditor_agent=m.agent)
        return qs.select_related('creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user')

    def create(self, request, *args, **kwargs):
        corps = VersementEspaceCreateSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = corps.validated_data
        agent = request.membre.partenaire.agents.filter(pk=d['agent']).first()
        if agent is None:
            raise Refus('Agent introuvable.', 'introuvable', statut=404)
        versement = versements.enregistrer_versement(
            agent=agent, montant=d['amount'], devise=d['currency'], paye_le=d['paid_on'],
            moyen=d.get('method', ''), reference=d.get('reference', ''), note=d.get('note', ''),
            par=request.user, role=Role.PARTENAIRE, request=request,
        )
        return Response(VersementEspaceSerializer(versement).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def annuler(self, request, pk=None):
        motif = MotifSerializer(data=request.data)
        motif.is_valid(raise_exception=True)
        versement = versements.annuler_versement(
            self.get_object(), motif=motif.validated_data['reason'], par=request.user,
            role=Role.PARTENAIRE, request=request,
        )
        return Response(VersementEspaceSerializer(versement).data)


class DemandesVersementEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les demandes de versement de l'espace.

    Chacun demande ce qui lui est dû et peut annuler sa demande en attente. Le
    partenaire répond aux demandes de SES agents (`?sens=a_regler`) : il les règle
    par un versement, ou les refuse en disant pourquoi.

    ⚠ Tout reste ouvert après la fin du contrat : ce qui est dû reste dû.
    """

    permission_classes = GARDES
    http_method_names = ['get', 'post', 'head', 'options']
    roles_par_action = {
        'list': TOUS, 'create': TOUS, 'annuler': TOUS, 'regler': SEUL_PARTENAIRE, 'refuser': SEUL_PARTENAIRE,
    }
    ecriture_apres_contrat = ('create', 'annuler', 'regler', 'refuser')
    filter_backends = FILTRES
    tris = demandes.TRIS
    tri_defaut = demandes.TRI_DEFAUT

    def get_queryset(self):
        m = self.request.membre
        qs = PayoutRequest.objects.select_related(
            'creditor_partner__user', 'creditor_agent__user', 'debtor_partner__user',
        )
        if self.action != 'list':
            if m.role != PARTENAIRE:
                return qs.filter(creditor_agent=m.agent)
            return qs.filter(Q(creditor_partner=m.partenaire) | Q(debtor_partner=m.partenaire))
        if m.role != PARTENAIRE:
            qs = qs.filter(creditor_agent=m.agent)
        elif self.request.query_params.get('sens') == 'a_regler':
            qs = qs.filter(debtor_partner=m.partenaire)
        else:
            qs = qs.filter(creditor_partner=m.partenaire)
        statut = self.request.query_params.get('statut')
        if statut:
            if statut not in PayoutRequest.Status.values:
                raise Refus('Statut inconnu.', 'statut_inconnu')
            qs = qs.filter(status=statut)
        return qs

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(demandes.lignes(page))

    def create(self, request, *args, **kwargs):
        corps = DemanderVersementSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = corps.validated_data
        m = request.membre
        demande = demandes.demander(
            membre=m, devise=d['currency'], montant=d.get('amount'), note=d.get('note', ''),
            par=request.user, role=_role(m), request=request,
        )
        return Response(demandes.lignes([demande])[0], status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def annuler(self, request, pk=None):
        m = request.membre
        demande = demandes.annuler_demande(self.get_object(), membre=m, par=request.user, role=_role(m), request=request)
        return Response(demandes.lignes([demande])[0])

    @action(detail=True, methods=['post'])
    def regler(self, request, pk=None):
        corps = ReglerDemandeSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = corps.validated_data
        demande = demandes.regler(
            self.get_object(), par=request.user, role=Role.PARTENAIRE, paye_le=d['paid_on'],
            montant=d.get('amount'), moyen=d.get('method', ''), reference=d.get('reference', ''),
            note=d.get('note', ''), request=request,
        )
        return Response(demandes.lignes([demande])[0])

    @action(detail=True, methods=['post'])
    def refuser(self, request, pk=None):
        demande = demandes.refuser(
            self.get_object(), motif=request.data.get('reason', ''), par=request.user, role=Role.PARTENAIRE,
            request=request,
        )
        return Response(demandes.lignes([demande])[0])


class AgentsEspaceViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet,
):
    """Les agents du partenaire. ⚠ Un agent ne change jamais de partenaire."""

    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = AgentDuPartenaireSerializer
    roles_par_action = {
        'list': SEUL_PARTENAIRE, 'retrieve': SEUL_PARTENAIRE, 'create': SEUL_PARTENAIRE,
        'partial_update': SEUL_PARTENAIRE, 'part': SEUL_PARTENAIRE, 'code': SEUL_PARTENAIRE,
        'desactiver': SEUL_PARTENAIRE,
    }

    filter_backends = FILTRES
    tris = {'nom': ('user__last_name', 'user__first_name'), 'cree': ('created_at',), 'boutiques': ('boutiques_count',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        ouvertes = (
            Attribution.objects.filter(agent=OuterRef('pk'), valid_to__isnull=True)
            .order_by().values('agent').annotate(n=Count('pk')).values('n')
        )
        qs = services.precharger_codes_et_conditions(
            self.request.membre.partenaire.agents.select_related('user'), AgentTerms,
        ).annotate(boutiques_count=Coalesce(Subquery(ouvertes), Value(0)))
        p = self.request.query_params
        terme = (p.get('q') or '').strip()
        if terme:
            qs = qs.filter(
                Q(user__first_name__icontains=terme) | Q(user__last_name__icontains=terme)
                | Q(zone__icontains=terme) | Q(codes__code__icontains=terme, codes__retired_at__isnull=True)
            ).distinct()
        if p.get('etat') == 'actif':
            qs = qs.filter(deactivated_at__isnull=True, suspended_with_partner=False)
        elif p.get('etat') == 'inactif':
            qs = qs.filter(Q(deactivated_at__isnull=False) | Q(suspended_with_partner=True))
        return qs.order_by('-created_at')

    def _detail(self, agent, **extra):
        agent = self.get_queryset().get(pk=agent.pk)
        return {**AgentDuPartenaireSerializer(agent).data, **extra}

    def create(self, request, *args, **kwargs):
        corps = AgentEspaceCreateSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = dict(corps.validated_data)
        versement = {c: d.pop(c) for c in list(d) if c in services.CHAMPS_VERSEMENT}
        agent, mot = services.creer_agent(
            partenaire=request.membre.partenaire, par=request.user, role=Role.PARTENAIRE,
            request=request, email=d['email'], first_name=d['first_name'], last_name=d['last_name'],
            phone=d.get('phone', ''), zone=d.get('zone', ''), rate=d['share'],
            equipment_rate=d['equipment_share'],
            code=d.get('code', ''), versement=versement,
        )
        return Response(self._detail(agent, temporary_password=mot), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        agent = self.get_object()
        corps = AgentEspaceUpdateSerializer(instance=agent, data=request.data, partial=True)
        corps.is_valid(raise_exception=True)
        services.modifier_agent(agent, dict(corps.validated_data), par=request.user, role=Role.PARTENAIRE, request=request)
        return Response(self._detail(agent))

    @action(detail=True, methods=['post'])
    def part(self, request, pk=None):
        agent = self.get_object()
        corps = PartSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        parts = corps.validated_data
        demandees = {cible: parts[source] for source, cible in (('share', 'rate'), ('equipment_share', 'equipment_rate'))
                     if source in parts}
        services.nouvelles_conditions_agent(
            agent, **demandees, par=request.user, role=Role.PARTENAIRE, request=request,
        )
        return Response(self._detail(agent))

    @action(detail=True, methods=['post'])
    def code(self, request, pk=None):
        agent = self.get_object()
        corps = CodeEspaceSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        services.poser_code(
            agent=agent, saisie=corps.validated_data.get('code', ''), par=request.user,
            role=Role.PARTENAIRE, request=request,
        )
        return Response(self._detail(agent))

    @action(detail=True, methods=['post'])
    def desactiver(self, request, pk=None):
        agent = self.get_object()
        motif = MotifSerializer(data=request.data)
        motif.is_valid(raise_exception=True)
        services.desactiver_agent(
            agent, motif=motif.validated_data['reason'], par=request.user, role=Role.PARTENAIRE, request=request,
        )
        return Response(self._detail(agent))


class MonCodeView(APIView):
    """Changer SON code, tant qu'aucun établissement ne l'a employé."""

    permission_classes = GARDES
    roles_par_action = {'post': TOUS}

    def post(self, request):
        m = request.membre
        corps = CodeEspaceSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        services.poser_code(
            partenaire=m.partenaire, agent=m.agent, saisie=corps.validated_data.get('code', ''),
            par=request.user, role=_role(m), request=request,
        )
        return Response({'code': _code_de(m)})


class DisponibiliteCodeView(APIView):
    """Un code choisi est-il libre ? Réponse, jamais erreur."""

    permission_classes = GARDES
    roles_par_action = {'get': TOUS}

    def get(self, request):
        saisie = request.query_params.get('code', '')
        try:
            regles_codes.valider_choisi(saisie)
        except regles_codes.CodeInvalide as exc:
            return Response({'disponible': False, 'motif': 'code_invalide', 'message': str(exc)})
        pris = ReferralCode.objects.filter(key=regles_codes.cle(saisie)).exists()
        return Response({
            'disponible': not pris,
            'code': regles_codes.affichage(saisie),
            'motif': 'code_pris' if pris else '',
            'message': 'Ce code est déjà pris.' if pris else '',
        })


class InscriptionVendeurView(APIView):
    """Inscrire un vendeur et sa boutique, rattachée à MON code.

    Le mot de passe provisoire est rendu UNE fois ; le vendeur le change à sa
    première connexion. ⚠ L'agent ne garde AUCUN accès à la boutique.
    """

    permission_classes = GARDES
    roles_par_action = {'post': TOUS}

    def post(self, request):
        # ⚠ UNE transaction : une inscription qui échoue ne laisse ni compte, ni
        # prospect marqué « inscrit ».
        with transaction.atomic():
            return self._inscrire(request)

    def _inscrire(self, request):
        from apps.users.inscription import creer_compte_et_etablissement

        from .comptes import mot_de_passe_provisoire
        from .models import Attribution as A

        m = request.membre
        if not PartnersSettings.courants().new_referrals_open:
            raise Refus(
                'Les nouveaux parrainages sont fermés pour le moment : aucune inscription ne part de l’espace.',
                'saisie_fermee', statut=403,
            )
        code = services.code_vivant(partenaire=m.partenaire, agent=m.agent)
        if code is None:
            raise Refus("Vous n'avez pas de code : demandez-en un.", 'sans_code')
        corps = InscriptionVendeurSerializer(data=request.data)
        corps.is_valid(raise_exception=True)
        d = corps.validated_data
        # Le prospect est verrouillé et contrôlé AVANT la création du compte.
        prospect = None
        if request.data.get('prospect'):
            prospect = prospects.verrouiller_pour_conversion(_uuid_ou_none(request.data['prospect']), membre=m)
        mot = mot_de_passe_provisoire()
        source = A.Source.AGENT_REGISTRATION if m.role == AGENT else A.Source.PARTNER_REGISTRATION
        vendeur = creer_compte_et_etablissement(
            compte={
                'email': d['email'], 'first_name': d['first_name'], 'last_name': d['last_name'], 'phone': d['phone'],
            },
            mot_de_passe=mot,
            etablissement={
                'name': d['organization_name'], 'business_type': d['business_type'],
                # Le numéro du vendeur sert de téléphone de départ à la boutique.
                'phone': d['phone'], 'currency': d['currency'], 'country': d['country'],
            },
            doit_changer=True,
            extension={'referral_code': code.code},
            source=source,
        )
        organisation = vendeur.memberships.select_related('organization').first().organization
        rattachee = A.objects.filter(organization=organisation, valid_to__isnull=True).exists()
        consigner(
            acteur=request.user, role=_role(m), action=Acte.INSCRIPTION_VENDEUR, cible_type='organization',
            cible=organisation, apres={'vendeur': vendeur.email, 'rattachee': rattachee}, request=request,
        )
        if prospect is not None:
            prospects.convertir(prospect, organisation, par=request.user, role=_role(m), request=request)
        return Response({
            'organization': {'id': str(organisation.pk), 'name': organisation.name},
            'vendor': {'email': vendeur.email, 'name': vendeur.full_name},
            'temporary_password': mot,
            'attached': rattachee,
        }, status=status.HTTP_201_CREATED)


class EvenementsEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = GARDES
    http_method_names = SANS_SUPPRESSION
    serializer_class = EvenementSerializer
    roles_par_action = {'list': TOUS, 'lire': TOUS}
    #: Marquer lu n'engage rien : ouvert même après la fin du contrat.
    ecriture_apres_contrat = ('lire',)
    filter_backends = FILTRES
    tris = {'cree': ('created_at',)}
    tri_defaut = ('-created_at',)

    def get_queryset(self):
        return PartnerEvent.objects.filter(recipient=self.request.user)

    @action(detail=False, methods=['post'])
    def lire(self, request):
        qs = self.get_queryset().filter(read_at__isnull=True)
        ids = request.data.get('ids')
        if isinstance(ids, list) and ids:
            qs = qs.filter(pk__in=ids)
        nombre = bulk_update_rows(qs, read_at=timezone.now())
        return Response({'read': nombre})


class ObjectifsEspaceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Les objectifs : l'agent lit les siens ; le partenaire lit les siens et ceux
    de ses agents (`?agent=`), et fixe ceux de ses agents.

    ⚠ Un partenaire ne fixe pas son PROPRE objectif : c'est l'administration.
    """

    permission_classes = GARDES
    http_method_names = ['get', 'post', 'head', 'options']
    roles_par_action = {'list': TOUS, 'create': SEUL_PARTENAIRE}
    filter_backends = FILTRES
    tris = objectifs.TRIS
    tri_defaut = objectifs.TRI_DEFAUT

    def get_queryset(self):
        m = self.request.membre
        qs = MonthlyObjective.objects.select_related('partner__user', 'agent__user')
        if m.role == PARTENAIRE:
            qs = qs.filter(Q(partner=m.partenaire) | Q(agent__partner=m.partenaire))
            agent = self.request.query_params.get('agent')
            if agent == 'moi':
                qs = qs.filter(partner=m.partenaire)
            elif agent:
                qs = qs.filter(agent_id=_uuid_ou_none(agent))
        else:
            qs = qs.filter(agent=m.agent)
        mois = self.request.query_params.get('month')
        if mois:
            lu = objectifs.lire_mois(mois)
            if lu is None:
                raise Refus('Mois illisible (AAAA-MM).', 'mois_illisible')
            qs = qs.filter(month=lu)
        return qs

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(objectifs.lignes(list(page)))

    def create(self, request, *args, **kwargs):
        d = request.data
        agent = request.membre.partenaire.agents.select_related('user').filter(pk=_uuid_ou_none(d.get('agent'))).first()
        if agent is None:
            raise Refus('Agent introuvable.', 'introuvable', statut=404)
        objectif = objectifs.fixer_objectif(
            agent=agent, mois=d.get('month'), inscrites=d.get('shops_registered', 0),
            payantes=d.get('shops_paying', 0), par=request.user, role=Role.PARTENAIRE, request=request,
        )
        return Response(objectifs.lignes([objectif])[0], status=status.HTTP_201_CREATED)


class ProspectsEspaceViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Le carnet de prospects : chacun le sien ; le partenaire lit aussi ceux de ses agents.

    Filtres : `q` (boutique, contact, téléphone, quartier), `statut`, `a_revoir=1`
    (ouverts dont la date de relance est arrivée), et pour le partenaire `agent`
    (`moi` pour les siens). ⚠ Pas de suppression : un prospect perdu se marque perdu.
    """

    permission_classes = GARDES
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    serializer_class = ProspectSerializer
    roles_par_action = {
        'list': TOUS, 'retrieve': TOUS, 'create': TOUS, 'partial_update': TOUS,
    }
    filter_backends = FILTRES
    tris = prospects.TRIS
    tri_defaut = prospects.TRI_DEFAUT

    def get_queryset(self):
        m = self.request.membre
        p = self.request.query_params
        qs = prospects.du_titulaire(m).select_related('partner__user', 'agent__user', 'converted_organization')
        if p.get('q'):
            t = p['q'].strip()
            qs = qs.filter(
                Q(shop_name__icontains=t) | Q(contact_name__icontains=t) | Q(phone__icontains=t)
                | Q(area__icontains=t) | Q(city__icontains=t)
            )
        statut = p.get('statut')
        if statut:
            if statut not in Prospect.Status.values:
                raise Refus('Statut inconnu.', 'statut_inconnu')
            qs = qs.filter(status=statut)
        if p.get('a_revoir') in ('1', 'true'):
            qs = prospects.a_revoir(qs)
        if m.role == PARTENAIRE and p.get('agent'):
            qs = qs.filter(partner=m.partenaire) if p['agent'] == 'moi' else qs.filter(agent_id=_uuid_ou_none(p['agent']))
        return qs

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'membre': self.request.membre}

    def create(self, request, *args, **kwargs):
        saisie = ProspectSaisieSerializer(data=request.data)
        saisie.is_valid(raise_exception=True)
        prospect = prospects.creer(
            membre=request.membre, donnees=saisie.validated_data, par=request.user, role=_role(request.membre),
            request=request,
        )
        return Response(self.get_serializer(prospect).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        saisie = ProspectSaisieSerializer(data=request.data, partial=True)
        saisie.is_valid(raise_exception=True)
        prospect = prospects.modifier(
            self.get_object(), membre=request.membre, donnees=saisie.validated_data, par=request.user,
            role=_role(request.membre), request=request,
        )
        return Response(self.get_serializer(prospect).data)
