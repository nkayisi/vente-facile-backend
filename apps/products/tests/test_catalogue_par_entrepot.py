"""
Le catalogue d'un entrepôt : un article n'apparaît que là où il est DISPONIBLE.

┌──────────────────────────────────────────────────────────────────────────────┐
│ LES RÔLES SONT CROISÉS, ET LES RÔLES BORNÉS D'ABORD.                        │
│                                                                              │
│ Le propriétaire voit tout : un test écrit en propriétaire passerait au vert │
│ sans exécuter la moitié de la règle. Ici : gérant (borné à ses entrepôts),  │
│ caissier à qui l'on ACCORDE le droit de gérer, membre « consulter tous ».   │
└──────────────────────────────────────────────────────────────────────────────┘
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.inventory.assortiment import rendre_disponible
from apps.inventory.models import (
    ProductAvailability, ProductAvailabilityEvent, Stock, Warehouse,
)
from apps.organizations.models import OrganizationMembership
from apps.products.models import Product
from apps.sales.tests._helpers import make_org_with_users

ARTICLES = '/api/v1/products/'
Origine = ProductAvailabilityEvent.Origine


class _Catalogue(APITestCase):

    def setUp(self):
        ctx = make_org_with_users()
        self.__dict__.update(ctx)
        self.ici = self.warehouse
        self.ailleurs = Warehouse.objects.create(
            organization=self.org, branch=self.branch, name='Réserve', code='RES',
        )
        self.riz = self._article('Riz', barcode='111')
        self.huile = self._article('Huile', barcode='222')
        self.service = self._article('Livraison', track_inventory=False)
        self.orphelin = self._article('Orphelin')
        rendre_disponible(self.org, [self.riz.id], [self.ici.id], origine=Origine.MANUEL)
        rendre_disponible(self.org, [self.huile.id], [self.ailleurs.id], origine=Origine.MANUEL)

    def _article(self, nom, **kw):
        kw.setdefault('track_inventory', True)
        return Product.objects.create(
            organization=self.org, name=nom, slug=nom.lower(), sku=nom.upper(),
            selling_price=Decimal('100'), cost_price=Decimal('50'), **kw,
        )

    def _h(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def _noms(self, qui, **params):
        self.client.force_authenticate(user=qui)
        r = self.client.get(ARTICLES, {'page_size': 100, **params}, **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        return {p['name'] for p in r.data['results']}, r

    def _membre(self, qui):
        return OrganizationMembership.objects.get(user=qui, organization=self.org)


class LectureTests(_Catalogue):

    def test_le_proprietaire_voit_tout_le_catalogue(self):
        noms, _ = self._noms(self.owner)
        self.assertEqual(noms, {'Riz', 'Huile', 'Livraison', 'Orphelin'})

    def test_le_gerant_ne_voit_que_les_disponibles_de_ses_entrepots(self):
        noms, _ = self._noms(self.manager)
        self.assertEqual(noms, {'Riz'})

    def test_un_service_n_est_plus_visible_partout(self):
        noms, _ = self._noms(self.cashier_a)
        self.assertNotIn('Livraison', noms)
        rendre_disponible(self.org, [self.service.id], [self.ici.id], origine=Origine.MANUEL)
        noms, _ = self._noms(self.cashier_a)
        self.assertIn('Livraison', noms)

    def test_warehouse_est_STRICT_et_annote_le_stock_de_cet_entrepot(self):
        Stock.objects.create(organization=self.org, product=self.riz, warehouse=self.ici, quantity=Decimal('7'))
        noms, r = self._noms(self.owner, warehouse=str(self.ici.id))
        self.assertEqual(noms, {'Riz'})
        self.assertEqual(Decimal(str(r.data['results'][0]['stock_quantity'])), Decimal('7'))

    def test_un_entrepot_illisible_est_refuse(self):
        self.client.force_authenticate(user=self.manager)
        r = self.client.get(ARTICLES, {'warehouse': str(self.ailleurs.id)}, **self._h())
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)

    def test_consulter_tous_lit_un_autre_entrepot_sur_demande(self):
        membre = self._membre(self.cashier_a)
        membre.consult_all_warehouses = True
        membre.save()
        noms, _ = self._noms(self.cashier_a)
        self.assertEqual(noms, {'Riz'})
        noms, _ = self._noms(self.cashier_a, warehouse=str(self.ailleurs.id))
        self.assertEqual(noms, {'Huile'})

    def test_ailleurs_compte_les_correspondances_hors_de_l_entrepot(self):
        _, r = self._noms(self.owner, warehouse=str(self.ici.id), search='huile')
        self.assertEqual(r.data['count'], 0)
        self.assertEqual(r.data['ailleurs'], 1)
        _, r = self._noms(self.owner, warehouse=str(self.ici.id), search='inconnu')
        self.assertEqual(r.data['ailleurs'], 0)

    def test_ailleurs_vaut_aussi_pour_la_liste_par_defaut_d_un_gerant(self):
        """
        Le gérant cherche dans SES entrepôts sans en nommer un : « Huile »
        existe dans la réserve, donc la création n'est pas proposée.
        """
        _, r = self._noms(self.manager, search='huile')
        self.assertEqual(r.data['count'], 0)
        self.assertEqual(r.data['ailleurs'], 1)

    def test_le_proprietaire_sans_entrepot_n_a_pas_d_ailleurs(self):
        # Sa liste n'est bornée par aucun assortiment : tout est déjà là.
        _, r = self._noms(self.owner, search='huile')
        self.assertNotIn('ailleurs', r.data)

    def test_nulle_part_est_au_proprietaire(self):
        noms, _ = self._noms(self.owner, disponibilite='nulle_part')
        self.assertEqual(noms, {'Livraison', 'Orphelin'})
        self.client.force_authenticate(user=self.manager)
        r = self.client.get(ARTICLES, {'disponibilite': 'nulle_part'}, **self._h())
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN, r.data)

    def test_hors_assortiment_exige_le_droit_et_rend_le_reste_du_catalogue(self):
        noms, _ = self._noms(self.manager, hors_assortiment=str(self.ici.id))
        self.assertEqual(noms, {'Huile', 'Livraison', 'Orphelin'})
        self.client.force_authenticate(user=self.cashier_a)
        r = self.client.get(ARTICLES, {'hors_assortiment': str(self.ici.id)}, **self._h())
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['code'], 'gestion_assortiment_refusee')

    def test_la_fiche_d_un_article_se_lit_toujours(self):
        self.client.force_authenticate(user=self.manager)
        r = self.client.get(f'{ARTICLES}{self.huile.id}/', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)

    def test_modifier_exige_l_article_dans_un_entrepot_d_action(self):
        self.client.force_authenticate(user=self.manager)
        r = self.client.patch(f'{ARTICLES}{self.huile.id}/', {'name': 'Huile 1L'}, format='json', **self._h())
        self.assertEqual(r.status_code, status.HTTP_404_NOT_FOUND, r.data)
        r = self.client.patch(f'{ARTICLES}{self.riz.id}/', {'name': 'Riz 25kg'}, format='json', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)


class CreationTests(_Catalogue):

    def _creer(self, qui, **corps):
        self.client.force_authenticate(user=qui)
        donnees = {'name': 'Sucre', 'sku': 'SUC', 'cost_price': '50', 'selling_price': '100', **corps}
        return self.client.post(ARTICLES, donnees, format='json', **self._h())

    def test_au_moins_un_entrepot_est_exige(self):
        self.assertEqual(self._creer(self.owner).status_code, status.HTTP_400_BAD_REQUEST)
        r = self._creer(self.owner, warehouses=[])
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('warehouses', r.data)

    def test_l_article_nait_disponible_et_trace(self):
        r = self._creer(self.manager, warehouses=[str(self.ici.id)])
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertNotIn('warehouses', r.data)
        dispo = ProductAvailability.objects.get(product_id=r.data['id'])
        self.assertEqual(dispo.warehouse_id, self.ici.id)
        evt = ProductAvailabilityEvent.objects.get(product_id=r.data['id'])
        self.assertEqual((evt.origine, evt.user_id), (Origine.CREATION, self.manager.id))

    def test_un_entrepot_hors_d_action_est_refuse(self):
        r = self._creer(self.manager, warehouses=[str(self.ailleurs.id)])
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertIn('warehouses', r.data)
        self.assertFalse(Product.objects.filter(sku='SUC').exists())


class GestesTests(_Catalogue):

    def test_rendre_disponible_puis_retirer(self):
        self.client.force_authenticate(user=self.manager)
        url = f'{ARTICLES}{self.huile.id}/'
        r = self.client.post(f'{url}make-available/', {'warehouses': [str(self.ici.id)]}, format='json', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['ajoutes'], 1)
        ici = next(e for e in r.data['entrepots'] if e['id'] == str(self.ici.id))
        self.assertTrue(ici['disponible'] and ici['gerable'])
        # Le gérant ne lit pas la réserve : il n'en voit pas la ligne, mais le compte.
        self.assertEqual(r.data['autres'], 1)

        r = self.client.post(f'{url}withdraw/', {'warehouses': [str(self.ici.id)]}, format='json', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['retires'], 1)

    def test_un_retrait_bloque_nomme_sa_cause(self):
        Stock.objects.create(organization=self.org, product=self.riz, warehouse=self.ici, quantity=Decimal('3'))
        self.client.force_authenticate(user=self.manager)
        r = self.client.post(
            f'{ARTICLES}{self.riz.id}/withdraw/', {'warehouses': [str(self.ici.id)]}, format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['code'], 'stock_restant')
        self.assertIn('Riz', r.data['detail'])

    def test_le_caissier_sans_le_droit_est_refuse(self):
        self.client.force_authenticate(user=self.cashier_a)
        r = self.client.post(
            f'{ARTICLES}{self.huile.id}/make-available/', {'warehouses': [str(self.ici.id)]},
            format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN, r.data)

    def test_le_droit_ACCORDE_reste_borne_a_ses_entrepots(self):
        membre = self._membre(self.cashier_a)
        membre.extra_permissions = ['products.manage_availability']
        membre.save()
        self.client.force_authenticate(user=self.cashier_a)
        url = f'{ARTICLES}{self.huile.id}/make-available/'
        r = self.client.post(url, {'warehouses': [str(self.ici.id)]}, format='json', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        r = self.client.post(url, {'warehouses': [str(self.ailleurs.id)]}, format='json', **self._h())
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)

    def test_l_action_groupee_rend_chaque_refus(self):
        Stock.objects.create(organization=self.org, product=self.riz, warehouse=self.ici, quantity=Decimal('3'))
        rendre_disponible(self.org, [self.orphelin.id], [self.ici.id], origine=Origine.MANUEL)
        self.client.force_authenticate(user=self.manager)
        r = self.client.post(
            f'{ARTICLES}availability/bulk/',
            {'products': [str(self.riz.id), str(self.orphelin.id)], 'warehouses': [str(self.ici.id)], 'action': 'retrait'},
            format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['retires'], 1)
        self.assertEqual([x['product']['name'] for x in r.data['refus']], ['Riz'])

    def test_le_compteur_des_articles_a_affecter(self):
        self.client.force_authenticate(user=self.owner)
        r = self.client.get(f'{ARTICLES}availability/summary/', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual((r.data['nulle_part'], r.data['nulle_part_non_suivis']), (2, 1))
        self.client.force_authenticate(user=self.manager)
        r = self.client.get(f'{ARTICLES}availability/summary/', **self._h())
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN, r.data)

    def test_le_controle_d_une_destination(self):
        self.client.force_authenticate(user=self.manager)
        r = self.client.get(
            f'{ARTICLES}availability/check/',
            {'warehouse': str(self.ailleurs.id), 'products': f'{self.riz.id},{self.huile.id}'},
            **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual([a['name'] for a in r.data['indisponibles']], ['Riz'])
        self.assertFalse(r.data['peut_gerer_ici'])

    def test_l_historique_des_gestes(self):
        self.client.force_authenticate(user=self.owner)
        r = self.client.get(f'{ARTICLES}{self.riz.id}/availability/history/', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['count'], 1)
        self.assertEqual(r.data['results'][0]['action'], 'ajout')


class EntrepotTests(_Catalogue):

    def setUp(self):
        super().setUp()
        from apps.subscriptions.models import Plan

        Plan.objects.filter(code='TEST').update(max_warehouses=10)

    def test_un_nouvel_entrepot_peut_copier_un_assortiment(self):
        self.client.force_authenticate(user=self.owner)
        r = self.client.post(
            '/api/v1/warehouses/',
            {'name': 'Boutique 2', 'code': 'B2', 'branch': str(self.branch.id),
             'assortiment_initial': {'mode': 'copie', 'depuis': str(self.ici.id)}},
            format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertEqual(
            set(ProductAvailability.objects.filter(warehouse_id=r.data['id']).values_list('product_id', flat=True)),
            {self.riz.id},
        )

    def test_un_nouvel_entrepot_demarre_vide_par_defaut(self):
        self.client.force_authenticate(user=self.owner)
        r = self.client.post(
            '/api/v1/warehouses/', {'name': 'Boutique 3', 'code': 'B3', 'branch': str(self.branch.id)},
            format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertFalse(ProductAvailability.objects.filter(warehouse_id=r.data['id']).exists())

    def test_copier_un_assortiment_ajoute_sans_retirer(self):
        self.client.force_authenticate(user=self.owner)
        r = self.client.post(
            f'/api/v1/warehouses/{self.ailleurs.id}/assortment/copy/', {'depuis': str(self.ici.id)},
            format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.assertEqual(r.data['ajoutes'], 1)
        self.assertEqual(
            set(ProductAvailability.objects.filter(warehouse=self.ailleurs).values_list('product_id', flat=True)),
            {self.riz.id, self.huile.id},
        )
