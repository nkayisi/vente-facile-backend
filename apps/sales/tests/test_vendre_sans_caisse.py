"""
Vendre ne demande plus d'ouvrir une caisse, et l'entrepôt vient du vendeur.

⚠ CE FICHIER TIENT LA GARANTIE DE LA TRANSITION. Un terminal resté sur
  l'ancienne version envoie encore `register` et imprime son Z depuis sa table
  locale : si le serveur cessait de rattacher la session, son tiroir du soir
  s'annoncerait SANS ses ventes. Les refus partent, le rattachement reste.
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.inventory.models import Warehouse
from apps.inventory.tests._assortiment import ArticlesDisponiblesPartout
from apps.organizations.models import OrganizationMembership
from apps.products.models import Product
from apps.sales.models import RegisterSession, Sale
from apps.sales.tests._helpers import make_cash_payment_method, make_org_with_users, make_user


class _Comptoir(ArticlesDisponiblesPartout, APITestCase):
    """Un établissement, un entrepôt principal, un comptoir, un article suivi."""

    def setUp(self):
        self.__dict__.update(make_org_with_users())
        self.payment_method = make_cash_payment_method(self.org)
        self.article = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV',
            cost_price=Decimal('100'), selling_price=Decimal('200'),
            tax_rate=Decimal('0'), is_taxable=False, track_inventory=False,
        )

    def _h(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def _vendre(self, utilisateur, **corps):
        """Une vente de comptoir, sans rien ouvrir : ni caisse, ni session."""
        self.client.force_authenticate(user=utilisateur)
        charge = {
            'is_pos': True,
            'items': [{
                'product': str(self.article.id), 'quantity': '1', 'unit_price': '200',
            }],
            'payments': [{
                'payment_method': str(self.payment_method.id), 'amount': '200',
            }],
        }
        charge.update(corps)
        return self.client.post('/api/v1/sales/', charge, format='json', **self._h())

    def _membre(self, email, role, depots):
        utilisateur = make_user(email, email.split('@')[0], 'T')
        m = OrganizationMembership.objects.create(
            user=utilisateur, organization=self.org, role=role, is_active=True,
        )
        # `set()` et non `add()` : un signal donne le principal à tout membre
        # borné né sans affectation, et `[]` doit vraiment laisser un orphelin.
        m.assigned_warehouses.set(depots)
        return utilisateur


class VendreSansRienOuvrirTests(_Comptoir):

    def test_un_caissier_vend_sans_caisse_ni_session(self):
        """Le refus « Une caisse est obligatoire pour une vente POS » est levé."""
        reponse = self._vendre(self.cashier_a)
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        vente = Sale.objects.get(id=reponse.data['id'])
        self.assertIsNone(vente.register_id)
        self.assertIsNone(vente.session_id)
        # L'entrepôt vient du vendeur : son unique dépôt.
        self.assertEqual(vente.warehouse_id, self.warehouse.id)

    def test_le_corps_l_emporte_sur_le_defaut(self):
        """C'est le vendeur qui sait de quel rayon il sert."""
        depot_b = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Boutique B', code='WH-B',
        )
        gerant = self._membre('g2@vf.test', OrganizationMembership.Role.MANAGER,
                              [self.warehouse, depot_b])
        reponse = self._vendre(gerant, warehouse=str(depot_b.id))
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        self.assertEqual(Sale.objects.get(id=reponse.data['id']).warehouse_id, depot_b.id)


class LEntrepotNeSeDevineJamaisTests(_Comptoir):
    """
    ⚠ Entre plusieurs dépôts, on ne choisit RIEN. Deviner ferait sortir le
      stock de la mauvaise boutique, et personne ne s'en apercevrait avant
      l'inventaire suivant.
    """

    def test_plusieurs_depots_sans_choix_sont_refuses(self):
        depot_b = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Boutique B', code='WH-B',
        )
        gerant = self._membre('g2@vf.test', OrganizationMembership.Role.MANAGER,
                              [self.warehouse, depot_b])
        reponse = self._vendre(gerant)
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST, reponse.data)
        # ⚠ Le code au PREMIER niveau : DRF jette le code d'une erreur de champ
        #   au rendu JSON, et le client n'aurait rien sur quoi réagir.
        self.assertEqual(reponse.json()['code'], 'entrepot_requis')
        self.assertIn('Choisissez', str(reponse.data['warehouse']))
        self.assertFalse(Sale.objects.exists())

    def test_un_proprietaire_a_plusieurs_depots_doit_choisir_aussi(self):
        """Son rôle lui ouvre tout, donc il n'a pas d'unique dépôt non plus."""
        Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Boutique B', code='WH-B',
        )
        reponse = self._vendre(self.owner)
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST, reponse.data)
        self.assertEqual(reponse.json()['code'], 'entrepot_requis')

    def test_un_proprietaire_a_un_seul_depot_n_a_rien_a_choisir(self):
        reponse = self._vendre(self.owner)
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        self.assertEqual(
            Sale.objects.get(id=reponse.data['id']).warehouse_id, self.warehouse.id,
        )

    def test_sans_entrepot_ouvert_le_refus_LE_DIT(self):
        """
        ⚠ « Choisissez » serait faux : il n'a rien à choisir, et il irait
          chercher un champ qu'aucun écran ne lui montre.
        """
        orphelin = self._membre('orphelin@vf.test',
                                OrganizationMembership.Role.CASHIER, [])
        reponse = self._vendre(orphelin)
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST, reponse.data)
        self.assertEqual(reponse.json()['code'], 'entrepot_requis')
        self.assertIn('Aucun entrepôt ouvert', str(reponse.data['warehouse']))

    def test_un_depot_ferme_ne_compte_pas_pour_un_choix(self):
        """
        Un membre affecté à deux dépôts dont un est FERMÉ n'a qu'une boutique :
        lui demander de choisir le ferait choisir entre une seule chose.
        """
        ferme = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Fermée', code='WH-F',
            is_active=False,
        )
        gerant = self._membre('g3@vf.test', OrganizationMembership.Role.MANAGER,
                              [self.warehouse, ferme])
        reponse = self._vendre(gerant)
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        self.assertEqual(
            Sale.objects.get(id=reponse.data['id']).warehouse_id, self.warehouse.id,
        )


class ToleranceDUnTerminalAncienTests(_Comptoir):
    """
    Un terminal 3.1.0 envoie `register` et compte sur le rattachement de sa
    session : son Z du soir se tire de là.
    """

    def test_sa_session_reste_rattachee(self):
        session = RegisterSession.objects.create(
            organization=self.org, register=self.register, opened_by=self.cashier_a,
            opening_balance=Decimal('0'), status='open',
        )
        reponse = self._vendre(self.cashier_a, register=str(self.register.id))
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        vente = Sale.objects.get(id=reponse.data['id'])
        self.assertEqual(vente.session_id, session.id)
        self.assertEqual(vente.register_id, self.register.id)

    def test_une_caisse_sans_session_ouverte_ne_refuse_plus(self):
        """Le refus « Aucune session ouverte sur cette caisse » est levé."""
        reponse = self._vendre(self.cashier_a, register=str(self.register.id))
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        vente = Sale.objects.get(id=reponse.data['id'])
        self.assertIsNone(vente.session_id)
        self.assertEqual(vente.warehouse_id, self.warehouse.id)

    def test_la_session_d_un_autre_n_est_pas_rattachee(self):
        """
        ⚠ Le refus part, la garantie reste : la vente d'un gérant n'entre pas
          dans le tiroir d'un caissier, dont le Z annoncerait un excédent.
        """
        RegisterSession.objects.create(
            organization=self.org, register=self.register, opened_by=self.cashier_a,
            opening_balance=Decimal('0'), status='open',
        )
        reponse = self._vendre(self.manager, register=str(self.register.id))
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        self.assertIsNone(Sale.objects.get(id=reponse.data['id']).session_id)
