"""
Les routes du comptage de caisse : l'aperçu, la saisie, l'écart, les documents.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUI SE PROUVE SUR LE CHEMIN HTTP, ET NULLE PART AILLEURS.                 │
│                                                                              │
│ Les règles vivent dans `comptage.py` et sont éprouvées par                   │
│ `test_comptage.py` ; le chemin du journal l'est par                          │
│ `apps/sync/tests/test_comptage_parity.py`. Restent les trois choses que      │
│ seule la vue porte : la FORME de ses refus (un écart sans note rend          │
│ `{'notes': …}`, le contrat du Z sur lequel le back-office branche son        │
│ message SOUS le champ), la fermeture des écritures qui n'existent pas        │
│ (405, et surtout pas 403), et les documents.                                 │
└──────────────────────────────────────────────────────────────────────────────┘

Rôle BORNÉ : caissier pour compter, gérant pour lire, magasinier pour le
contrôle du droit - il voit le livre de caisse et ne tient aucun tiroir.
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.cashbook.comptage import NOTE_REQUISE
from apps.cashbook.models import CashCount, CashCountCurrency, CashMovement
from apps.cashbook.services import _movement
from apps.inventory.models import Warehouse
from apps.organizations.models import OrganizationMembership
from apps.sales.tests._helpers import (
    make_cash_payment_method, make_org_with_users, make_user,
)
from apps.settings.models import Currency, OrganizationCurrency

URL = '/api/v1/cash-counts/'


class _Base(APITestCase):
    def setUp(self):
        d = make_org_with_users()
        self.org = d['org']
        self.caissier = d['cashier_a']
        self.collegue = d['cashier_b']
        self.gerant = d['manager']
        self.depot = d['warehouse']
        self.reserve = Warehouse.objects.create(
            organization=self.org, branch=d['branch'], name='Réserve', code='RES',
        )
        self.especes = make_cash_payment_method(self.org)
        for code, nom, symbole, dec, taux, principale in (
            ('CDF', 'Franc Congolais', 'FC', 0, Decimal('1'), True),
            ('USD', 'Dollar', '$', 2, Decimal('2300'), False),
        ):
            devise, _ = Currency.objects.get_or_create(
                code=code,
                defaults={'name': nom, 'symbol': symbole, 'decimal_places': dec},
            )
            OrganizationCurrency.objects.get_or_create(
                organization=self.org, currency=devise,
                defaults={'exchange_rate': taux, 'is_primary': principale},
            )
        self.client.force_authenticate(user=self.caissier)

    @property
    def _headers(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def encaisser(self, montant='1000', devise='CDF', auteur=None, depot='defaut'):
        return _movement(
            self.org,
            direction='in', movement_type='sale', amount=Decimal(montant),
            currency=devise, description='vente', payment_method=self.especes,
            warehouse=self.depot if depot == 'defaut' else depot,
            user=auteur or self.caissier,
        )

    def compter(self, **corps):
        defaut = {'counts': {'CDF': '1000'}}
        defaut.update(corps)
        return self.client.post(URL, defaut, format='json', **self._headers)


class ApercuTests(_Base):
    def test_l_apercu_rend_l_attendu_par_devise(self):
        self.encaisser('1000')
        self.encaisser('5.00', devise='USD')

        reponse = self.client.get(URL + 'attendu/', **self._headers)

        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
        par_devise = {d['currency']: d for d in reponse.data['currencies']}
        self.assertEqual(par_devise['CDF']['expected'], '1000.00')
        self.assertEqual(par_devise['USD']['expected'], '5.00')
        self.assertEqual(reponse.data['warehouses'], [str(self.depot.id)])

    def test_l_apercu_ne_compte_que_SON_auteur(self):
        self.encaisser('1000')
        self.encaisser('9999', auteur=self.collegue)

        reponse = self.client.get(URL + 'attendu/', **self._headers)

        par_devise = {d['currency']: d for d in reponse.data['currencies']}
        self.assertEqual(par_devise['CDF']['expected'], '1000.00')

    def test_un_depot_hors_perimetre_LEVE_et_se_nomme(self):
        reponse = self.client.get(
            URL + f'attendu/?warehouse={self.reserve.id}', **self._headers
        )
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('warehouses', reponse.data)


class SaisieTests(_Base):
    def test_un_comptage_juste_s_enregistre(self):
        self.encaisser('1000')

        reponse = self.compter(counts={'CDF': '1000'})

        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)
        self.assertEqual(reponse.data['reference'][:4], 'CPT-')
        self.assertEqual(CashCount.objects.count(), 1)

    def test_un_ecart_sans_note_rend_le_champ_NOTES(self):
        """
        ⚠ `{'notes': …}` ET NON `{'detail': …}` : c'est le contrat du Z, et
          c'est sur lui que le back-office affiche le message SOUS son champ.
          Rendu en `detail`, l'erreur disparaîtrait là où personne ne la lit.
        """
        self.encaisser('1000')

        reponse = self.compter(counts={'CDF': '900'})

        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(reponse.data, {'notes': NOTE_REQUISE})
        self.assertFalse(CashCount.objects.exists())

    def test_un_ecart_EXPLIQUE_passe(self):
        """Le contrôle de la borne ci-dessus."""
        self.encaisser('1000')
        reponse = self.compter(counts={'CDF': '900'}, notes='Manquant constaté')
        self.assertEqual(reponse.status_code, status.HTTP_201_CREATED, reponse.data)

    def test_un_comptage_vide_est_refuse_sous_son_code(self):
        reponse = self.compter(counts={'CDF': None})
        self.assertEqual(reponse.status_code, status.HTTP_400_BAD_REQUEST)

    def test_un_magasinier_ne_compte_pas_mais_lit(self):
        """
        Le magasinier n'a que `cashbook.view` : il voit le livre de caisse et ne
        tient aucun tiroir. C'est le contrôle du nouveau droit.
        """
        magasinier = make_user('stock@vf.test', 'Sto', 'Ck')
        OrganizationMembership.objects.create(
            user=magasinier, organization=self.org,
            role=OrganizationMembership.Role.STOCK_KEEPER, is_active=True,
        )
        self.client.force_authenticate(user=magasinier)

        self.assertEqual(
            self.compter().status_code, status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get(URL, **self._headers).status_code, status.HTTP_200_OK,
        )


class TraceTests(_Base):
    """Un comptage ne se modifie ni ne se supprime."""

    def setUp(self):
        super().setUp()
        self.encaisser('1000')
        self.comptage = CashCount.objects.create(
            organization=self.org, reference='CPT-20261215-0001',
            counted_by=self.caissier,
        )
        self.comptage.warehouses.set([self.depot])
        CashCountCurrency.objects.create(
            organization=self.org, count=self.comptage, currency='CDF',
            expected=Decimal('1000.00'), counted=Decimal('900.00'),
            difference=Decimal('-100.00'),
        )

    def test_les_ecritures_qui_n_existent_pas_rendent_405(self):
        """
        ⚠ 405 ET NON 403, et la distinction est le message : « cette écriture
          n'existe pas » plutôt que « il vous manque un droit ». DRF vérifie
          les permissions AVANT la méthode, d'où la fermeture explicite.
        """
        url = f'{URL}{self.comptage.id}/'
        for methode in (self.client.put, self.client.patch, self.client.delete):
            reponse = methode(url, {}, format='json', **self._headers)
            self.assertEqual(
                reponse.status_code, status.HTTP_405_METHOD_NOT_ALLOWED,
                f"{methode.__name__} : {reponse.status_code}",
            )

    def test_l_ecart_s_inscrit_puis_ne_s_inscrit_plus(self):
        url = f'{URL}{self.comptage.id}/inscrire-ecart/'

        premier = self.client.post(
            url, {'reason': 'Billet perdu au marché'}, format='json', **self._headers
        )
        self.assertEqual(premier.status_code, status.HTTP_200_OK, premier.data)
        ajustement = CashMovement.objects.get(movement_type='adjustment')
        self.assertEqual(ajustement.direction, 'out')
        self.assertEqual(ajustement.amount, Decimal('100.00'))

        second = self.client.post(
            url, {'reason': 'Billet perdu au marché'}, format='json', **self._headers
        )
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(second.data['code'], 'ecart_deja_inscrit')
        self.assertEqual(CashMovement.objects.filter(movement_type='adjustment').count(), 1)

    def test_un_gerant_lit_les_comptages_de_SES_depots(self):
        self.client.force_authenticate(user=self.gerant)
        reponse = self.client.get(URL, **self._headers)
        self.assertEqual(reponse.status_code, status.HTTP_200_OK)
        references = [c['reference'] for c in reponse.data['results']]
        self.assertEqual(references, ['CPT-20261215-0001'])

    def test_un_comptage_sur_DEUX_depots_ne_sort_pas_en_double(self):
        """
        ⚠ `.distinct()` : `warehouses__in` traverse un M2M, et un comptage
          portant deux dépôts du périmètre sortirait deux fois - ce dont la
          pagination dépend.
        """
        self.gerant.memberships.get(organization=self.org).assigned_warehouses.add(
            self.reserve
        )
        self.comptage.warehouses.add(self.reserve)
        self.client.force_authenticate(user=self.gerant)

        reponse = self.client.get(URL, **self._headers)

        self.assertEqual(len(reponse.data['results']), 1, reponse.data)


class DocumentsTests(TraceTests):
    """La fiche d'un comptage et le journal, dans les trois formats."""

    def _corps(self, reponse):
        return (
            b''.join(reponse.streaming_content) if reponse.streaming
            else reponse.content
        ).decode('utf-8-sig')

    def test_la_fiche_sort_dans_les_trois_formats(self):
        for fmt in ('pdf', 'xlsx', 'csv'):
            reponse = self.client.get(
                f'{URL}{self.comptage.id}/export/?export_format={fmt}', **self._headers
            )
            self.assertEqual(reponse.status_code, status.HTTP_200_OK, fmt)

    def test_la_fiche_porte_l_attendu_le_compte_et_l_ecart(self):
        reponse = self.client.get(
            f'{URL}{self.comptage.id}/export/?export_format=csv', **self._headers
        )
        corps = self._corps(reponse)
        self.assertIn('CPT-20261215-0001', corps)
        self.assertIn('Attendu', corps)
        self.assertIn('-100', corps)

    def test_une_devise_NON_COMPTEE_ne_s_ecrit_pas_zero(self):
        """
        ⚠ La règle du produit appliquée à l'argent : un zéro AFFIRME un tiroir
          vide, quand le compteur ne l'a pas regardé. C'est elle qui décide du
          genre de deux colonnes du document.
        """
        CashCountCurrency.objects.create(
            organization=self.org, count=self.comptage, currency='USD',
            expected=Decimal('5.00'), counted=None, difference=None,
        )
        reponse = self.client.get(
            f'{URL}{self.comptage.id}/export/?export_format=csv', **self._headers
        )
        self.assertIn('non compté', self._corps(reponse))

    def test_le_journal_porte_les_comptages_filtres(self):
        reponse = self.client.get(f'{URL}export/?export_format=csv', **self._headers)
        self.assertEqual(reponse.status_code, status.HTTP_200_OK)
        corps = self._corps(reponse)
        self.assertIn('CPT-20261215-0001', corps)
        self.assertIn('Périmètre', corps)
