"""
Le logo d'un établissement : normalisé à l'envoi, rendu aux tickets en dataURL.

Ce qui est tenu, et pourquoi :
- l'envoi réécrit l'image en PNG d'au plus 600 px, sous un nom NEUF : les deux
  clients gardent le logo en cache sous ce nom, et ne devinent plus de format ;
- `receipt-logo/` se lit par un CAISSIER (c'est lui qui imprime), et sans logo
  il rend `path: null` : il n'y a plus de logo de repli ;
- l'ancien fichier part au commit, et seul l'établissement qu'on tient se
  modifie (le propriétaire d'une boutique ne retouche pas une autre où il n'est
  que caissier).
"""
import base64
import io
import re
import shutil
import tempfile

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image
from rest_framework import status
from rest_framework.test import APITestCase

from apps.organizations.logo import MESSAGE_FORMAT
from apps.organizations.models import Organization, OrganizationMembership
from apps.sales.tests._helpers import make_org_with_users


def _image(fmt='PNG', taille=(1200, 400), mode='RGB'):
    flux = io.BytesIO()
    Image.new(mode, taille, (200, 30, 30) if mode == 'RGB' else (200, 30, 30, 128)).save(
        flux, format=fmt
    )
    return flux.getvalue()


def _envoi(octets, nom='logo.png', type_='image/png'):
    return SimpleUploadedFile(nom, octets, content_type=type_)


class _AvecMediaJetable(APITestCase):
    """Un `MEDIA_ROOT` jetable : un test n'écrit jamais dans le vrai dossier."""

    def setUp(self):
        self._media = tempfile.mkdtemp(prefix='vf-logo-')
        self._reglage = override_settings(MEDIA_ROOT=self._media)
        self._reglage.enable()
        ctx = make_org_with_users()
        self.__dict__.update(ctx)

    def tearDown(self):
        self._reglage.disable()
        shutil.rmtree(self._media, ignore_errors=True)

    def _patch(self, user, data, org=None, fmt='multipart'):
        self.client.force_authenticate(user=user)
        org = org or self.org
        return self.client.patch(
            f'/api/v1/organizations/{org.id}/', data, format=fmt,
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )

    def _logo_du_recu(self, user):
        self.client.force_authenticate(user=user)
        return self.client.get(
            f'/api/v1/organizations/{self.org.id}/receipt-logo/',
            HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )


class EnvoiDuLogoTests(_AvecMediaJetable):
    def test_un_png_est_reduit_et_renomme(self):
        reponse = self._patch(self.owner, {'logo': _envoi(_image())})
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)

        self.org.refresh_from_db()
        self.assertRegex(self.org.logo.name, r'^organizations/logos/logo-[0-9a-f]{32}\.png$')
        with default_storage.open(self.org.logo.name, 'rb') as flux:
            image = Image.open(flux)
            self.assertEqual(image.format, 'PNG')
            self.assertEqual(image.size, (600, 200))

    def test_jpeg_et_webp_sont_reecrits_en_png(self):
        for fmt, type_ in (('JPEG', 'image/jpeg'), ('WEBP', 'image/webp')):
            with self.subTest(fmt=fmt):
                reponse = self._patch(
                    self.owner, {'logo': _envoi(_image(fmt, (300, 300)), f'l.{fmt.lower()}', type_)}
                )
                self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
                self.org.refresh_from_db()
                self.assertTrue(self.org.logo.name.endswith('.png'))

    def test_un_gif_est_refuse_en_le_nommant(self):
        reponse = self._patch(
            self.owner, {'logo': _envoi(_image('GIF', (50, 50), 'RGB'), 'l.gif', 'image/gif')}
        )
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(MESSAGE_FORMAT, str(reponse.data['logo']))
        self.org.refresh_from_db()
        self.assertFalse(self.org.logo)

    def test_le_remplacement_supprime_l_ancien_fichier_au_commit(self):
        self._patch(self.owner, {'logo': _envoi(_image())})
        self.org.refresh_from_db()
        ancien = self.org.logo.name

        with self.captureOnCommitCallbacks(execute=True):
            self._patch(self.owner, {'logo': _envoi(_image(taille=(100, 100)))})
        self.org.refresh_from_db()

        self.assertNotEqual(self.org.logo.name, ancien)
        self.assertFalse(default_storage.exists(ancien))
        self.assertTrue(default_storage.exists(self.org.logo.name))

    def test_retirer_le_logo(self):
        self._patch(self.owner, {'logo': _envoi(_image())})
        self.org.refresh_from_db()
        ancien = self.org.logo.name

        with self.captureOnCommitCallbacks(execute=True):
            reponse = self._patch(self.owner, {'logo': None}, fmt='json')
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
        self.org.refresh_from_db()
        self.assertFalse(self.org.logo)
        self.assertFalse(default_storage.exists(ancien))

    def test_un_caissier_ne_change_pas_le_logo(self):
        reponse = self._patch(self.cashier_a, {'logo': _envoi(_image())})
        self.assertEqual(reponse.status_code, status.HTTP_403_FORBIDDEN)

    def test_on_ne_modifie_que_l_etablissement_qu_on_tient(self):
        # Le propriétaire de « Test Org » est simple caissier d'une autre
        # boutique : l'en-tête de la sienne ne lui ouvre pas la fiche de l'autre.
        autre = Organization.objects.create(name='Autre', slug='autre-logo')
        OrganizationMembership.objects.create(
            user=self.owner, organization=autre,
            role=OrganizationMembership.Role.CASHIER, is_active=True,
        )
        self.client.force_authenticate(user=self.owner)
        reponse = self.client.patch(
            f'/api/v1/organizations/{autre.id}/', {'logo': _envoi(_image())},
            format='multipart', HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )
        self.assertEqual(reponse.status_code, status.HTTP_403_FORBIDDEN)
        autre.refresh_from_db()
        self.assertFalse(autre.logo)


    def test_on_ne_supprime_que_l_etablissement_qu_on_tient(self):
        # Même défaut par la porte de la suppression : `IsTenantOwner` juge le
        # rôle dans l'établissement de l'en-tête, pas dans celui de l'URL.
        autre = Organization.objects.create(name='Autre', slug='autre-suppr')
        OrganizationMembership.objects.create(
            user=self.owner, organization=autre,
            role=OrganizationMembership.Role.CASHIER, is_active=True,
        )
        self.client.force_authenticate(user=self.owner)
        reponse = self.client.delete(
            f'/api/v1/organizations/{autre.id}/', HTTP_X_ORGANIZATION_ID=str(self.org.id),
        )
        self.assertEqual(reponse.status_code, status.HTTP_403_FORBIDDEN)
        autre.refresh_from_db()
        self.assertFalse(autre.is_deleted)

    def test_un_en_tete_en_majuscules_ouvre_sa_propre_fiche(self):
        # La permission résout l'en-tête tel quel ; le contrôle de l'URL ne doit
        # pas refuser au propriétaire la fiche qu'il tient.
        self.client.force_authenticate(user=self.owner)
        reponse = self.client.patch(
            f'/api/v1/organizations/{self.org.id}/', {'logo': _envoi(_image())},
            format='multipart', HTTP_X_ORGANIZATION_ID=str(self.org.id).upper(),
        )
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)

    def test_un_jpeg_multi_images_de_telephone_est_accepte(self):
        # Pillow lit en `MPO` un JPEG qui porte plusieurs images : c'est le cas
        # de beaucoup de photos de téléphone, envoyées comme `image/jpeg`.
        flux = io.BytesIO()
        premiere = Image.new('RGB', (300, 200), (10, 120, 200))
        premiere.save(flux, format='MPO', save_all=True,
                      append_images=[Image.new('RGB', (300, 200), (0, 0, 0))])
        octets = flux.getvalue()
        self.assertEqual(Image.open(io.BytesIO(octets)).format, 'MPO')

        reponse = self._patch(self.owner, {'logo': _envoi(octets, 'photo.jpg', 'image/jpeg')})
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
        self.org.refresh_from_db()
        self.assertTrue(self.org.logo.name.endswith('.png'))


class LogoDuRecuTests(_AvecMediaJetable):
    def test_sans_logo_rien_n_est_imprime(self):
        reponse = self._logo_du_recu(self.cashier_a)
        self.assertEqual(reponse.status_code, status.HTTP_200_OK)
        self.assertEqual(reponse.data, {'path': None})

    def test_un_caissier_le_lit_en_data_url_png(self):
        self._patch(self.owner, {'logo': _envoi(_image())})
        reponse = self._logo_du_recu(self.cashier_a)

        self.assertEqual(reponse.status_code, status.HTTP_200_OK)
        self.assertEqual(reponse.data['format'], 'PNG')
        self.assertEqual((reponse.data['width'], reponse.data['height']), (600, 200))
        entete, donnees = reponse.data['data_url'].split(',', 1)
        self.assertEqual(entete, 'data:image/png;base64')
        Image.open(io.BytesIO(base64.b64decode(donnees))).verify()

    def test_un_logo_pose_avant_la_normalisation_est_reduit(self):
        # Un JPEG de 2 000 px posé par l'admin Django, jamais réécrit.
        nom = default_storage.save(
            'organizations/logos/ancien.jpg', ContentFile(_image('JPEG', (2000, 1000)))
        )
        Organization.objects.filter(pk=self.org.pk).update(logo=nom)
        reponse = self._logo_du_recu(self.cashier_a)
        self.assertEqual((reponse.data['width'], reponse.data['height']), (600, 300))
        self.assertTrue(reponse.data['data_url'].startswith('data:image/png;base64,'))

    def test_un_fichier_perdu_n_imprime_rien(self):
        Organization.objects.filter(pk=self.org.pk).update(logo='organizations/logos/perdu.png')
        reponse = self._logo_du_recu(self.cashier_a)
        self.assertEqual(reponse.status_code, status.HTTP_200_OK)
        self.assertEqual(reponse.data, {'path': None})

    def test_le_chemin_suit_le_fichier(self):
        self._patch(self.owner, {'logo': _envoi(_image())})
        self.org.refresh_from_db()
        reponse = self._logo_du_recu(self.cashier_a)
        self.assertEqual(reponse.data['path'], self.org.logo.name)
        self.assertTrue(re.match(r'^organizations/logos/logo-', reponse.data['path']))
