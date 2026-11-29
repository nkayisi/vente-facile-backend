"""
Le carnet de prospects : chacun le sien, une conversion dans la transaction de
l'inscription, et rien que des comptes pour l'administration.
"""
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.organizations.models import Organization
from apps.partners.models import Prospect
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, jour

User = get_user_model()
BASE = '/api/v1/partners/espace/prospects/'
INSCRIRE = '/api/v1/partners/espace/inscriptions/'


def _vendeur(**extra):
    corps = {
        'email': f'vendeur-{uuid.uuid4().hex[:6]}@vf.test', 'first_name': 'Mama', 'last_name': 'Ngalula',
        'phone': '0991112233', 'organization_name': 'Alimentation Ngalula', 'organization_phone': '0991112233',
        'business_type': 'boutique', 'currency': 'CDF', 'country': 'RDC', 'city': 'Kinshasa',
    }
    corps.update(extra)
    return corps


class _Prospects(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        for compte in (self.partenaire.user, self.agent.user, self.direct.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])

    def en(self, compte):
        client = APIClient()
        client.force_authenticate(user=compte)
        return client

    def noter(self, compte, **corps):
        corps.setdefault('shop_name', 'Boutique Mama')
        return self.en(compte).post(BASE, corps, format='json')


class CarnetTests(_Prospects):
    def test_l_agent_note_un_prospect_et_le_relit(self):
        r = self.noter(self.agent.user, phone='0812345678', follow_up_on=jour(2).isoformat())
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data['is_mine'])
        self.assertEqual(r.data['owner']['type'], 'agent')

    def test_sans_nom_c_est_refuse(self):
        r = self.noter(self.agent.user, shop_name='  ')
        self.assertEqual((r.status_code, r.data['code']), (400, 'nom_requis'))

    def test_inscrit_ne_se_pose_pas_a_la_main(self):
        r = self.noter(self.agent.user, status='converted')
        self.assertEqual((r.status_code, r.data['code']), (400, 'statut_reserve'))
        pid = self.noter(self.agent.user).data['id']
        r = self.en(self.agent.user).patch(f'{BASE}{pid}/', {'status': 'converted'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'statut_reserve'))

    def test_deux_agents_ne_se_voient_pas(self):
        pid = self.noter(self.agent.user).data['id']
        self.assertEqual(self.en(self.direct.user).get(f'{BASE}{pid}/').status_code, 404)
        self.assertEqual(self.en(self.direct.user).get(BASE).data['count'], 0)

    def test_le_partenaire_lit_ceux_de_ses_agents_sans_les_modifier(self):
        pid = self.noter(self.agent.user).data['id']
        r = self.en(self.partenaire.user).get(BASE)
        self.assertEqual(r.data['count'], 1)
        self.assertFalse(r.data['results'][0]['is_mine'])
        r = self.en(self.partenaire.user).patch(f'{BASE}{pid}/', {'note': 'Passé mardi'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (403, 'prospect_d_un_agent'))

    def test_a_revoir_garde_les_ouverts_dont_la_date_est_arrivee(self):
        self.noter(self.agent.user, shop_name='Hier', follow_up_on=jour(-1).isoformat())
        self.noter(self.agent.user, shop_name='Demain', follow_up_on=jour(1).isoformat())
        self.noter(self.agent.user, shop_name='Perdu', follow_up_on=jour(-1).isoformat(), status='lost')
        noms = [p['shop_name'] for p in self.en(self.agent.user).get(BASE, {'a_revoir': '1'}).data['results']]
        self.assertEqual(noms, ['Hier'])
        r = self.en(self.agent.user).get('/api/v1/partners/espace/tableau-de-bord/')
        self.assertEqual(r.data['prospects'], {'open': 2, 'to_follow_up': 1})


class ConversionTests(_Prospects):
    def test_l_inscription_convertit_le_prospect(self):
        pid = self.noter(self.agent.user).data['id']
        r = self.en(self.agent.user).post(INSCRIRE, _vendeur(prospect=pid), format='json')
        self.assertEqual(r.status_code, 201, r.data)
        p = Prospect.objects.get(pk=pid)
        self.assertEqual(p.status, 'converted')
        self.assertEqual(str(p.converted_organization_id), r.data['organization']['id'])

    def test_une_inscription_qui_echoue_ne_convertit_rien(self):
        pid = self.noter(self.agent.user).data['id']
        avant = Organization.objects.count()
        # Une panne APRÈS la création du compte et de la boutique : le gestionnaire
        # d'erreurs du projet en fait une réponse 500, après le retour en arrière.
        with mock.patch('apps.partners.prospects.convertir', side_effect=RuntimeError('panne')):
            r = self.en(self.agent.user).post(INSCRIRE, _vendeur(prospect=pid), format='json')
        self.assertEqual(r.status_code, 500)
        # La boutique n'est pas créée non plus : tout est dans la même transaction.
        self.assertEqual(Organization.objects.count(), avant)
        self.assertEqual(Prospect.objects.get(pk=pid).status, 'new')

    def test_un_prospect_ne_se_convertit_qu_une_fois(self):
        pid = self.noter(self.agent.user).data['id']
        self.en(self.agent.user).post(INSCRIRE, _vendeur(prospect=pid), format='json')
        avant = Organization.objects.count()
        r = self.en(self.agent.user).post(INSCRIRE, _vendeur(prospect=pid), format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'prospect_converti'))
        # Le refus tombe AVANT la création du compte.
        self.assertEqual(Organization.objects.count(), avant)

    def test_le_prospect_d_un_autre_ne_se_convertit_pas(self):
        pid = self.noter(self.agent.user).data['id']
        r = self.en(self.direct.user).post(INSCRIRE, _vendeur(prospect=pid), format='json')
        self.assertEqual(r.status_code, 404)

    def test_un_prospect_converti_est_fige(self):
        pid = self.noter(self.agent.user).data['id']
        self.en(self.agent.user).post(INSCRIRE, _vendeur(prospect=pid), format='json')
        r = self.en(self.agent.user).patch(f'{BASE}{pid}/', {'note': 'x'}, format='json')
        self.assertEqual((r.status_code, r.data['code']), (400, 'prospect_converti'))


class AdministrationTests(_Prospects):
    def test_l_administration_ne_voit_que_des_comptes(self):
        racine = User.objects.create_user(email=f'r-{uuid.uuid4().hex[:5]}@pr.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        support = User.objects.create_user(email=f's-{uuid.uuid4().hex[:5]}@pr.test', password='x')
        PlatformAdminService.grant(support, PlatformRole.SUPPORT, granted_by=racine)
        self.noter(self.agent.user, shop_name='Secret de terrain')
        self.noter(self.agent.user, shop_name='Autre', status='lost')
        r = self.en(support).get('/api/v1/partners/admin/tableau-de-bord/', {'partner': str(self.partenaire.pk)})
        self.assertEqual(r.data['prospects'], {'created': 2, 'converted': 0, 'lost': 1, 'conversion': 0.0})
        self.assertNotIn('Secret de terrain', str(r.data))

    def test_un_prospect_d_avant_la_periode_n_est_pas_compte(self):
        self.noter(self.agent.user)
        Prospect.objects.update(created_at=timezone.now() - timedelta(days=60))
        from apps.partners import prospects

        self.assertEqual(
            prospects.comptes(Prospect.objects.all(), depuis=timezone.now() - timedelta(days=30))['created'], 0,
        )
