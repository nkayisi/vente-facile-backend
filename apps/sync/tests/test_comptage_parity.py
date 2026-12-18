"""
Le comptage de caisse par le JOURNAL : un tiroir se compte sans réseau.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUI SE PROUVE ICI, ET QUE LES TESTS DE SERVICE NE PROUVENT PAS.           │
│                                                                              │
│ `apps/cashbook/tests/test_comptage.py` éprouve les RÈGLES ; ce fichier       │
│ éprouve le CHEMIN du terminal : que le numéro imprimé au comptoir est repris │
│ tel quel, que l'identifiant du terminal est honoré - sans quoi              │
│ l'inscription d'écart mise en file juste après arriverait sur une pièce      │
│ introuvable, donc en quarantaine -, et que chaque refus est DÉTERMINISTE,    │
│ jamais `retry`. Un comptage réessayé indéfiniment, c'est un tiroir aligné    │
│ deux fois.                                                                   │
└──────────────────────────────────────────────────────────────────────────────┘

Rôle BORNÉ : caissier. C'est lui qui tient le tiroir, et c'est son périmètre
d'action qui décide des dépôts comptés.
"""
from decimal import Decimal

from rest_framework import status
from rest_framework.test import APITestCase

from apps.cashbook.comptage import ENTREPOT_HORS_PERIMETRE, NOTE_REQUISE
from apps.cashbook.models import CashCount, CashMovement
from apps.cashbook.services import _movement
from apps.inventory.models import Warehouse
from apps.sales.tests._helpers import make_cash_payment_method, make_org_with_users
from apps.settings.models import Currency, OrganizationCurrency

OPERATIONS = '/api/v1/sync/operations/'

#: Le numéro que le terminal a DÉJÀ imprimé, dans sa série dense par appareil.
REFERENCE_DU_TERMINAL = 'CPT-20261215-K7QM-0001'
ID_DU_TERMINAL = '33333333-3333-4333-8333-333333333333'


class _Base(APITestCase):
    def setUp(self):
        d = make_org_with_users()
        self.org = d['org']
        self.caissier = d['cashier_a']
        self.depot = d['warehouse']
        self.reserve = Warehouse.objects.create(
            organization=self.org, branch=d['branch'], name='Réserve', code='RES',
        )
        self.especes = make_cash_payment_method(self.org)
        cdf, _ = Currency.objects.get_or_create(
            code='CDF',
            defaults={'name': 'Franc Congolais', 'symbol': 'FC', 'decimal_places': 0},
        )
        OrganizationCurrency.objects.get_or_create(
            organization=self.org, currency=cdf,
            defaults={'exchange_rate': Decimal('1'), 'is_primary': True},
        )
        self.client.force_authenticate(user=self.caissier)

    def _headers(self):
        return {'HTTP_X_ORGANIZATION_ID': str(self.org.id)}

    def _journal(self, kind, payload, op_id='aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa'):
        return self.client.post(
            OPERATIONS,
            {'operations': [{
                'operation_id': op_id, 'kind': kind, 'seq': 1,
                'depends_on': [], 'occurred_at': '2026-12-15T09:00:00Z',
                'payload': payload,
            }]},
            format='json', **self._headers(),
        )

    def _verdict(self, reponse, attendu='applied'):
        self.assertEqual(reponse.status_code, status.HTTP_200_OK, reponse.data)
        verdict = reponse.data['results'][0]
        self.assertEqual(
            verdict['verdict'], attendu,
            f"verdict={verdict['verdict']} errors={verdict.get('errors')} "
            f"detail={verdict.get('detail')}",
        )
        return verdict

    def encaisser(self, montant='1000', auteur=None):
        """Une entrée d'espèces au tiroir du caissier."""
        return _movement(
            self.org,
            direction='in', movement_type='sale', amount=Decimal(montant),
            currency='CDF', description='vente', payment_method=self.especes,
            warehouse=self.depot, user=auteur or self.caissier,
        )

    def payload_comptage(self, **extra):
        corps = {
            'id': ID_DU_TERMINAL,
            'reference': REFERENCE_DU_TERMINAL,
            'counts': {'CDF': '1000'},
            'notes': '',
        }
        corps.update(extra)
        return corps


class ComptageParLeJournalTests(_Base):
    def test_le_terminal_enregistre_son_comptage(self):
        self.encaisser('1000')

        self._verdict(self._journal('cash_count.create', self.payload_comptage()))

        comptage = CashCount.objects.get()
        self.assertEqual(str(comptage.id), ID_DU_TERMINAL)
        self.assertEqual(comptage.reference, REFERENCE_DU_TERMINAL)
        self.assertEqual(comptage.counted_by, self.caissier)
        ligne = comptage.currencies.get()
        self.assertEqual(ligne.expected, Decimal('1000.00'))
        self.assertEqual(ligne.counted, Decimal('1000.00'))
        self.assertEqual(ligne.difference, Decimal('0.00'))

    def test_le_NUMERO_du_papier_est_repris(self):
        """
        Le contrôle qui porte le geste : le comptage s'imprime AU COMPTOIR,
        sous son numéro définitif. Un numéro fabriqué par le serveur ferait que
        le document du marchand ne désigne plus rien.
        """
        self.encaisser('1000')
        self._verdict(self._journal('cash_count.create', self.payload_comptage()))
        self.assertEqual(CashCount.objects.get().reference, REFERENCE_DU_TERMINAL)

    def test_sans_numero_le_serveur_en_alloue_un(self):
        """Le contrôle en sens inverse : un client qui n'en porte pas en reçoit un."""
        self.encaisser('1000')
        corps = self.payload_comptage()
        corps.pop('reference')
        self._verdict(self._journal('cash_count.create', corps))
        self.assertRegex(CashCount.objects.get().reference, r'^CPT-\d{8}-\d{4}$')

    def test_le_perimetre_est_celui_du_compteur(self):
        """`warehouses` absent vaut « tous mes dépôts », résolus au SERVEUR."""
        self.encaisser('1000')
        self._verdict(self._journal('cash_count.create', self.payload_comptage()))
        self.assertEqual(
            [w.id for w in CashCount.objects.get().warehouses.all()], [self.depot.id],
        )

    def test_un_depot_hors_perimetre_est_REFUSE_et_nomme(self):
        self.encaisser('1000')
        verdict = self._verdict(
            self._journal(
                'cash_count.create',
                self.payload_comptage(warehouses=[str(self.reserve.id)]),
            ),
            'rejected',
        )
        self.assertEqual(verdict['errors']['code'], 'entrepot_hors_perimetre')
        self.assertFalse(CashCount.objects.exists())

    def test_un_ecart_sans_note_est_REFUSE_sous_son_propre_code(self):
        """
        ⚠ `note_requise`, pas `transition_refused` : c'est ce code que
          « Opérations à corriger » lit pour dire au marchand d'expliquer son
          écart. Et `rejected`, jamais `retry` : le renvoyer le referait
          refuser à l'identique, indéfiniment.
        """
        self.encaisser('1000')
        verdict = self._verdict(
            self._journal('cash_count.create', self.payload_comptage(counts={'CDF': '900'})),
            'rejected',
        )
        self.assertEqual(verdict['errors']['code'], 'note_requise')
        self.assertIn(NOTE_REQUISE, str(verdict['errors']))
        self.assertFalse(CashCount.objects.exists())

    def test_un_ecart_EXPLIQUE_passe(self):
        """Le contrôle de la borne ci-dessus."""
        self.encaisser('1000')
        self._verdict(self._journal(
            'cash_count.create',
            self.payload_comptage(counts={'CDF': '900'}, notes='Manquant constaté'),
        ))
        self.assertEqual(CashCount.objects.get().currencies.get().difference, Decimal('-100.00'))

    def test_un_comptage_qui_ne_compte_rien_est_refuse(self):
        self.encaisser('1000')
        verdict = self._verdict(
            self._journal('cash_count.create', self.payload_comptage(counts={})),
            'rejected',
        )
        # `counts` vide est refusé par le serializer lui-même (`allow_empty=False`).
        self.assertEqual(verdict['errors']['code'], 'invalid')

    def test_l_inscription_mise_en_file_DERRIERE_sa_creation_aboutit(self):
        """
        Les deux actes bout à bout, adressés par l'identifiant du TERMINAL.

        ⚠ C'EST LE CONTRÔLE QUI JUSTIFIE `count_id`. Le terminal met son
          inscription en file derrière sa création et l'adresse avec l'id qu'il
          a lui-même posé ; si le serveur en fabriquait un neuf, cette seconde
          opération arriverait sur une pièce introuvable - refus DÉTERMINISTE,
          donc quarantaine, pour le geste le plus ordinaire du comptoir hors
          ligne. Sans ce test, la mutation qui jette `count_id` ne se voit pas.
        """
        self.encaisser('1000')
        self._verdict(self._journal(
            'cash_count.create',
            self.payload_comptage(counts={'CDF': '900'}, notes='Manquant constaté'),
        ))
        self._verdict(self._journal(
            'cash_count.adjust',
            {'cash_count': ID_DU_TERMINAL, 'reason': 'Billet perdu au marché'},
            op_id='dddd4444-dddd-4ddd-8ddd-dddddddddddd',
        ))
        self.assertEqual(CashMovement.objects.filter(movement_type='adjustment').count(), 1)


class InscriptionParLeJournalTests(_Base):
    def setUp(self):
        super().setUp()
        self.encaisser('1000')
        self._verdict(self._journal(
            'cash_count.create',
            self.payload_comptage(counts={'CDF': '900'}, notes='Manquant constaté'),
        ))
        self.comptage = CashCount.objects.get()

    def _inscrire(self, **extra):
        corps = {'cash_count': str(self.comptage.id), 'reason': "Billet perdu au marché"}
        corps.update(extra)
        return self._journal(
            'cash_count.adjust', corps, op_id='bbbb2222-bbbb-4bbb-8bbb-bbbbbbbbbbbb',
        )

    def test_l_ecart_inscrit_aligne_la_caisse(self):
        self._verdict(self._inscrire())

        self.comptage.refresh_from_db()
        self.assertTrue(self.comptage.adjusted)
        ajustement = CashMovement.objects.get(movement_type='adjustment')
        self.assertEqual(ajustement.direction, 'out')  # un MANQUANT sort du tiroir
        self.assertEqual(ajustement.amount, Decimal('100.00'))
        self.assertEqual(ajustement.warehouse, self.depot)
        self.assertIn('Billet perdu', ajustement.notes)
        self.assertIn(self.comptage.reference, ajustement.description)

    def test_l_acte_RENVOYE_ne_sort_pas_l_argent_deux_fois(self):
        """
        ⚠ L'IDEMPOTENCE SE PROUVE SUR UN SECOND `operation_id` : le premier
          serait dédoublonné par la file elle-même (`duplicate`) sans jamais
          atteindre le service, donc sans rien démontrer de `adjusted`.
        """
        self._verdict(self._inscrire())
        verdict = self._verdict(
            self._journal(
                'cash_count.adjust',
                {'cash_count': str(self.comptage.id), 'reason': "Billet perdu au marché"},
                op_id='cccc3333-cccc-4ccc-8ccc-cccccccccccc',
            ),
            'rejected',
        )
        self.assertEqual(verdict['errors']['code'], 'ecart_deja_inscrit')
        self.assertEqual(CashMovement.objects.filter(movement_type='adjustment').count(), 1)

    def test_un_comptage_introuvable_est_REFUSE_jamais_reessaye(self):
        """
        C'est le cas d'une inscription mise en file devant sa création : elle
        DOIT dépendre d'elle côté terminal. Si elle arrive seule, le refus est
        déterministe et nommé - jamais un `retry` qui la renverrait sans fin.
        """
        verdict = self._verdict(
            self._inscrire(cash_count='99999999-9999-4999-8999-999999999999'),
            'rejected',
        )
        self.assertIn('introuvable', str(verdict).lower())

    def test_un_motif_trop_court_est_refuse(self):
        verdict = self._verdict(self._inscrire(reason='x'), 'rejected')
        self.assertEqual(verdict['errors']['code'], 'invalid')
        self.comptage.refresh_from_db()
        self.assertFalse(self.comptage.adjusted)
