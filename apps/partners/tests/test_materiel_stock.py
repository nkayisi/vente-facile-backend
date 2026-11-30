"""
Le catalogue du matériel et le stock confié, au niveau des services.

Ce qui compte, et que chaque test épingle :

- le stock n'est JAMAIS négatif, et c'est la base qui le garantit en dernier ;
- deux niveaux : l'administration remet au partenaire (jamais à son agent), le
  partenaire redistribue ;
- l'administration ne reprend à l'agent d'un partenaire que « pour le compte »
  de ce partenaire, fermé ou dont l'agent est désactivé ;
- un nombre d'appareils est un entier, jamais une fraction.
"""
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase

from apps.partners import catalogue, services, stock
from apps.partners.journal import Acte, Role
from apps.partners.models import (
    EquipmentHolding, EquipmentItem, EquipmentPrice, EquipmentStockMovement, JournalEntry, PartnerEvent,
)
from apps.partners.refus import Refus

from ._monde import Monde


class _Base(Monde, TestCase):
    def setUp(self):
        self.construire_le_monde()
        self.terminal = catalogue.creer_article(
            nom='Terminal NB55', genre='terminal', prix={'USD': '120', 'CDF': '300000'}, par=self.admin,
        )

    def refus(self, code, fn, *a, **kw):
        with self.assertRaises(Refus) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.payload['code'], code, e.exception.payload)
        return e.exception


class CatalogueTests(_Base):
    def test_un_article_porte_ses_prix_par_devise(self):
        self.assertEqual(catalogue.prix_de(self.terminal, 'USD'), Decimal('120'))
        self.assertEqual(catalogue.prix_de(self.terminal, 'CDF'), Decimal('300000'))

    def test_un_nom_pris_est_refuse_sans_egard_a_la_casse(self):
        self.refus('nom_pris', catalogue.creer_article, nom='terminal nb55', genre='terminal', par=self.admin)

    def test_une_devise_hors_usd_et_cdf_est_refusee(self):
        self.refus('devise_inconnue', catalogue.poser_prix, self.terminal, devise='EUR', montant='10', par=self.admin)

    def test_un_franc_congolais_n_a_pas_de_decimale(self):
        self.refus('montant_illisible', catalogue.poser_prix, self.terminal, devise='CDF', montant='1.5', par=self.admin)

    def test_retirer_un_prix_rend_l_article_invendable_dans_cette_devise(self):
        catalogue.poser_prix(self.terminal, devise='CDF', montant=None, par=self.admin)
        self.assertIsNone(catalogue.prix_de(self.terminal, 'CDF'))
        self.assertFalse(EquipmentPrice.objects.filter(item=self.terminal, currency='CDF').exists())

    def test_un_prix_que_la_colonne_ne_porte_pas_est_refuse(self):
        """Quatorze chiffres dont deux décimales : au-delà, la base levait (500)."""
        self.refus('montant_illisible', catalogue.poser_prix, self.terminal, devise='USD', montant='1e12', par=self.admin)
        catalogue.poser_prix(self.terminal, devise='USD', montant='999999999999.99', par=self.admin)

    def test_un_prix_identique_n_ecrit_rien_au_journal(self):
        avant = JournalEntry.objects.filter(action=Acte.MATERIEL_PRIX).count()
        catalogue.poser_prix(self.terminal, devise='USD', montant='120', par=self.admin)
        self.assertEqual(JournalEntry.objects.filter(action=Acte.MATERIEL_PRIX).count(), avant)

    def test_modifier_garde_ce_qui_n_est_pas_transmis(self):
        catalogue.modifier_article(self.terminal, description='Écran tactile', par=self.admin)
        self.terminal.refresh_from_db()
        self.assertEqual((self.terminal.name, self.terminal.kind), ('Terminal NB55', 'terminal'))
        self.assertEqual(self.terminal.description, 'Écran tactile')


class RemettreTests(_Base):
    def test_l_admin_remet_au_partenaire_et_le_journal_le_dit(self):
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=3, par=self.admin)
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 3)
        m = EquipmentStockMovement.objects.get(holder_partner=self.partenaire)
        self.assertEqual((m.kind, m.units, m.balance_after), ('issue', 3, 3))
        self.assertTrue(JournalEntry.objects.filter(action=Acte.STOCK_REMIS).exists())

    def test_le_detenteur_est_prevenu(self):
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=2, par=self.admin)
        self.assertTrue(
            PartnerEvent.objects.filter(recipient=self.partenaire.user, kind=PartnerEvent.Kind.STOCK_RECEIVED).exists()
        )

    def test_l_admin_ne_remet_pas_a_l_agent_d_un_partenaire(self):
        self.refus('agent_d_un_partenaire', stock.remettre, self.terminal, agent=self.agent, unites=1, par=self.admin)

    def test_l_admin_remet_a_l_agent_direct(self):
        stock.remettre(self.terminal, agent=self.direct, unites=1, par=self.admin)
        self.assertEqual(stock.detenu(self.terminal, agent=self.direct), 1)

    def test_on_ne_remet_rien_a_un_partenaire_ferme(self):
        services.fermer_partenaire(self.partenaire, motif='Fin', par=self.admin)
        self.refus('compte_ferme', stock.remettre, self.terminal, partenaire=self.partenaire, unites=1, par=self.admin)

    def test_un_article_retire_ne_se_remet_plus(self):
        catalogue.modifier_article(self.terminal, actif=False, par=self.admin)
        self.refus('article_retire', stock.remettre, self.terminal, partenaire=self.partenaire, unites=1, par=self.admin)

    def test_un_et_un_seul_detenteur(self):
        """Sans détenteur, le verrou levait une erreur 500 ; avec les deux, l'agent
        était ignoré et les appareils partaient chez le partenaire, en silence."""
        for geste in (stock.remettre, stock.reprendre):
            with self.subTest(geste=geste.__name__, detenteur='aucun'):
                self.refus('detenteur_invalide', geste, self.terminal, unites=1, par=self.admin)
            with self.subTest(geste=geste.__name__, detenteur='les deux'):
                self.refus('detenteur_invalide', geste, self.terminal, partenaire=self.partenaire,
                           agent=self.direct, unites=1, par=self.admin)
        self.refus('detenteur_invalide', stock.ajuster, self.terminal, unites=1, motif='Recompte du mois',
                   par=self.admin)
        self.assertFalse(EquipmentHolding.objects.exists())

    def test_une_fraction_d_appareil_est_refusee(self):
        # Le dernier dépassait la colonne entière : une erreur 500, pas un refus nommé.
        for saisie in ('1.5', '2,0', '0', '-1', '', 'deux', True, '100001', '10000000000'):
            with self.subTest(saisie=saisie):
                self.refus('nombre_illisible', stock.remettre, self.terminal, partenaire=self.partenaire,
                           unites=saisie, par=self.admin)


class ReprendreTests(_Base):
    def setUp(self):
        super().setUp()
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=5, par=self.admin)
        stock.transferer(
            self.terminal, partenaire=self.partenaire, agent=self.agent, unites=2, sens=stock.Sens.VERS_AGENT,
            par=self.partenaire.user,
        )

    def test_l_admin_reprend_au_partenaire(self):
        stock.reprendre(self.terminal, partenaire=self.partenaire, unites=3, par=self.admin)
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 0)

    def test_on_ne_reprend_pas_plus_que_ce_qui_est_detenu(self):
        e = self.refus('stock_insuffisant', stock.reprendre, self.terminal, partenaire=self.partenaire,
                       unites=4, par=self.admin)
        self.assertEqual((e.payload['held'], e.payload['requested']), (3, 4))
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 3, 'Rien ne bouge sur un refus.')

    def test_l_admin_ne_reprend_pas_a_l_agent_d_un_partenaire_actif(self):
        self.refus('agent_d_un_partenaire', stock.reprendre, self.terminal, agent=self.agent, unites=1, par=self.admin)

    def test_l_admin_reprend_pour_le_compte_d_un_partenaire_ferme(self):
        services.fermer_partenaire(self.partenaire, motif='Fin', par=self.admin)
        m = stock.reprendre(self.terminal, agent=self.agent, unites=2, par=self.admin)
        self.assertTrue(m.on_behalf)
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 0)

    def test_l_admin_reprend_pour_le_compte_a_un_agent_desactive(self):
        services.desactiver_agent(self.agent, motif='Départ', par=self.partenaire.user, role=Role.PARTENAIRE)
        m = stock.reprendre(self.terminal, agent=self.agent, unites=1, par=self.admin)
        self.assertTrue(m.on_behalf)


class TransfertTests(_Base):
    def setUp(self):
        super().setUp()
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=4, par=self.admin)

    def test_le_partenaire_confie_a_son_agent_en_deux_lignes_liees(self):
        sortie, entree = stock.transferer(
            self.terminal, partenaire=self.partenaire, agent=self.agent, unites=3,
            sens=stock.Sens.VERS_AGENT, par=self.partenaire.user,
        )
        self.assertEqual((sortie.units, entree.units), (-3, 3))
        self.assertEqual(sortie.group_id, entree.group_id)
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 1)
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 3)

    def test_le_partenaire_ne_confie_pas_plus_qu_il_ne_detient(self):
        self.refus('stock_insuffisant', stock.transferer, self.terminal, partenaire=self.partenaire,
                   agent=self.agent, unites=5, sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 0, "L'entrée n'est pas écrite pour rien.")

    def test_le_partenaire_reprend_a_son_agent_meme_desactive(self):
        stock.transferer(self.terminal, partenaire=self.partenaire, agent=self.agent, unites=2,
                         sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)
        services.desactiver_agent(self.agent, motif='Départ', par=self.partenaire.user, role=Role.PARTENAIRE)
        stock.transferer(self.terminal, partenaire=self.partenaire, agent=self.agent, unites=2,
                         sens=stock.Sens.VERS_PARTENAIRE, par=self.partenaire.user)
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 4)

    def test_on_ne_confie_rien_a_un_agent_desactive(self):
        services.desactiver_agent(self.agent, motif='Départ', par=self.partenaire.user, role=Role.PARTENAIRE)
        self.refus('compte_ferme', stock.transferer, self.terminal, partenaire=self.partenaire, agent=self.agent,
                   unites=1, sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)

    def test_l_agent_d_un_autre_partenaire_est_refuse(self):
        self.refus('agent_etranger', stock.transferer, self.terminal, partenaire=self.partenaire, agent=self.direct,
                   unites=1, sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)


class AjustementTests(_Base):
    def test_un_ajustement_exige_un_motif(self):
        self.refus('motif_requis', stock.ajuster, self.terminal, partenaire=self.partenaire, unites=2,
                   motif='', par=self.admin)

    def test_un_ajustement_negatif_ne_passe_pas_sous_zero(self):
        stock.ajuster(self.terminal, partenaire=self.partenaire, unites=2, motif='Recomptage', par=self.admin)
        self.refus('stock_insuffisant', stock.ajuster, self.terminal, partenaire=self.partenaire, unites=-3,
                   motif='Appareil perdu', par=self.admin)
        stock.ajuster(self.terminal, partenaire=self.partenaire, unites=-2, motif='Appareil perdu', par=self.admin)
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 0)


class BaseRefuseLeNegatifTests(_Base):
    """La dernière ligne de défense : même un code qui contournerait le service
    ne peut pas écrire un solde négatif."""

    def test_la_base_refuse_un_solde_negatif(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            EquipmentHolding.objects.create(item=self.terminal, holder_partner=self.partenaire, units=-1)

    def test_le_solde_est_celui_du_grand_livre(self):
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=5, par=self.admin)
        stock.reprendre(self.terminal, partenaire=self.partenaire, unites=2, par=self.admin)
        stock.ajuster(self.terminal, partenaire=self.partenaire, unites=1, motif='Recomptage', par=self.admin)
        somme = sum(EquipmentStockMovement.objects.filter(holder_partner=self.partenaire).values_list('units', flat=True))
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), somme)
        self.assertEqual(somme, 4)

    def test_un_article_confie_ne_peut_pas_etre_supprime(self):
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=1, par=self.admin)
        with self.assertRaises(ProtectedError), transaction.atomic():
            EquipmentItem.objects.filter(pk=self.terminal.pk).delete()
