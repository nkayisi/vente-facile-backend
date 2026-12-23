"""
Le comptage de caisse : l'attendu, la note, l'écart inscrit.

┌──────────────────────────────────────────────────────────────────────────────┐
│ CE QUI REMPLACE LE Z SE PROUVE SUR CE QU'IL COMPTE, ET SUR CE QU'IL IGNORE.  │
│                                                                              │
│ L'attendu d'un comptage n'est pas celui d'une clôture : pas de fonds         │
│ d'ouverture, les mouvements de SON auteur seulement, dans les dépôts qu'il   │
│ sert, et les espèces seules. Chacune de ces quatre bornes a son test, et     │
│ chacune a son CONTRÔLE : une borne qui refuserait tout passerait les         │
│ premiers tests sans rien démontrer.                                          │
└──────────────────────────────────────────────────────────────────────────────┘

Rôle BORNÉ : caissier, jamais le propriétaire.
"""
from decimal import Decimal

from django.test import TestCase

from rest_framework.exceptions import ValidationError

from apps.cashbook.comptage import (
    AUCUN_COMPTAGE,
    AUCUN_ECART,
    DEJA_INSCRIT,
    MOTIF_REQUIS,
    NOTE_REQUISE,
    NoteRequise,
    attendu,
    enregistrer_comptage,
    entrepots_du_comptage,
    inscrire_ecart,
)
from apps.cashbook.models import CashCount, CashMovement
from apps.cashbook.services import TransitionRefusee, _movement
from apps.inventory.models import Warehouse
from apps.organizations.models import Organization, OrganizationMembership
from apps.sales.models import PaymentMethod
from apps.sales.tests._helpers import make_cash_payment_method, make_org_with_users
from apps.settings.models import Currency, OrganizationCurrency

ZERO = Decimal('0.00')


class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        d = make_org_with_users()
        cls._donnees = d
        cls.org = d['org']
        cls.caissier = d['cashier_a']
        cls.collegue = d['cashier_b']
        cls.depot = d['warehouse']
        cls.reserve = Warehouse.objects.create(
            organization=cls.org, branch=d['branch'],
            name='Réserve', code='RES',
        )
        cls.especes = make_cash_payment_method(cls.org)
        cls.mobile = PaymentMethod.objects.create(
            organization=cls.org, name='Mobile Money',
            method_type=PaymentMethod.MethodType.MOBILE_MONEY,
        )
        # Les deux devises du produit : le franc sans centime, le dollar avec.
        for code, nom, symbole, dec in (
            ('CDF', 'Franc Congolais', 'FC', 0),
            ('USD', 'Dollar', '$', 2),
        ):
            devise, _ = Currency.objects.get_or_create(
                code=code,
                defaults={'name': nom, 'symbol': symbole, 'decimal_places': dec},
            )
            OrganizationCurrency.objects.get_or_create(
                organization=cls.org, currency=devise,
                defaults={
                    'exchange_rate': Decimal('1') if code == 'CDF' else Decimal('2300'),
                    'is_primary': code == 'CDF',
                },
            )

    def mouvement(self, *, sens='in', montant='100', devise='CDF', auteur=None,
                  depot='defaut', moyen='especes', annule=False, genre='sale'):
        """Un mouvement de caisse, écrit par le point d'écriture réel."""
        methode = {'especes': self.especes, 'mobile': self.mobile, None: None}[moyen]
        if depot == 'defaut':
            depot = self.depot
        m = _movement(
            self.org,
            direction=sens,
            movement_type=genre,
            amount=Decimal(montant),
            currency=devise,
            description='test',
            payment_method=methode,
            warehouse=depot,
            user=auteur or self.caissier,
        )
        if annule:
            m.is_cancelled = True
            m.save(update_fields=['is_cancelled', 'updated_at'])
        return m


class AttenduTests(_Base):
    def test_les_especes_SEULES_entrent_dans_l_attendu(self):
        self.mouvement(montant='1000')
        self.mouvement(montant='9999', moyen='mobile')
        # Sans moyen de paiement : c'est la convention du tiroir, donc espèces.
        self.mouvement(montant='500', moyen=None)

        a = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(a['CDF']['expected'], Decimal('1500.00'))

    def test_un_mobile_money_SEUL_ne_donne_aucun_attendu(self):
        # Le contrôle de la borne ci-dessus : sans lui, un filtre qui laisserait
        # tout passer rendrait 9999 et le premier test ne le dirait pas.
        self.mouvement(montant='9999', moyen='mobile')
        self.assertEqual(attendu(self.org, self.caissier, [self.depot.id]), {})

    def test_chacun_compte_SES_mouvements(self):
        self.mouvement(montant='1000')
        self.mouvement(montant='7777', auteur=self.collegue)

        a = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(a['CDF']['expected'], Decimal('1000.00'))
        b = attendu(self.org, self.collegue, [self.depot.id])
        self.assertEqual(b['CDF']['expected'], Decimal('7777.00'))

    def test_le_perimetre_se_borne_aux_depots_demandes(self):
        self.mouvement(montant='1000', depot=self.depot)
        self.mouvement(montant='400', depot=self.reserve)

        boutique = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(boutique['CDF']['expected'], Decimal('1000.00'))

        deux = attendu(self.org, self.caissier, [self.depot.id, self.reserve.id])
        self.assertEqual(deux['CDF']['expected'], Decimal('1400.00'))

    def test_une_liste_VIDE_veut_dire_hors_depot_jamais_tous(self):
        """
        C'est la borne qu'on relit à l'envers : un membre sans affectation
        compte ses mouvements d'établissement, pas l'argent de la boutique.
        """
        self.mouvement(montant='1000', depot=self.depot)
        self.mouvement(montant='250', depot=None)

        a = attendu(self.org, self.caissier, [])
        self.assertEqual(a['CDF']['expected'], Decimal('250.00'))

    def test_un_recouvrement_de_dette_SANS_piece_entre_dans_le_comptage_de_son_auteur(self):
        """
        Une dette encaissée en espèces n'a ni vente ni dépense : sans dépôt par
        défaut, ces espèces n'entreraient dans le comptage de personne et le
        caissier compterait un écart de son montant.
        """
        m = _movement(
            self.org, direction='in', movement_type='debt_collection',
            amount=Decimal('700'), currency='CDF', description='dette',
            payment_method=self.especes, user=self.caissier,
        )
        self.assertEqual(m.warehouse_id, self.depot.id)
        a = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(a['CDF']['expected'], Decimal('700'))
        # Contrôle : le collègue, qui n'a rien encaissé, n'a rien d'attendu.
        self.assertEqual(attendu(self.org, self.collegue, [self.depot.id]), {})

    def test_un_mouvement_annule_ne_compte_pas(self):
        self.mouvement(montant='1000')
        self.mouvement(montant='4000', annule=True)
        a = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(a['CDF']['expected'], Decimal('1000.00'))

    def test_les_sorties_se_retranchent_et_chaque_devise_a_sa_ligne(self):
        self.mouvement(montant='1000', devise='CDF')
        self.mouvement(sens='out', montant='300', devise='CDF', genre='expense')
        self.mouvement(montant='50', devise='USD')

        a = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(a['CDF']['expected'], Decimal('700.00'))
        self.assertEqual(a['CDF']['cash_in'], Decimal('1000.00'))
        self.assertEqual(a['CDF']['cash_out'], Decimal('300.00'))
        # Jamais de total inter-devises : deux lignes, pas une somme.
        self.assertEqual(a['USD']['expected'], Decimal('50.00'))

    def test_il_n_y_a_plus_de_fonds_d_ouverture(self):
        """
        L'attendu part de ZÉRO et suit les mouvements, pas une ouverture : un
        comptage n'ouvre rien. Un marchand qui avait un fonds le voit dans son
        journal comme un apport de fonds, ce qu'il est.
        """
        self.mouvement(montant='500', genre='fund_in')
        a = attendu(self.org, self.caissier, [self.depot.id])
        self.assertEqual(a['CDF']['expected'], Decimal('500.00'))


class PerimetreDuComptageTests(_Base):
    """
    Les dépôts qu'un comptage porte, par membre : le propriétaire n'a aucune
    affectation (son rôle lui ouvre tout), et c'est ce qui le faisait compter
    « hors dépôt ».
    """

    def _membre(self, utilisateur):
        return OrganizationMembership.objects.get(
            user=utilisateur, organization=self.org
        )

    def test_le_proprietaire_compte_sur_TOUS_les_depots_actifs(self):
        d = self._donnees
        depots = entrepots_du_comptage(self._membre(d['owner']), None)
        self.assertEqual({str(x) for x in depots}, {str(self.depot.id), str(self.reserve.id)})

    def test_l_attendu_du_proprietaire_compte_ses_ventes_en_depot(self):
        """Le défaut d'origine : une liste vide lue « hors dépôt »."""
        d = self._donnees
        self.mouvement(montant='1000', auteur=d['owner'], depot=self.depot)
        self.mouvement(montant='400', auteur=d['owner'], depot=self.reserve)
        self.mouvement(montant='250', auteur=d['owner'], depot=None)

        depots = entrepots_du_comptage(self._membre(d['owner']), None)
        a = attendu(self.org, d['owner'], depots)
        self.assertEqual(a['CDF']['expected'], Decimal('1400.00'))

    def test_hors_depot_se_demande_explicitement(self):
        d = self._donnees
        self.mouvement(montant='1000', auteur=d['owner'], depot=self.depot)
        self.mouvement(montant='250', auteur=d['owner'], depot=None)

        depots = entrepots_du_comptage(self._membre(d['owner']), [])
        self.assertEqual(depots, [])
        a = attendu(self.org, d['owner'], depots)
        self.assertEqual(a['CDF']['expected'], Decimal('250.00'))

    def test_le_defaut_exclut_un_depot_desactive(self):
        Warehouse.objects.filter(id=self.reserve.id).update(is_active=False)
        d = self._donnees
        owner = entrepots_du_comptage(self._membre(d['owner']), None)
        self.assertEqual([str(x) for x in owner], [str(self.depot.id)])

        # Un membre borné, affecté aux deux : le dépôt fermé n'est plus un tiroir.
        gerant = self._membre(d['manager'])
        gerant.assigned_warehouses.add(self.reserve)
        self.assertEqual(
            [str(x) for x in entrepots_du_comptage(gerant, None)],
            [str(self.depot.id)],
        )

    def test_un_depot_inactif_DEMANDE_reste_honore_s_il_est_au_membre(self):
        Warehouse.objects.filter(id=self.reserve.id).update(is_active=False)
        d = self._donnees
        depots = entrepots_du_comptage(self._membre(d['owner']), [str(self.reserve.id)])
        self.assertEqual(depots, [str(self.reserve.id)])

    def test_un_depot_d_une_autre_organisation_est_refuse_au_proprietaire(self):
        d = self._donnees
        autre = Organization.objects.create(name='Autre', slug='autre-org')
        etranger = Warehouse.objects.create(
            organization=autre, name='Ailleurs', code='AIL',
        )
        with self.assertRaises(ValidationError):
            entrepots_du_comptage(self._membre(d['owner']), [str(etranger.id)])
        with self.assertRaises(ValidationError):
            entrepots_du_comptage(self._membre(d['owner']), ['pas-un-uuid'])

    def test_un_gerant_ne_compte_pas_hors_de_ses_depots(self):
        """Le contrôle : la borne du rôle est toujours opposée."""
        d = self._donnees
        with self.assertRaises(ValidationError):
            entrepots_du_comptage(self._membre(d['manager']), [str(self.reserve.id)])


class EnregistrementTests(_Base):
    def test_un_tiroir_juste_s_enregistre_sans_note(self):
        self.mouvement(montant='1000')
        c = enregistrer_comptage(
            self.org, auteur=self.caissier, entrepots=[self.depot.id],
            comptes={'CDF': Decimal('1000')},
        )
        self.assertTrue(c.reference.startswith('CPT-'))
        ligne = c.currencies.get(currency='CDF')
        self.assertEqual(ligne.expected, Decimal('1000.00'))
        self.assertEqual(ligne.counted, Decimal('1000.00'))
        self.assertEqual(ligne.difference, ZERO)
        self.assertEqual(list(c.warehouses.all()), [self.depot])
        self.assertEqual(c.counted_by, self.caissier)

    def test_un_ecart_SANS_note_est_refuse_par_un_message_de_champ(self):
        self.mouvement(montant='1000')
        with self.assertRaises(NoteRequise) as refus:
            enregistrer_comptage(
                self.org, auteur=self.caissier, entrepots=[self.depot.id],
                comptes={'CDF': Decimal('900')},
            )
        self.assertEqual(str(refus.exception), NOTE_REQUISE)
        self.assertFalse(CashCount.objects.exists())

    def test_le_meme_ecart_avec_sa_note_passe(self):
        self.mouvement(montant='1000')
        c = enregistrer_comptage(
            self.org, auteur=self.caissier, entrepots=[self.depot.id],
            comptes={'CDF': Decimal('900')}, notes='Erreur de rendu de monnaie.',
        )
        self.assertEqual(c.currencies.get(currency='CDF').difference, Decimal('-100.00'))

    def test_un_comptage_qui_ne_compte_rien_est_refuse(self):
        self.mouvement(montant='1000')
        with self.assertRaises(TransitionRefusee) as refus:
            enregistrer_comptage(
                self.org, auteur=self.caissier, entrepots=[self.depot.id], comptes={},
            )
        self.assertEqual(str(refus.exception), AUCUN_COMPTAGE)
        self.assertEqual(refus.exception.code, 'aucun_comptage')

    def test_une_devise_NON_comptee_n_est_pas_un_refus_et_reste_nulle(self):
        """
        Un tiroir peut n'avoir reçu que des francs un jour où personne n'a payé
        en dollars. Exiger les deux ferait saisir un zéro qui AFFIRME un tiroir
        vide alors qu'on ne l'a pas regardé.
        """
        self.mouvement(montant='1000', devise='CDF')
        self.mouvement(montant='50', devise='USD')
        c = enregistrer_comptage(
            self.org, auteur=self.caissier, entrepots=[self.depot.id],
            comptes={'CDF': Decimal('1000')},
        )
        usd = c.currencies.get(currency='USD')
        self.assertIsNone(usd.counted)
        self.assertIsNone(usd.difference)
        self.assertEqual(usd.expected, Decimal('50.00'))

    def test_zero_compte_est_une_AFFIRMATION_et_son_ecart_est_vrai(self):
        self.mouvement(montant='1000')
        c = enregistrer_comptage(
            self.org, auteur=self.caissier, entrepots=[self.depot.id],
            comptes={'CDF': Decimal('0')}, notes='Tiroir vidé par le gérant.',
        )
        self.assertEqual(c.currencies.get(currency='CDF').difference, Decimal('-1000.00'))

    def test_il_n_ecrit_RIEN_en_caisse_de_lui_meme(self):
        self.mouvement(montant='1000')
        avant = CashMovement.objects.count()
        enregistrer_comptage(
            self.org, auteur=self.caissier, entrepots=[self.depot.id],
            comptes={'CDF': Decimal('900')}, notes='Écart constaté.',
        )
        self.assertEqual(CashMovement.objects.count(), avant)


class InscriptionDeLEcartTests(_Base):
    def comptage(self, compte='900', attendu_='1000', depots=None):
        self.mouvement(montant=attendu_)
        return enregistrer_comptage(
            self.org, auteur=self.caissier,
            entrepots=[self.depot.id] if depots is None else depots,
            comptes={'CDF': Decimal(compte)}, notes='Écart constaté.',
        )

    def test_un_MANQUANT_sort_de_la_caisse_et_le_livre_rejoint_le_tiroir(self):
        c = self.comptage(compte='900')
        [mouvement] = inscrire_ecart(c, auteur=self.caissier, motif='Monnaie rendue en trop.')
        self.assertEqual(mouvement.direction, 'out')
        self.assertEqual(mouvement.amount, Decimal('100.00'))
        self.assertEqual(mouvement.movement_type, 'adjustment')
        self.assertEqual(mouvement.notes, 'Monnaie rendue en trop.')
        # Le livre rejoint le compté : c'est tout l'objet de l'inscription.
        self.assertEqual(
            attendu(self.org, self.caissier, [self.depot.id])['CDF']['expected'],
            Decimal('900.00'),
        )

    def test_un_EXCEDENT_entre_en_caisse(self):
        c = self.comptage(compte='1100')
        [mouvement] = inscrire_ecart(c, auteur=self.caissier, motif='Billet retrouvé.')
        self.assertEqual(mouvement.direction, 'in')
        self.assertEqual(mouvement.amount, Decimal('100.00'))
        self.assertEqual(
            attendu(self.org, self.caissier, [self.depot.id])['CDF']['expected'],
            Decimal('1100.00'),
        )

    def test_un_SEUL_depot_s_impute_deux_restent_hors_depot(self):
        """
        Un écart constaté sur deux dépôts à la fois est indéterminé : on ne sait
        pas où l'argent a manqué. L'imputer à l'un des deux serait une
        affirmation que le comptage ne porte pas.
        """
        un = self.comptage(compte='900')
        [m] = inscrire_ecart(un, auteur=self.caissier, motif='x')
        self.assertEqual(m.warehouse, self.depot)

        deux = self.comptage(compte='1700', depots=[self.depot.id, self.reserve.id])
        [m2] = inscrire_ecart(deux, auteur=self.caissier, motif='y')
        self.assertIsNone(m2.warehouse)

    def test_elle_est_idempotente_et_ne_sort_pas_l_argent_deux_fois(self):
        c = self.comptage(compte='900')
        inscrire_ecart(c, auteur=self.caissier, motif='x')
        c.refresh_from_db()
        self.assertTrue(c.adjusted)
        with self.assertRaises(TransitionRefusee) as refus:
            inscrire_ecart(c, auteur=self.caissier, motif='x')
        self.assertEqual(str(refus.exception), DEJA_INSCRIT)
        self.assertEqual(
            CashMovement.objects.filter(movement_type='adjustment').count(), 1
        )

    def test_un_motif_vide_est_refuse(self):
        c = self.comptage(compte='900')
        with self.assertRaises(TransitionRefusee) as refus:
            inscrire_ecart(c, auteur=self.caissier, motif='   ')
        self.assertEqual(str(refus.exception), MOTIF_REQUIS)
        self.assertFalse(CashMovement.objects.filter(movement_type='adjustment').exists())

    def test_un_tiroir_juste_n_a_rien_a_inscrire(self):
        c = self.comptage(compte='1000')
        with self.assertRaises(TransitionRefusee) as refus:
            inscrire_ecart(c, auteur=self.caissier, motif='x')
        self.assertEqual(str(refus.exception), AUCUN_ECART)
