"""
Les ventes de matériel, de la déclaration à la commission.

Ce que chaque groupe épingle :

- une vente ne porte que des appareils DÉTENUS, au prix du CATALOGUE, et le
  stock sort dès la déclaration ;
- elle se JUGE au jour de la vente, mais ne rapporte qu'une fois RÉGLÉE ;
- la chaîne est celle des abonnements : le partenaire touche son taux
  matériel, son agent une part de cette commission, que le partenaire doit ;
- annuler rend le stock ; une vente réglée ne s'annule que par l'administration,
  et ses commissions sont contrepassées ;
- l'argent encaissé prime : une évaluation impossible ne défait pas la
  confirmation.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.partners import catalogue, evaluation_materiel, services, stock, ventes_materiel
from apps.partners.journal import Role
from apps.partners.lectures import origine_de
from apps.partners.models import Anomaly, CommissionLine, EquipmentSale, PartnerEvent
from apps.partners.refus import Refus
from apps.partners.versements import du_par

from ._monde import Monde, il_y_a, jour


class _Base(Monde, TestCase):
    def setUp(self):
        self.construire_le_monde()
        self.terminal = catalogue.creer_article(
            nom='Terminal NB55', genre='terminal', prix={'USD': '120', 'CDF': '300000'}, par=self.admin,
        )
        self.imprimante = catalogue.creer_article(
            nom='Imprimante T58', genre='printer', prix={'USD': '40'}, par=self.admin,
        )
        # Taux matériel : 10 % au partenaire, 50 % de sa commission à son agent,
        # 8 % à l'agent direct.
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        services.nouvelles_conditions_agent(self.agent, equipment_rate='50', par=self.partenaire.user, role=Role.PARTENAIRE)
        services.nouvelles_conditions_agent(
            self.direct, equipment_rate='8', contract_start=jour(-400), contract_end=jour(400),
            par=self.admin, role=Role.ADMIN,
        )
        # Les conditions matériel sont nées « maintenant » : on les antidate (après
        # les premières, nées il y a 500 jours) pour couvrir les ventes passées.
        for titulaire in (self.partenaire, self.agent, self.direct):
            titulaire.terms.filter(valid_from__gt=il_y_a(1)).update(valid_from=il_y_a(450))
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=5, par=self.admin)
        stock.remettre(self.imprimante, partenaire=self.partenaire, unites=5, par=self.admin)
        stock.transferer(self.terminal, partenaire=self.partenaire, agent=self.agent, unites=2,
                         sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)
        stock.remettre(self.terminal, agent=self.direct, unites=2, par=self.admin)

    def refus(self, code, fn, *a, **kw):
        with self.assertRaises(Refus) as e:
            fn(*a, **kw)
        self.assertEqual(e.exception.payload['code'], code, e.exception.payload)
        return e.exception

    def declarer_par_l_agent(self, units=1, devise='USD', **kw):
        kw.setdefault('nom', 'Pharmacie du Coin')
        kw.setdefault('telephone', '+243 990 000 001')
        return ventes_materiel.declarer(
            agent=self.agent, lignes=[{'item': str(self.terminal.pk), 'units': units}], devise=devise,
            par=self.agent.user, role=Role.AGENT, **kw,
        )


class DeclarationTests(_Base):
    def test_le_total_vient_du_catalogue_et_le_stock_sort(self):
        vente = ventes_materiel.declarer(
            partenaire=self.partenaire,
            lignes=[{'item': str(self.terminal.pk), 'units': 2}, {'item': str(self.imprimante.pk), 'units': 1}],
            devise='USD', nom='Boutique Lumière', telephone='0990000002',
            par=self.partenaire.user, role=Role.PARTENAIRE,
        )
        self.assertEqual(vente.total, Decimal('280'))
        self.assertEqual(vente.status, EquipmentSale.Status.AWAITING_PAYMENT)
        self.assertTrue(vente.number.startswith(f'VM-{timezone.localdate().year}-'))
        self.assertEqual(stock.detenu(self.terminal, partenaire=self.partenaire), 1)
        self.assertEqual(stock.detenu(self.imprimante, partenaire=self.partenaire), 4)
        self.assertEqual({(l.item.name, l.units, l.unit_price) for l in vente.lines.all()}, {
            ('Terminal NB55', 2, Decimal('120.00')), ('Imprimante T58', 1, Decimal('40.00')),
        })

    def test_un_prix_change_ensuite_ne_touche_pas_la_vente(self):
        vente = self.declarer_par_l_agent()
        catalogue.poser_prix(self.terminal, devise='USD', montant='999', par=self.admin)
        vente.refresh_from_db()
        self.assertEqual(vente.total, Decimal('120'))

    def test_on_ne_vend_pas_un_appareil_qu_on_ne_detient_pas(self):
        e = self.refus('stock_insuffisant', self.declarer_par_l_agent, units=3)
        self.assertEqual(e.payload['held'], 2)
        self.assertFalse(EquipmentSale.objects.exists(), 'Rien ne naît sur un refus.')

    def test_une_devise_sans_prix_ne_se_vend_pas(self):
        self.refus('sans_prix', ventes_materiel.declarer, partenaire=self.partenaire,
                   lignes=[{'item': str(self.imprimante.pk), 'units': 1}], devise='CDF',
                   nom='X', telephone='0990000002', par=self.partenaire.user, role=Role.PARTENAIRE)

    def test_le_franc_congolais_se_vend_sans_decimale(self):
        vente = self.declarer_par_l_agent(devise='CDF')
        self.assertEqual((vente.total, vente.decimals), (Decimal('300000'), 0))

    def test_un_client_libre_exige_un_nom_et_un_telephone(self):
        self.refus('acheteur_requis', self.declarer_par_l_agent, nom='', telephone='0990000002')
        self.refus('telephone_requis', self.declarer_par_l_agent, nom='Client', telephone='12')

    def test_une_boutique_doit_etre_l_une_des_siennes(self):
        self.refus('boutique_etrangere', self.declarer_par_l_agent, organisation_id=str(self.org.pk), nom='')

    def test_sa_propre_boutique_est_acceptee(self):
        boutique = self.etablissement('Boutique Awa')
        self.rattacher(boutique, partenaire=self.partenaire, agent=self.agent)
        vente = self.declarer_par_l_agent(organisation_id=str(boutique.pk), nom='', telephone='')
        self.assertEqual(vente.buyer_organization, boutique)

    def test_un_article_en_double_est_refuse(self):
        self.refus('article_en_double', ventes_materiel.declarer, agent=self.agent,
                   lignes=[{'item': str(self.terminal.pk), 'units': 1}, {'item': str(self.terminal.pk), 'units': 1}],
                   devise='USD', nom='X', telephone='0990000002', par=self.agent.user, role=Role.AGENT)

    def test_un_agent_desactive_ne_vend_plus(self):
        services.desactiver_agent(self.agent, motif='Départ', par=self.partenaire.user, role=Role.PARTENAIRE)
        self.refus('compte_ferme', self.declarer_par_l_agent)

    def test_le_vendeur_ne_date_pas_sa_vente(self):
        avant = timezone.now()
        vente = self.declarer_par_l_agent()
        self.assertGreaterEqual(vente.sold_at, avant)


class CommissionTests(_Base):
    def test_une_vente_declaree_ne_rapporte_rien(self):
        self.declarer_par_l_agent()
        self.assertFalse(CommissionLine.objects.filter(origin='equipment').exists())

    def test_l_encaissement_ouvre_les_deux_lignes(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), reference='Reçu 12', par=self.admin)
        self.assertEqual(vente.status, EquipmentSale.Status.CONFIRMED)
        self.assertEqual(vente.outcome, 'commissioned')
        p = CommissionLine.objects.get(equipment_sale=vente, creditor_partner=self.partenaire)
        a = CommissionLine.objects.get(equipment_sale=vente, creditor_agent=self.agent)
        self.assertEqual((p.amount, p.debtor_partner), (Decimal('12.00'), None))
        self.assertEqual((a.amount, a.debtor_partner), (Decimal('6.00'), self.partenaire))
        self.assertEqual(du_par(agent=self.agent, debiteur=self.partenaire, devise='USD'), Decimal('6.00'))

    def test_le_vendeur_est_prevenu_que_sa_vente_est_reglee(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        for compte in (self.agent.user, self.partenaire.user):
            self.assertTrue(PartnerEvent.objects.filter(
                recipient=compte, kind=PartnerEvent.Kind.EQUIPMENT_SALE_SETTLED, dedup_key=str(vente.pk),
            ).exists())

    def test_l_agent_direct_touche_son_taux_materiel(self):
        vente = ventes_materiel.declarer(
            agent=self.direct, lignes=[{'item': str(self.terminal.pk), 'units': 1}], devise='USD',
            nom='Client', telephone='0990000003', par=self.direct.user, role=Role.AGENT,
        )
        ventes_materiel.encaisser(vente, par=self.admin)
        ligne = CommissionLine.objects.get(equipment_sale=vente)
        self.assertEqual((ligne.creditor_agent, ligne.amount, ligne.debtor_partner), (self.direct, Decimal('9.60'), None))

    def test_sans_taux_materiel_rien_n_est_du(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate=None, contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        self.assertEqual(vente.outcome, 'not_eligible')
        self.assertFalse(vente.commission_lines.exists())
        # La notification ne doit pas annoncer une commission qui n'existe pas.
        evenement = PartnerEvent.objects.get(
            recipient=self.agent.user, kind=PartnerEvent.Kind.EQUIPMENT_SALE_SETTLED, dedup_key=str(vente.pk),
        )
        self.assertEqual(evenement.payload['outcome'], 'not_eligible')

    def test_la_vente_se_juge_au_jour_de_la_vente_pas_a_l_encaissement(self):
        """Déclarée dans le contrat, réglée après sa fin : elle rapporte."""
        vente = self.declarer_par_l_agent()
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(-1), par=self.admin,
        )
        EquipmentSale.objects.filter(pk=vente.pk).update(sold_at=il_y_a(2))
        vente = ventes_materiel.encaisser(vente, par=self.admin)
        self.assertEqual(vente.outcome, 'commissioned')

    def test_un_rattrapage_se_compte_depuis_la_confirmation(self):
        """Vendue le mois dernier, réglée ce mois-ci : une commission NORMALE."""
        vente = self.declarer_par_l_agent()
        EquipmentSale.objects.filter(pk=vente.pk).update(sold_at=il_y_a(40))
        vente = ventes_materiel.encaisser(vente, par=self.admin)
        self.assertEqual(set(vente.commission_lines.values_list('kind', flat=True)), {'normal'})

    def test_une_evaluation_reprise_le_mois_suivant_est_un_rattrapage(self):
        vente = self.declarer_par_l_agent()
        with mock.patch.object(evaluation_materiel, 'juger', side_effect=RuntimeError('panne')):
            ventes_materiel.encaisser(vente, par=self.admin)
        evaluation_materiel.balayer(maintenant=timezone.now() + timedelta(days=40))
        vente.refresh_from_db()
        self.assertEqual(set(vente.commission_lines.values_list('kind', flat=True)), {'catch_up'})

    def test_l_argent_encaisse_prime_sur_une_evaluation_impossible(self):
        vente = self.declarer_par_l_agent()
        with mock.patch.object(evaluation_materiel, 'juger', side_effect=RuntimeError('panne')):
            vente = ventes_materiel.encaisser(vente, par=self.admin)
        self.assertEqual(vente.status, EquipmentSale.Status.CONFIRMED)
        self.assertIsNone(vente.evaluated_at)
        self.assertTrue(Anomaly.objects.filter(kind='equipment_evaluation_failed', payload__sale_id=str(vente.pk)).exists())
        bilan = evaluation_materiel.balayer()
        self.assertEqual(bilan['ventes_evaluees'], 1)
        self.assertEqual(vente.commission_lines.count(), 2)

    def test_une_notification_manquee_n_est_pas_une_evaluation_impossible(self):
        """La notification suit l'évaluation, dans son propre point de sauvegarde :
        son échec ne défait ni la confirmation ni les lignes, et ne se déclare pas
        « évaluation impossible »."""
        vente = self.declarer_par_l_agent()
        with mock.patch.object(evaluation_materiel, 'signaler', side_effect=RuntimeError('panne')):
            vente = ventes_materiel.encaisser(vente, par=self.admin)
        self.assertEqual(vente.status, EquipmentSale.Status.CONFIRMED)
        self.assertIsNotNone(vente.evaluated_at)
        self.assertEqual(vente.commission_lines.count(), 2)
        self.assertFalse(Anomaly.objects.filter(kind='equipment_evaluation_failed').exists())

    def test_l_evaluation_est_idempotente(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        evaluation_materiel.evaluer(vente.pk)
        evaluation_materiel.balayer()
        self.assertEqual(vente.commission_lines.count(), 2)

    def test_on_n_encaisse_pas_deux_fois(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        self.refus('vente_deja_reglee', ventes_materiel.encaisser, vente, par=self.admin)


class EnregistrementTests(_Base):
    def test_l_admin_enregistre_une_vente_faite_hier(self):
        vente = ventes_materiel.enregistrer(
            partenaire=self.partenaire, lignes=[{'item': str(self.imprimante.pk), 'units': 2}], devise='USD',
            nom='Quincaillerie', telephone='0990000004', vendu_le=jour(-1), reference='Bordereau 7', par=self.admin,
        )
        self.assertEqual(vente.status, EquipmentSale.Status.CONFIRMED)
        self.assertEqual(timezone.localtime(vente.sold_at).date(), jour(-1))
        self.assertEqual(vente.cash_reference, 'Bordereau 7')
        self.assertEqual(stock.detenu(self.imprimante, partenaire=self.partenaire), 3)
        self.assertEqual(CommissionLine.objects.get(equipment_sale=vente).amount, Decimal('8.00'))

    def test_une_date_future_est_refusee(self):
        self.refus('date_future', ventes_materiel.enregistrer, partenaire=self.partenaire,
                   lignes=[{'item': str(self.imprimante.pk), 'units': 1}], devise='USD', nom='X',
                   telephone='0990000004', vendu_le=jour(1), par=self.admin)

    def test_l_admin_ne_vend_pas_ce_que_le_vendeur_ne_detient_pas(self):
        self.refus('stock_insuffisant', ventes_materiel.enregistrer, agent=self.direct,
                   lignes=[{'item': str(self.imprimante.pk), 'units': 1}], devise='USD', nom='X',
                   telephone='0990000004', par=self.admin)

    def test_l_apercu_n_ecrit_rien(self):
        total, verdict = ventes_materiel.apercu(
            agent=self.agent, lignes=[{'item': str(self.terminal.pk), 'units': 2}], devise='USD',
        )
        self.assertEqual(total, Decimal('240'))
        self.assertEqual([l.montant for l in verdict.lignes], [Decimal('24.00'), Decimal('12.00')])
        self.assertFalse(EquipmentSale.objects.exists())
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 2)


class AnnulationTests(_Base):
    def test_annuler_rend_le_stock(self):
        vente = self.declarer_par_l_agent(units=2)
        ventes_materiel.annuler(vente, motif='Client parti', par=self.agent.user, role=Role.AGENT, agent=self.agent)
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 2)
        vente.refresh_from_db()
        self.assertEqual(vente.status, EquipmentSale.Status.CANCELLED)

    def test_le_partenaire_annule_la_vente_de_son_agent(self):
        vente = self.declarer_par_l_agent()
        ventes_materiel.annuler(vente, motif='Erreur de saisie', par=self.partenaire.user, role=Role.PARTENAIRE,
                                partenaire=self.partenaire)
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 2)

    def test_un_autre_vendeur_ne_l_annule_pas(self):
        vente = self.declarer_par_l_agent()
        self.refus('vente_etrangere', ventes_materiel.annuler, vente, motif='Pas à moi', par=self.direct.user,
                   role=Role.AGENT, agent=self.direct)

    def test_une_annulation_exige_un_motif(self):
        self.refus('motif_requis', ventes_materiel.annuler, self.declarer_par_l_agent(), motif='', par=self.admin,
                   role=Role.ADMIN)

    def test_une_vente_reglee_ne_s_annule_que_par_l_admin(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        self.refus('vente_deja_reglee', ventes_materiel.annuler, vente, motif='Remboursé', par=self.agent.user,
                   role=Role.AGENT, agent=self.agent)

    def test_annuler_une_vente_reglee_contrepasse_et_rend_le_stock(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        ventes_materiel.annuler(vente, motif='Appareil rendu, remboursé', par=self.admin, role=Role.ADMIN)
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 2)
        self.assertEqual(vente.commission_lines.filter(kind='reversal').count(), 2)
        self.assertEqual(du_par(agent=self.agent, debiteur=self.partenaire, devise='USD'), Decimal('0'))
        self.assertEqual(du_par(partenaire=self.partenaire, devise='USD'), Decimal('0'))


class OrigineTests(_Base):
    def test_une_ligne_de_materiel_se_lit_sans_rattachement(self):
        vente = ventes_materiel.encaisser(self.declarer_par_l_agent(), par=self.admin)
        origine = origine_de(vente.commission_lines.first())
        self.assertEqual(origine['origin'], 'equipment')
        self.assertIsNone(origine['organization'])
        self.assertEqual((origine['label'], origine['reference']), ('Pharmacie du Coin', vente.number))

    def test_une_ligne_d_abonnement_garde_son_origine(self):
        self.rattacher(self.org, partenaire=self.partenaire)
        paiement = self.paiement(montant='10')
        from apps.partners.evaluation import evaluer_paiement

        evaluer_paiement(paiement.pk)
        ligne = CommissionLine.objects.filter(origin='subscription').first()
        self.assertEqual(origine_de(ligne)['reference'], paiement.reference)
