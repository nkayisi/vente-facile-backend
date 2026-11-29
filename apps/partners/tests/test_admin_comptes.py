"""
L'administration du réseau : partenaires, agents, codes, conditions, fermetures.

Rôles BORNÉS : le support (lecture seule) est éprouvé à côté du
super-administrateur, et la fermeture d'un compte l'est par de VRAIS jetons.
"""
import shutil
import tempfile
from datetime import date

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.partners import services
from apps.partners.journal import Role
from apps.partners.models import (
    FieldAgent,
    JournalEntry,
    Partner,
    PartnerTerms,
    ReferralCode,
)
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage

User = get_user_model()

BASE = '/api/v1/partners/admin'


def _compte(email, prenom='Pre', nom='Nom'):
    return User.objects.create_user(email=email, password='Mot-de-passe-9x', first_name=prenom, last_name=nom)


def _corps_partenaire(**extra):
    corps = {
        'email': 'jean.partenaire@vf.test', 'first_name': 'Jean', 'last_name': 'Mukendi',
        'phone': '0990001122', 'zone': 'Limete', 'rate': '20',
        'contract_start': '2026-01-01', 'contract_end': '2026-12-31',
        'payout_method': 'mobile_money', 'mm_number': '0990001122', 'mm_operator': 'airtel',
    }
    corps.update(extra)
    return corps


class _Base(AvecParrainage, APITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        racine = _compte('racine@pa.test')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        self.super_admin = _compte('super@pa.test', 'Su', 'Per')
        PlatformAdminService.grant(self.super_admin, PlatformRole.SUPER_ADMIN, granted_by=racine)
        self.support = _compte('support@pa.test', 'Sup', 'Port')
        PlatformAdminService.grant(self.support, PlatformRole.SUPPORT, granted_by=racine)

    def en(self, compte):
        self.client.force_authenticate(user=compte)
        return self.client

    def creer_partenaire(self, **extra):
        reponse = self.en(self.super_admin).post(f'{BASE}/partenaires/', _corps_partenaire(**extra), format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        return reponse


class CreationTests(_Base):
    def test_le_super_admin_cree_un_partenaire_avec_un_mot_de_passe_provisoire(self):
        reponse = self.creer_partenaire()
        donnees = reponse.data
        partenaire = Partner.objects.get(pk=donnees['id'])

        self.assertTrue(partenaire.user.must_change_password)
        self.assertTrue(partenaire.user.check_password(donnees['temporary_password']))
        self.assertEqual(len(donnees['code']['code']), 6)
        self.assertEqual(donnees['rate'], '20.00')
        self.assertEqual(PartnerTerms.objects.filter(partner=partenaire).count(), 1)
        # ⚠ Le mot de passe n'est écrit nulle part, journal compris.
        for ligne in JournalEntry.objects.all():
            self.assertNotIn(donnees['temporary_password'], str(ligne.after) + str(ligne.before))

    def test_le_mot_de_passe_provisoire_n_est_rendu_qu_a_la_creation(self):
        donnees = self.creer_partenaire().data
        lu = self.en(self.super_admin).get(f"{BASE}/partenaires/{donnees['id']}/").data
        self.assertNotIn('temporary_password', lu)

    def test_le_support_lit_et_ne_cree_pas(self):
        self.creer_partenaire()
        self.assertEqual(self.en(self.support).get(f'{BASE}/partenaires/').status_code, 200)
        refus = self.en(self.support).post(f'{BASE}/partenaires/', _corps_partenaire(email='autre@vf.test'), format='json')
        self.assertEqual(refus.status_code, 403)

    def test_un_marchand_n_entre_pas(self):
        marchand = _compte('marchand@vf.test')
        self.assertEqual(self.en(marchand).get(f'{BASE}/partenaires/').status_code, 403)

    def test_aucune_suppression(self):
        donnees = self.creer_partenaire().data
        self.assertEqual(self.en(self.super_admin).delete(f"{BASE}/partenaires/{donnees['id']}/").status_code, 405)

    def test_un_compte_existant_ne_devient_pas_partenaire(self):
        _compte('jean.partenaire@vf.test')
        reponse = self.en(self.super_admin).post(f'{BASE}/partenaires/', _corps_partenaire(), format='json')
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'email_pris'))
        self.assertEqual(Partner.objects.count(), 0)

    def test_un_acte_refuse_n_ecrit_rien_au_journal(self):
        avant = JournalEntry.objects.count()
        reponse = self.en(self.super_admin).post(
            f'{BASE}/partenaires/', _corps_partenaire(contract_end='2025-01-01'), format='json',
        )
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'contrat_inverse'))
        self.assertEqual(JournalEntry.objects.count(), avant)
        self.assertFalse(User.objects.filter(email='jean.partenaire@vf.test').exists())

    def test_mobile_money_exige_numero_et_operateur(self):
        reponse = self.en(self.super_admin).post(
            f'{BASE}/partenaires/', _corps_partenaire(mm_number=''), format='json',
        )
        self.assertEqual(reponse.status_code, 400)
        self.assertIn('mm_number', reponse.data)


class EteintTests(_Base):
    def test_module_eteint_la_route_n_existe_pour_personne(self):
        with override_settings(PARTNERS_ENABLED=False):
            reponse = self.en(self.super_admin).get(f'{BASE}/partenaires/')
        self.assertEqual(reponse.status_code, 404)


class CodesTests(_Base):
    def test_un_code_choisi_est_mis_en_forme(self):
        donnees = self.creer_partenaire(code='kin-2026').data
        self.assertEqual(donnees['code'], {'code': 'KIN2026', 'is_custom': True, 'used': False})

    def test_un_code_qui_se_confond_a_l_oreille_est_refuse(self):
        self.creer_partenaire(code='KIN2026')
        reponse = self.en(self.super_admin).post(
            f'{BASE}/partenaires/', _corps_partenaire(email='b@vf.test', code='K1N 2026'), format='json',
        )
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'code_pris'))

    def test_un_code_inutilise_se_remplace_et_l_ancien_reste_pris(self):
        donnees = self.creer_partenaire(code='KIN2026').data
        reponse = self.en(self.super_admin).post(
            f"{BASE}/partenaires/{donnees['id']}/code/", {'code': 'LIMETE1'}, format='json',
        )
        self.assertEqual(reponse.data['code']['code'], 'LIMETE1')
        ancien = ReferralCode.objects.get(code='KIN2026')
        self.assertIsNotNone(ancien.retired_at)
        # Jamais réattribué, même au même titulaire.
        retour = self.en(self.super_admin).post(
            f"{BASE}/partenaires/{donnees['id']}/code/", {'code': 'KIN2026'}, format='json',
        )
        self.assertEqual(retour.data['code'], 'code_pris')

    def test_un_code_qui_a_servi_est_definitif(self):
        donnees = self.creer_partenaire().data
        from django.utils import timezone

        ReferralCode.objects.filter(partner_id=donnees['id']).update(first_used_at=timezone.now())
        reponse = self.en(self.super_admin).post(
            f"{BASE}/partenaires/{donnees['id']}/code/", {'code': 'NOUVEAU1'}, format='json',
        )
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'code_fige'))


    def test_la_recherche_trouve_un_code_ecrit_autrement(self):
        """Le code se cherche par sa CLÉ aussi : séparateur et O tapé 0."""
        donnees = self.creer_partenaire(code='KOLWEZI1').data
        for saisie in ('kolwezi-1', 'K0LWEZI', 'kol wez'):
            with self.subTest(saisie=saisie):
                reponse = self.en(self.support).get(f'{BASE}/partenaires/', {'q': saisie})
                self.assertEqual([p['id'] for p in reponse.data['results']], [donnees['id']])


class ConditionsTests(_Base):
    def test_un_nouveau_taux_ouvre_une_nouvelle_ligne_sans_effacer_l_ancienne(self):
        donnees = self.creer_partenaire().data
        url = f"{BASE}/partenaires/{donnees['id']}/conditions/"
        reponse = self.en(self.super_admin).post(url, {
            'rate': '15', 'contract_start': '2026-01-01', 'contract_end': '2027-06-30', 'reason': 'Renégocié',
        }, format='json')
        self.assertEqual(reponse.status_code, 200, reponse.data)
        self.assertEqual(reponse.data['rate'], '15.00')
        self.assertEqual(len(reponse.data['terms']), 2)
        # Les mêmes conditions renvoyées n'en ouvrent pas une troisième.
        self.en(self.super_admin).post(url, {
            'rate': '15', 'contract_start': '2026-01-01', 'contract_end': '2027-06-30',
        }, format='json')
        self.assertEqual(PartnerTerms.objects.filter(partner_id=donnees['id']).count(), 2)


class FermetureTests(_Base):
    def setUp(self):
        super().setUp()
        donnees = self.creer_partenaire().data
        self.partenaire = Partner.objects.get(pk=donnees['id'])
        self.mot_partenaire = donnees['temporary_password']
        self.agent, self.mot_agent = services.creer_agent(
            partenaire=self.partenaire, par=self.partenaire.user, role=Role.PARTENAIRE,
            email='agent@vf.test', first_name='Awa', last_name='Kalala', rate='40',
        )
        self.parti, _ = services.creer_agent(
            partenaire=self.partenaire, par=self.partenaire.user, role=Role.PARTENAIRE,
            email='parti@vf.test', first_name='Paul', last_name='Ilunga', rate='30',
        )
        services.desactiver_agent(self.parti, motif='Il a quitté', par=self.partenaire.user, role=Role.PARTENAIRE)

    def _jetons(self, email, mot):
        self.client.force_authenticate(user=None)
        return self.client.post('/api/v1/auth/token/', {'email': email, 'password': mot}, format='json').data

    def test_le_motif_est_obligatoire(self):
        reponse = self.en(self.super_admin).post(f'{BASE}/partenaires/{self.partenaire.pk}/fermer/', {'reason': 'non'}, format='json')
        self.assertEqual(reponse.status_code, 400)
        self.partenaire.refresh_from_db()
        self.assertIsNone(self.partenaire.closed_at)

    def test_fermer_coupe_le_partenaire_et_ses_agents_puis_rouvrir_les_rend(self):
        jeton_agent = self._jetons('agent@vf.test', self.mot_agent)['access']

        reponse = self.en(self.super_admin).post(
            f'{BASE}/partenaires/{self.partenaire.pk}/fermer/', {'reason': 'Fraude constatée'}, format='json',
        )
        self.assertEqual(reponse.status_code, 200, reponse.data)
        self.assertFalse(reponse.data['is_open'])

        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {jeton_agent}')
        self.assertEqual(self.client.get('/api/v1/users/me/').status_code, 401, "Le jeton de l'agent survit à la fermeture.")
        self.client.credentials()
        self.agent.refresh_from_db()
        self.assertTrue(self.agent.suspended_with_partner)

        reponse = self.en(self.super_admin).post(
            f'{BASE}/partenaires/{self.partenaire.pk}/rouvrir/', {'reason': 'Litige réglé'}, format='json',
        )
        self.assertTrue(reponse.data['is_open'])
        self.agent.refresh_from_db()
        self.parti.refresh_from_db()
        self.assertFalse(self.agent.suspended_with_partner)
        self.assertTrue(self.agent.user.is_active)
        # L'agent parti AVANT la fermeture ne revient pas avec son partenaire.
        self.assertFalse(self.parti.user.is_active)
        self.assertIn('access', self._jetons('agent@vf.test', self.mot_agent))

    def test_fermer_deux_fois_est_refuse(self):
        url = f'{BASE}/partenaires/{self.partenaire.pk}/fermer/'
        self.en(self.super_admin).post(url, {'reason': 'Fraude constatée'}, format='json')
        reponse = self.en(self.super_admin).post(url, {'reason': 'Fraude constatée'}, format='json')
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'deja_ferme'))

    def test_un_partenaire_ferme_ne_recoit_plus_d_agent(self):
        services.fermer_partenaire(self.partenaire, motif='Fraude constatée', par=self.super_admin)
        with self.assertRaises(Exception) as contexte:
            services.creer_agent(
                partenaire=self.partenaire, par=self.super_admin, role=Role.ADMIN,
                email='nouveau@vf.test', first_name='N', last_name='Ouveau', rate='10',
            )
        self.assertEqual(contexte.exception.payload['code'], 'partenaire_ferme')


class AgentsTests(_Base):
    def test_un_agent_direct_exige_le_debut_de_son_contrat(self):
        # La fin, elle, est facultative : sans elle, le contrat est à durée indéterminée.
        reponse = self.en(self.super_admin).post(f'{BASE}/agents/', {
            'email': 'direct@vf.test', 'first_name': 'Di', 'last_name': 'Rect', 'rate': '5',
        }, format='json')
        self.assertEqual((reponse.status_code, reponse.data['code']), (400, 'contrat_incomplet'))

    def test_un_agent_direct_se_cree_et_se_gere(self):
        reponse = self.en(self.super_admin).post(f'{BASE}/agents/', {
            'email': 'direct@vf.test', 'first_name': 'Di', 'last_name': 'Rect', 'rate': '5',
            'contract_start': '2026-01-01', 'contract_end': '2026-12-31',
        }, format='json')
        self.assertEqual(reponse.status_code, 201, reponse.data)
        self.assertTrue(reponse.data['is_direct'])
        self.assertIn('temporary_password', reponse.data)

    def test_l_admin_ne_retouche_pas_l_agent_d_un_partenaire_mais_le_desactive(self):
        partenaire = Partner.objects.get(pk=self.creer_partenaire().data['id'])
        agent, _ = services.creer_agent(
            partenaire=partenaire, par=partenaire.user, role=Role.PARTENAIRE,
            email='agent@vf.test', first_name='Awa', last_name='Kalala', rate='40',
        )
        refus = self.en(self.super_admin).patch(f'{BASE}/agents/{agent.pk}/', {'zone': 'Gombe'}, format='json')
        self.assertEqual((refus.status_code, refus.data['code']), (403, 'agent_du_partenaire'))

        reponse = self.en(self.super_admin).post(
            f'{BASE}/agents/{agent.pk}/desactiver/', {'reason': 'Inscriptions fictives'}, format='json',
        )
        self.assertEqual(reponse.status_code, 200, reponse.data)
        agent.refresh_from_db()
        self.assertEqual(agent.deactivated_by_role, FieldAgent.Role.ADMIN)


class ReglagesTests(_Base):
    def test_fermer_la_saisie_se_lit_a_l_etat(self):
        self.assertTrue(self.client.get('/api/v1/partners/etat/').json()['saisie_ouverte'])
        self.assertEqual(
            self.en(self.support).patch(f'{BASE}/reglages/', {'new_referrals_open': False}, format='json').status_code,
            403,
        )
        reponse = self.en(self.super_admin).patch(f'{BASE}/reglages/', {'new_referrals_open': False}, format='json')
        self.assertEqual(reponse.data, {'new_referrals_open': False})
        self.client.force_authenticate(user=None)
        self.assertEqual(
            self.client.get('/api/v1/partners/etat/').json(), {'actif': True, 'saisie_ouverte': False},
        )


class PieceTests(_Base):
    def setUp(self):
        super().setUp()
        dossier = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, dossier, ignore_errors=True)
        reglage = override_settings(PARTNERS_PRIVATE_ROOT=dossier)
        reglage.enable()
        self.addCleanup(reglage.disable)

    def test_la_piece_se_depose_et_chaque_lecture_est_journalisee(self):
        donnees = self.creer_partenaire().data
        url = f"{BASE}/partenaires/{donnees['id']}/"
        piece = SimpleUploadedFile('piece.pdf', b'%PDF-1.4 piece', content_type='application/pdf')
        reponse = self.en(self.super_admin).post(f'{url}deposer-piece/', {'document': piece}, format='multipart')
        self.assertTrue(reponse.data['has_document'])

        lue = self.en(self.support).get(f'{url}piece/')
        self.assertEqual(lue.status_code, 200)
        self.assertEqual(b''.join(lue.streaming_content), b'%PDF-1.4 piece')
        self.assertTrue(JournalEntry.objects.filter(action='document_view', actor_email='support@pa.test').exists())

    def test_un_format_inattendu_est_refuse(self):
        donnees = self.creer_partenaire().data
        piece = SimpleUploadedFile('piece.exe', b'MZ', content_type='application/octet-stream')
        reponse = self.en(self.super_admin).post(
            f"{BASE}/partenaires/{donnees['id']}/deposer-piece/", {'document': piece}, format='multipart',
        )
        self.assertEqual(reponse.data['code'], 'piece_format')


class JournalTests(_Base):
    def test_le_journal_garde_qui_a_fait_quoi(self):
        donnees = self.creer_partenaire().data
        reponse = self.en(self.support).get(f"{BASE}/journal/?target_id={donnees['id']}")
        actions = {ligne['action'] for ligne in reponse.data['results']}
        self.assertIn('partner_create', actions)
        self.assertEqual(reponse.data['results'][0]['actor_email'], 'super@pa.test')


class DatesTests(_Base):
    def test_contrat_termine_se_lit_au_jour_de_kinshasa(self):
        partenaire = Partner.objects.get(pk=self.creer_partenaire(contract_end='2026-03-31').data['id'])
        self.assertFalse(services.contrat_termine(partenaire, jour=date(2026, 3, 31)))
        self.assertTrue(services.contrat_termine(partenaire, jour=date(2026, 4, 1)))
