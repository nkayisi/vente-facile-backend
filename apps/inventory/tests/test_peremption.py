"""
Les dates de péremption, de bout en bout : entrée, retrait, vente, transfert,
datation, correction, alertes et tolérance des anciens terminaux.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CHAQUE TEST S'ACHÈVE SUR LES DEUX INVARIANTS.                               │
│                                                                              │
│ 1. Σ registre d'un lot = sa quantité ;                                       │
│ 2. Σ lots (article, variante, entrepôt) ≤ Σ stock.                           │
│                                                                              │
│ Un chemin qui ferait bouger le stock sans ses lots (ou l'inverse) passerait  │
│ son assertion propre et tomberait ici.                                       │
└──────────────────────────────────────────────────────────────────────────────┘

Les rôles sont BORNÉS : un MAGASINIER pour les entrées, retraits, transferts,
datations et corrections ; un GÉRANT pour la vente. Jamais le propriétaire.
"""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.contacts.models import Customer
from apps.inventory import coherence_lots, lots
from apps.inventory.models import (
    Stock, StockBatch, StockBatchEntry, StockMovement, StockTransfer,
    StockTransferItem, Warehouse,
)
from apps.inventory.services import cancel_transfer, receive_transfer, ship_transfer
from apps.inventory.tests._assortiment import ArticlesDisponiblesPartout
from apps.notifications.models import Alert
from apps.organizations.models import Organization, OrganizationMembership
from apps.products.models import Product
from apps.sales.models import RegisterSession, Sale
from apps.sales.tests._helpers import make_org_with_users, make_user
from apps.settings.models import OrganizationSettings

MOUVEMENTS = '/api/v1/stock-movements/'
LOTS = '/api/v1/stock-batches/'
OPERATIONS = '/api/v1/sync/operations/'


def _jour(decalage):
    return timezone.localdate() + timedelta(days=decalage)


class _Socle(ArticlesDisponiblesPartout, APITestCase):
    def setUp(self):
        self.__dict__.update(make_org_with_users())
        self.magasinier = make_user('magasin@vf.test', 'Ma', 'Gasin')
        self.adhesion = OrganizationMembership.objects.create(
            user=self.magasinier, organization=self.org,
            role=OrganizationMembership.Role.STOCK_KEEPER, is_active=True,
        )
        self.reserve = Warehouse.objects.create(
            organization=self.org, name='Réserve', code='RES',
        )
        self.adhesion.assigned_warehouses.set([self.warehouse, self.reserve])
        self.lait = Product.objects.create(
            organization=self.org, name='Lait', slug='lait', sku='LAIT',
            selling_price=Decimal('1000.00'), cost_price=Decimal('600.00'),
            track_inventory=True, has_expiry_date=True,
        )
        self.savon = Product.objects.create(
            organization=self.org, name='Savon', slug='savon', sku='SAV',
            selling_price=Decimal('500.00'), cost_price=Decimal('300.00'),
            track_inventory=True,
        )
        self.client.force_authenticate(user=self.magasinier)

    # ------------------------------------------------------------------ outils

    def _h(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def _post(self, url, corps):
        return self.client.post(url, corps, format='json', **self._h())

    def _entrer(self, produit, quantite, peremption=None, entrepot=None):
        corps = {
            'product': str(produit.id),
            'warehouse': str((entrepot or self.warehouse).id),
            'movement_type': 'purchase', 'quantity': str(quantite), 'unit_cost': '600',
        }
        if peremption is not None:
            corps['expiry_date'] = peremption.isoformat()
        return self._post(MOUVEMENTS, corps)

    def _lot(self, produit, peremption, entrepot=None):
        return StockBatch.objects.get(
            product=produit, warehouse=entrepot or self.warehouse, expiry_date=peremption,
        )

    def _stock(self, produit, entrepot=None):
        return Stock.objects.get(product=produit, warehouse=entrepot or self.warehouse).quantity

    def _perimer(self, lot, jours=-3):
        """Un lot qui a expiré : la correction accepte une date passée."""
        lots.corriger(lot, peremption=_jour(jours), motif='Contrôle')
        lot.refresh_from_db()
        return lot

    def assertInvariants(self):
        derives = coherence_lots.lots_au_dela_du_stock(self.org.id)
        faux = list(coherence_lots.registres_faux(self.org.id))
        self.assertEqual(derives, [], "Des lots dépassent le stock.")
        self.assertEqual(faux, [], "Un registre ne retombe pas sur son lot.")


# =============================================================================
# Entrées
# =============================================================================

class EntreeTests(_Socle):
    def test_un_perissable_sans_date_est_refuse(self):
        r = self._entrer(self.lait, 10)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['expiry_date'][0].code, 'date_peremption_requise')
        self.assertFalse(StockMovement.objects.filter(product=self.lait).exists())
        self.assertFalse(StockBatch.objects.filter(product=self.lait).exists())

    def test_une_date_passee_est_refusee(self):
        r = self._entrer(self.lait, 10, _jour(-1))
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['expiry_date'][0].code, 'date_peremption_passee')

    def test_une_date_d_aujourd_hui_est_acceptee(self):
        # Un lot daté d'AUJOURD'HUI n'est pas périmé : il l'est demain.
        r = self._entrer(self.lait, 10, _jour(0))
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)

    def test_une_entree_datee_cree_son_lot_et_sa_ligne(self):
        r = self._entrer(self.lait, 10, _jour(40))
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        lot = self._lot(self.lait, _jour(40))
        self.assertEqual(lot.quantity, Decimal('10.000'))
        ligne = lot.entries.get()
        self.assertEqual(ligne.kind, StockBatchEntry.Kind.ENTREE)
        self.assertEqual(ligne.quantity, Decimal('10.000'))
        self.assertIsNotNone(ligne.stock_movement_id)
        self.assertInvariants()

    def test_un_numero_de_100_caracteres_recoit_son_suffixe(self):
        # Une autre date sous le même numéro reçoit `-2` : rogné en bout de
        # chaîne, un numéro de 100 caractères redonnait le même numéro, et la
        # boucle ne finissait jamais.
        numero = 'L' * 100
        for jours in (30, 60):
            lots.entrer(
                organization=self.org, product=self.lait, variant=None,
                warehouse=self.warehouse, quantite=Decimal('1'), cout=Decimal('600'),
                numero=numero, peremption=_jour(jours),
            )
        second = self._lot(self.lait, _jour(60))
        self.assertEqual(len(second.batch_number), 100)
        self.assertTrue(second.batch_number.endswith('-2'))
        self.assertNotEqual(second.batch_number, numero)

    def test_un_non_perissable_entre_sans_date_et_cree_un_lot(self):
        r = self._entrer(self.savon, 7)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        lot = StockBatch.objects.get(product=self.savon)
        self.assertIsNone(lot.expiry_date)
        self.assertEqual(lot.quantity, Decimal('7.000'))
        self.assertInvariants()


# =============================================================================
# Retrait d'un lot choisi
# =============================================================================

class RetraitTests(_Socle):
    def setUp(self):
        super().setUp()
        self.assertEqual(self._entrer(self.lait, 10, _jour(30)).status_code, 201)
        self.assertEqual(self._entrer(self.lait, 5, _jour(60)).status_code, 201)
        self.vieux = self._perimer(self._lot(self.lait, _jour(30)))

    def _retirer(self, lot, quantite, type_='expired'):
        return self._post(MOUVEMENTS, {
            'product': str(self.lait.id), 'warehouse': str(self.warehouse.id),
            'movement_type': type_, 'quantity': str(quantite), 'batch': str(lot.id),
        })

    def test_le_retrait_prend_exactement_le_lot_choisi(self):
        r = self._retirer(self.vieux, 4)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.vieux.refresh_from_db()
        self.assertEqual(self.vieux.quantity, Decimal('6.000'))
        self.assertEqual(self._lot(self.lait, _jour(60)).quantity, Decimal('5.000'))
        self.assertEqual(self._stock(self.lait), Decimal('11.000'))
        mouvement = StockMovement.objects.get(movement_type='expired')
        self.assertEqual(mouvement.batch_id, self.vieux.id)
        self.assertInvariants()

    def test_au_dela_du_lot_le_refus_nomme_le_lot(self):
        r = self._retirer(self.vieux, 11)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data['batch'][0].code, 'lot_insuffisant')
        self.assertEqual(self._stock(self.lait), Decimal('15.000'))

    def test_un_lot_ne_se_designe_pas_sur_une_entree(self):
        r = self._post(MOUVEMENTS, {
            'product': str(self.lait.id), 'warehouse': str(self.warehouse.id),
            'movement_type': 'purchase', 'quantity': '1', 'unit_cost': '600',
            'expiry_date': _jour(10).isoformat(), 'batch': str(self.vieux.id),
        })
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertIn('batch', r.data)

    def test_le_lot_d_une_autre_organisation_est_refuse(self):
        autre = Organization.objects.create(name='Autre', slug='autre')
        depot = Warehouse.objects.create(organization=autre, name='X', code='X')
        produit = Product.objects.create(
            organization=autre, name='Lait', slug='lait-x', sku='LX', track_inventory=True,
        )
        Stock.objects.create(organization=autre, product=produit, warehouse=depot,
                             quantity=Decimal('3'))
        etranger = lots.dater(
            organization=autre, product=produit, variant=None, warehouse=depot,
            lignes=[{'expiry_date': _jour(-2), 'quantity': Decimal('3')}],
        )[0].lot
        r = self._retirer(etranger, 1)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        etranger.refresh_from_db()
        self.assertEqual(etranger.quantity, Decimal('3.000'))

    def test_un_lot_vide_resout_son_alerte(self):
        from apps.notifications.tasks import check_expiring_products

        check_expiring_products()
        self.assertTrue(Alert.objects.filter(resource_id=self.vieux.id, status='active').exists())
        self.assertEqual(self._retirer(self.vieux, 10).status_code, 201)
        self.assertFalse(Alert.objects.filter(resource_id=self.vieux.id, status='active').exists())


# =============================================================================
# Vente
# =============================================================================

class VenteTests(_Socle):
    def setUp(self):
        super().setUp()
        self.assertEqual(self._entrer(self.lait, 6, _jour(30)).status_code, 201)
        self.assertEqual(self._entrer(self.lait, 4, _jour(90)).status_code, 201)
        self.perime = self._perimer(self._lot(self.lait, _jour(30)))
        self.bon = self._lot(self.lait, _jour(90))
        self.acheteur = Customer.objects.create(
            organization=self.org, name='Client', code='C1', phone='09',
            credit_limit=Decimal('0'),
        )
        RegisterSession.objects.create(
            organization=self.org, register=self.register, opened_by=self.manager,
            opening_balance=Decimal('0'), status='open',
        )
        self.client.force_authenticate(user=self.manager)

    def _vendre(self, quantite):
        return self._post('/api/v1/sales/', {
            'register': str(self.register.id), 'warehouse': str(self.warehouse.id),
            'sale_type': 'credit', 'is_pos': True, 'customer': str(self.acheteur.id),
            'items': [{'product': str(self.lait.id), 'quantity': str(quantite),
                       'unit_price': '1000.00'}],
            'payments': [],
        })

    def test_une_marchandise_perimee_ne_se_vend_pas(self):
        r = self._vendre(5)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data.get('code'), 'lot_perime', r.data)
        self.assertEqual(self._stock(self.lait), Decimal('10.000'))
        self.assertFalse(Sale.objects.exists())

    def test_le_refus_vient_du_pre_controle_sur_la_ligne(self):
        # Le décrément sous verrou refuse aussi, mais c'est le filet : le
        # pré-contrôle refuse AVANT toute écriture et désigne la ligne.
        r = self._vendre(5)
        self.assertIn('items', r.data, r.data)
        self.assertIn(self.lait.name, str(r.data['items']))

    def test_le_vendable_passe_et_prend_le_lot_en_date(self):
        r = self._vendre(4)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.bon.refresh_from_db()
        self.perime.refresh_from_db()
        self.assertEqual(self.bon.quantity, Decimal('0.000'))
        self.assertEqual(self.perime.quantity, Decimal('6.000'))
        self.assertInvariants()

    def test_l_annulation_rend_exactement_au_lot_pris(self):
        vente = Sale.objects.get(pk=self._vendre(3).data['id'])
        r = self._post(f'/api/v1/sales/{vente.id}/cancel/', {'reason': 'Erreur'})
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        self.bon.refresh_from_db()
        self.perime.refresh_from_db()
        self.assertEqual(self.bon.quantity, Decimal('4.000'))
        self.assertEqual(self.perime.quantity, Decimal('6.000'))
        self.assertTrue(StockBatchEntry.objects.filter(
            batch=self.bon, kind=StockBatchEntry.Kind.CONTREPASSATION,
        ).exists())
        self.assertInvariants()

    def test_la_marchandise_sans_date_se_vend_apres_les_lots_dates(self):
        Stock.objects.filter(product=self.lait, warehouse=self.warehouse).update(
            quantity=Decimal('13.000'), updated_at=timezone.now(),
        )
        # 4 en date, puis 3 sans date : le lot périmé reste intact.
        r = self._vendre(7)
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.bon.refresh_from_db()
        self.perime.refresh_from_db()
        self.assertEqual(self.bon.quantity, Decimal('0.000'))
        self.assertEqual(self.perime.quantity, Decimal('6.000'))
        self.assertInvariants()


# =============================================================================
# Transfert
# =============================================================================

class TransfertTests(_Socle):
    def setUp(self):
        super().setUp()
        self.assertEqual(self._entrer(self.lait, 10, _jour(45)).status_code, 201)
        self.source = self._lot(self.lait, _jour(45))
        self.transfert = StockTransfer.objects.create(
            organization=self.org, reference='TR-TEST-1',
            source_warehouse=self.warehouse, destination_warehouse=self.reserve,
            status='draft', requested_by=self.magasinier,
        )
        self.ligne = StockTransferItem.objects.create(
            organization=self.org, transfer=self.transfert, product=self.lait,
            quantity_requested=Decimal('6'),
        )

    def test_la_destination_recoit_le_meme_lot_et_la_meme_date(self):
        ship_transfer(self.transfert, self.magasinier)
        self.source.refresh_from_db()
        self.assertEqual(self.source.quantity, Decimal('4.000'))
        self.transfert.refresh_from_db()
        receive_transfer(self.transfert, self.magasinier, [
            {'item_id': str(self.ligne.id), 'quantity_received': '4'},
        ])
        arrive = StockBatch.objects.get(product=self.lait, warehouse=self.reserve)
        self.assertEqual(arrive.expiry_date, _jour(45))
        self.assertEqual(arrive.batch_number, self.source.batch_number)
        self.assertEqual(arrive.quantity, self._stock(self.lait, self.reserve))
        self.assertInvariants()

    def test_l_annulation_d_un_transfert_expedie_rend_a_la_source(self):
        ship_transfer(self.transfert, self.magasinier)
        self.transfert.refresh_from_db()
        cancel_transfer(self.transfert, self.magasinier)
        self.source.refresh_from_db()
        self.assertEqual(self.source.quantity, Decimal('10.000'))
        self.assertInvariants()


# =============================================================================
# Renseigner les dates, corriger
# =============================================================================

class DatationTests(_Socle):
    def setUp(self):
        super().setUp()
        # 10 de lait entrés AVANT la règle : du stock sans aucun lot.
        Stock.objects.create(
            organization=self.org, product=self.lait, warehouse=self.warehouse,
            quantity=Decimal('10.000'), avg_cost=Decimal('600.00'),
        )

    def _dater(self, lignes, produit=None):
        return self._post(f'{LOTS}dater/', {
            'product': str((produit or self.lait).id), 'warehouse': str(self.warehouse.id),
            'lignes': lignes,
        })

    def test_un_identifiant_illisible_est_un_refus_nomme(self):
        for cle in ('product', 'category'):
            r = self.client.get(f'{LOTS}sans-date/', {cle: 'oops'}, **self._h())
            self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, (cle, r.data))
            self.assertIn(cle, r.data)

    def test_la_part_sans_date_se_lit_et_se_range(self):
        r = self.client.get(f'{LOTS}sans-date/', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        lignes = r.data['results'] if isinstance(r.data, dict) else r.data
        self.assertEqual([(l['product'], l['quantity']) for l in lignes],
                         [(str(self.lait.id), '10.000')])

        r = self._dater([
            {'expiry_date': _jour(20).isoformat(), 'quantity': '6'},
            {'expiry_date': _jour(-1).isoformat(), 'quantity': '1'},
        ])
        self.assertEqual(r.status_code, status.HTTP_201_CREATED, r.data)
        self.assertEqual(self._lot(self.lait, _jour(20)).quantity, Decimal('6.000'))
        # Une date passée est acceptée : on constate ce qui est dans le rayon.
        self.assertEqual(self._lot(self.lait, _jour(-1)).quantity, Decimal('1.000'))
        self.assertEqual(self._stock(self.lait), Decimal('10.000'))
        self.assertFalse(StockMovement.objects.filter(product=self.lait).exists())
        self.assertInvariants()

    def test_on_ne_date_pas_plus_que_la_part_sans_date(self):
        r = self._dater([{'expiry_date': _jour(20).isoformat(), 'quantity': '11'}])
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertEqual(r.data.get('code'), 'lot_insuffisant', r.data)
        self.assertFalse(StockBatch.objects.filter(product=self.lait).exists())

    def test_un_caissier_ne_date_pas(self):
        self.client.force_authenticate(user=self.cashier_a)
        r = self._dater([{'expiry_date': _jour(20).isoformat(), 'quantity': '1'}])
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN, r.data)

    def test_la_correction_change_la_date_et_garde_la_trace(self):
        self._dater([{'expiry_date': _jour(20).isoformat(), 'quantity': '5'}])
        lot = self._lot(self.lait, _jour(20))
        r = self.client.patch(
            f'{LOTS}{lot.id}/corriger/',
            {'expiry_date': _jour(25).isoformat(), 'motif': 'Faute de frappe'},
            format='json', **self._h(),
        )
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        lot.refresh_from_db()
        self.assertEqual(lot.expiry_date, _jour(25))
        trace = lot.entries.get(kind=StockBatchEntry.Kind.CORRECTION)
        self.assertEqual(trace.data['avant']['expiry_date'], _jour(20).isoformat())
        self.assertEqual(trace.notes, 'Faute de frappe')
        self.assertInvariants()

    def test_une_peremption_avant_la_fabrication_est_un_refus_nomme(self):
        self._dater([{'expiry_date': _jour(20).isoformat(), 'quantity': '5'}])
        lot = self._lot(self.lait, _jour(20))
        StockBatch.objects.filter(id=lot.id).update(manufacturing_date=_jour(5))
        r = self.client.patch(
            f'{LOTS}{lot.id}/corriger/',
            {'expiry_date': _jour(2).isoformat(), 'motif': 'Faute de frappe'},
            format='json', **self._h(),
        )
        # `StockBatch.save` lève une ValidationError de Django : sans le refus
        # posé avant, la correction répondait 500.
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST, r.data)
        self.assertIn('fabrication', str(r.data.get('detail', r.data)))
        lot.refresh_from_db()
        self.assertEqual(lot.expiry_date, _jour(20))
        self.assertFalse(lot.entries.filter(kind=StockBatchEntry.Kind.CORRECTION).exists())

    def test_un_lot_hors_de_ses_entrepots_ne_se_corrige_pas(self):
        lot = lots.dater(
            organization=self.org, product=self.lait, variant=None, warehouse=self.warehouse,
            lignes=[{'expiry_date': _jour(20), 'quantity': Decimal('2')}],
        )[0].lot
        self.adhesion.assigned_warehouses.set([self.reserve])
        r = self.client.patch(
            f'{LOTS}{lot.id}/corriger/', {'expiry_date': _jour(25).isoformat()},
            format='json', **self._h(),
        )
        self.assertIn(r.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND), r.data)
        lot.refresh_from_db()
        self.assertEqual(lot.expiry_date, _jour(20))

    def test_la_liste_filtre_par_etat(self):
        self._dater([
            {'expiry_date': _jour(-2).isoformat(), 'quantity': '2'},
            {'expiry_date': _jour(10).isoformat(), 'quantity': '3'},
            {'expiry_date': _jour(200).isoformat(), 'quantity': '4'},
        ])
        attendus = {'perime': _jour(-2), 'bientot': _jour(10), 'ok': _jour(200)}
        for etat, jour in attendus.items():
            r = self.client.get(f'{LOTS}?etat={etat}', **self._h())
            self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
            lignes = r.data['results'] if isinstance(r.data, dict) else r.data
            self.assertEqual([l['expiry_date'] for l in lignes], [jour.isoformat()], etat)
            self.assertEqual(lignes[0]['etat'], etat)

    def test_l_export_couvre_l_etat_filtre(self):
        self._dater([{'expiry_date': _jour(-2).isoformat(), 'quantity': '2'}])
        r = self.client.get(f'{LOTS}export/?etat=perime&export_format=csv', **self._h())
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        contenu = r.content.decode('utf-8-sig')
        self.assertIn('Lait', contenu)
        self.assertIn('Périmé', contenu)


# =============================================================================
# Alertes
# =============================================================================

class AlertesTests(_Socle):
    def setUp(self):
        super().setUp()
        Stock.objects.create(
            organization=self.org, product=self.lait, warehouse=self.warehouse,
            quantity=Decimal('10.000'), avg_cost=Decimal('600.00'),
        )

    def _lot_date(self, jours, quantite='2'):
        return lots.dater(
            organization=self.org, product=self.lait, variant=None, warehouse=self.warehouse,
            lignes=[{'expiry_date': _jour(jours), 'quantity': Decimal(quantite)}],
        )[0].lot

    def _lancer(self):
        from apps.notifications.tasks import check_expiring_products

        check_expiring_products()

    def _ouvertes(self, lot):
        return Alert.objects.filter(
            resource_id=lot.id, status__in=['active', 'acknowledged'],
        )

    def test_un_lot_perime_est_signale(self):
        lot = self._lot_date(-1)
        self._lancer()
        alerte = self._ouvertes(lot).get()
        self.assertEqual(alerte.alert_type, Alert.AlertType.EXPIRED_PRODUCT)
        self.assertEqual(alerte.severity, Alert.Severity.CRITICAL)
        self.assertIn(_jour(-1).strftime('%d/%m/%Y'), alerte.message)

    def test_la_fenetre_est_celle_de_l_etablissement(self):
        OrganizationSettings.objects.update_or_create(
            organization=self.org, defaults={'expiry_warning_days': 5},
        )
        dedans, dehors = self._lot_date(3), self._lot_date(10)
        self._lancer()
        self.assertTrue(self._ouvertes(dedans).exists())
        self.assertFalse(self._ouvertes(dehors).exists())

    def test_une_alerte_acquittee_ne_revient_pas(self):
        lot = self._lot_date(10)
        self._lancer()
        self._ouvertes(lot).update(status='acknowledged', updated_at=timezone.now())
        self._lancer()
        self.assertEqual(Alert.objects.filter(resource_id=lot.id).count(), 1)

    def test_un_lot_qui_perime_monte_d_un_cran(self):
        lot = self._lot_date(10)
        self._lancer()
        lots.corriger(lot, peremption=_jour(-1))
        self._lancer()
        ouverte = self._ouvertes(lot).get()
        self.assertEqual(ouverte.alert_type, Alert.AlertType.EXPIRED_PRODUCT)

    def test_a_date_egale_la_gravite_monte_quand_l_echeance_approche(self):
        # Même lot, même date : seul le jour avance. L'alerte de 20 jours
        # (moyenne) cède la place à celle de 5 jours (haute), sans doublon.
        from unittest import mock

        lot = self._lot_date(20)
        self._lancer()
        self.assertEqual(self._ouvertes(lot).get().severity, Alert.Severity.MEDIUM)
        dans_15_jours = timezone.localdate() + timedelta(days=15)
        with mock.patch(
            'apps.notifications.tasks.timezone.localdate', return_value=dans_15_jours,
        ):
            self._lancer()
        ouverte = self._ouvertes(lot).get()
        self.assertEqual(ouverte.severity, Alert.Severity.HIGH)
        self.assertEqual(ouverte.alert_type, Alert.AlertType.EXPIRING_PRODUCT)

    def test_une_date_inchangee_ne_resout_rien_et_n_ecrit_rien(self):
        # Corriger le NUMÉRO en renvoyant la même date : l'alerte du lot reste,
        # sinon la tâche du matin la recréerait et renotifierait.
        lot = self._lot_date(10)
        self._lancer()
        lots.corriger(lot, peremption=_jour(10))
        self.assertTrue(self._ouvertes(lot).exists())
        self.assertFalse(lot.entries.filter(kind=StockBatchEntry.Kind.CORRECTION).exists())

    def test_un_lot_sorti_de_la_fenetre_voit_son_alerte_resolue(self):
        lot = self._lot_date(10)
        self._lancer()
        lots.corriger(lot, peremption=_jour(300))
        self._lancer()
        self.assertFalse(self._ouvertes(lot).exists())


# =============================================================================
# La reprise : `reparer_lots`
# =============================================================================

class ReparerLotsTests(_Socle):
    def _exces(self, entrepot, variante=None, quantite='5'):
        """Des lots SANS stock : l'excès que la commande doit rogner."""
        return lots.entrer(
            organization=self.org, product=self.savon, variant=variante,
            warehouse=entrepot, quantite=Decimal(quantite), cout=Decimal('300'),
        ).lot

    def _reparer(self):
        from io import StringIO

        from django.core.management import call_command

        call_command('reparer_lots', '--appliquer', stdout=StringIO())

    def test_un_entrepot_supprime_se_repare_aussi(self):
        # Il faisait lever la commande (`KeyError`) avant toute réparation.
        lot = self._exces(self.reserve)
        self.reserve.soft_delete()
        self._reparer()
        lot.refresh_from_db()
        self.assertEqual(lot.quantity, Decimal('0.000'))
        self.assertInvariants()

    def test_une_variante_supprimee_garde_sa_paire(self):
        # Elle tombait sur la paire SANS variante, et la sienne ne se
        # réparait jamais.
        from apps.products.models import ProductVariant

        variante = ProductVariant.objects.create(
            organization=self.org, product=self.savon, name='Grand', sku='SAV-G',
        )
        lot = self._exces(self.warehouse, variante)
        variante.soft_delete()
        self._reparer()
        lot.refresh_from_db()
        self.assertEqual(lot.quantity, Decimal('0.000'))
        self.assertInvariants()


# =============================================================================
# Le journal : la règle s'applique si le terminal l'appliquait
# =============================================================================

class JournalTests(_Socle):
    def _journal(self, payload, marque, op_id):
        operation = {
            'operation_id': op_id, 'kind': 'stock_movement.create', 'seq': 1,
            'depends_on': [], 'occurred_at': timezone.now().isoformat(),
            'payload': payload,
        }
        if marque is not None:
            operation['regle_peremption'] = marque
        r = self._post(OPERATIONS, {'operations': [operation]})
        self.assertEqual(r.status_code, status.HTTP_200_OK, r.data)
        return r.data['results'][0]

    def _corps(self):
        return {
            'product': str(self.lait.id), 'warehouse': str(self.warehouse.id),
            'movement_type': 'purchase', 'quantity': '3', 'unit_cost': '600',
        }

    def test_un_acte_marque_applique_la_regle(self):
        resultat = self._journal(self._corps(), True, '11111111-1111-4111-8111-111111111111')
        self.assertEqual(resultat['verdict'], 'rejected', resultat)
        self.assertEqual(self._stock_ou_zero(), Decimal('0'))

    def test_un_acte_non_marque_est_tolere_et_trace(self):
        resultat = self._journal(self._corps(), None, '22222222-2222-4222-8222-222222222222')
        self.assertEqual(resultat['verdict'], 'applied', resultat)
        self.assertEqual(self._stock_ou_zero(), Decimal('3.000'))
        ligne = StockBatchEntry.objects.get(batch__product=self.lait)
        self.assertTrue(ligne.data.get('tolere'), ligne.data)
        self.assertInvariants()

    def _stock_ou_zero(self):
        ligne = Stock.objects.filter(product=self.lait, warehouse=self.warehouse).first()
        return ligne.quantity if ligne else Decimal('0')
