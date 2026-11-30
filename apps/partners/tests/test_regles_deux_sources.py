"""
Les règles à DEUX SOURCES (décision du 2026-11-29) : les abonnements et le matériel.

Chaque personne a deux taux, chacun facultatif. Un taux vide ne rapporte rien sur
cette source ; une part d'agent vide laisse tout au partenaire ; la vente de
matériel se juge au JOUR DE LA VENTE.
"""
from datetime import date, datetime, timedelta, timezone as tz
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from apps.partners.regles import (
    Agent, Conditions, Fermeture, Issue, Paiement, Partenaire, Periode, REGLES_VERSION, Vendeur,
    evaluer, evaluer_vente,
)

KIN = ZoneInfo('Africa/Kinshasa')
DEBUT = datetime(2026, 1, 1, 8, 0, tzinfo=tz.utc)


def _t(jours=0):
    return DEBUT + timedelta(days=jours)


def _d(valeur):
    return None if valeur is None else Decimal(valeur)


def _partenaire(taux='20', materiel='10', fin=date(2026, 12, 31), fermetures=()):
    return Partenaire('P1', (Conditions(_t(0), _d(taux), date(2026, 1, 1), fin, _d(materiel)),), fermetures)


def _agent(part='40', part_materiel='50', desactive=None, debut=None, fin=None):
    return Agent('A1', _t(0), (Conditions(_t(0), _d(part), debut, fin, _d(part_materiel)),), desactive)


def _vente(total='200', quand=None, devise='USD', decimales=2):
    return Paiement(Decimal(total), devise, decimales, quand or _t(10))


def _abonnement(montant='10', quand=None):
    return Paiement(Decimal(montant), 'USD', 2, quand or _t(10))


class MaterielTests(SimpleTestCase):
    def test_la_version_des_regles_est_montee(self):
        self.assertEqual(REGLES_VERSION, 2)

    def test_le_partenaire_touche_son_taux_materiel_sur_le_total(self):
        v = evaluer_vente(_vente('200'), Vendeur(partenaire=_partenaire()), fuseau=KIN)
        self.assertEqual(v.issue, Issue.COMMISSIONNE)
        (ligne,) = v.lignes
        self.assertEqual(ligne.creancier, ('partner', 'P1'))
        self.assertIsNone(ligne.debiteur)
        self.assertEqual((ligne.assiette, ligne.taux, ligne.montant), (Decimal('200'), Decimal('10'), Decimal('20.00')))

    def test_l_agent_du_partenaire_touche_sa_part_materiel(self):
        """10 % × 50 % = 5 % de la vente, dus par le partenaire."""
        v = evaluer_vente(_vente('200'), Vendeur(partenaire=_partenaire(), agent=_agent()), fuseau=KIN)
        p, a = v.lignes
        self.assertEqual(p.montant, Decimal('20.00'))
        self.assertEqual(a.debiteur, 'P1')
        self.assertEqual(a.creancier, ('agent', 'A1'))
        self.assertEqual((a.assiette, a.taux, a.montant), (Decimal('20.00'), Decimal('50'), Decimal('10.00')))

    def test_le_taux_materiel_s_applique_au_materiel_pas_le_taux_abonnement(self):
        v = evaluer_vente(_vente('100'), Vendeur(partenaire=_partenaire(taux='20', materiel='5')), fuseau=KIN)
        self.assertEqual(v.lignes[0].taux, Decimal('5'))

    def test_sans_taux_materiel_le_partenaire_ne_touche_rien(self):
        v = evaluer_vente(_vente(), Vendeur(partenaire=_partenaire(materiel=None)), fuseau=KIN)
        self.assertEqual(v.issue, Issue.NON_ELIGIBLE)
        self.assertEqual(v.lignes, ())

    def test_sans_taux_materiel_du_partenaire_son_agent_ne_touche_rien_non_plus(self):
        v = evaluer_vente(
            _vente(), Vendeur(partenaire=_partenaire(materiel=None), agent=_agent(part_materiel='50')), fuseau=KIN,
        )
        self.assertEqual(v.issue, Issue.NON_ELIGIBLE)
        self.assertEqual(v.lignes, ())

    def test_sans_part_materiel_le_partenaire_garde_tout(self):
        v = evaluer_vente(_vente('200'), Vendeur(partenaire=_partenaire(), agent=_agent(part_materiel=None)), fuseau=KIN)
        (ligne,) = v.lignes
        self.assertEqual(ligne.creancier, ('partner', 'P1'))
        self.assertEqual(ligne.montant, Decimal('20.00'))

    def test_l_agent_direct_touche_son_taux_materiel(self):
        agent = _agent(part='5', part_materiel='8', debut=date(2026, 1, 1))
        v = evaluer_vente(_vente('150'), Vendeur(agent=agent), fuseau=KIN)
        (ligne,) = v.lignes
        self.assertIsNone(ligne.debiteur)
        self.assertEqual((ligne.creancier, ligne.montant), (('agent', 'A1'), Decimal('12.00')))

    def test_l_agent_direct_sans_taux_materiel_ne_touche_rien(self):
        v = evaluer_vente(_vente(), Vendeur(agent=_agent(part='5', part_materiel=None, debut=date(2026, 1, 1))), fuseau=KIN)
        self.assertEqual(v.issue, Issue.NON_ELIGIBLE)

    def test_la_vente_se_juge_au_jour_de_la_vente(self):
        """Faite le dernier jour du contrat, elle rapporte, même réglée après."""
        partenaire = _partenaire(fin=date(2026, 1, 11))
        dans = evaluer_vente(_vente(quand=_t(10)), Vendeur(partenaire=partenaire), fuseau=KIN)
        apres = evaluer_vente(_vente(quand=_t(11)), Vendeur(partenaire=partenaire), fuseau=KIN)
        self.assertEqual(dans.issue, Issue.COMMISSIONNE)
        self.assertEqual(apres.issue, Issue.HORS_CONTRAT)

    def test_un_partenaire_ferme_au_jour_de_la_vente_ne_touche_rien(self):
        partenaire = _partenaire(fermetures=(Fermeture(_t(5)),))
        v = evaluer_vente(_vente(quand=_t(10)), Vendeur(partenaire=partenaire), fuseau=KIN)
        self.assertEqual(v.issue, Issue.PARTENAIRE_FERME)

    def test_un_agent_desactive_au_jour_de_la_vente_laisse_tout_au_partenaire(self):
        v = evaluer_vente(
            _vente('200', quand=_t(10)),
            Vendeur(partenaire=_partenaire(), agent=_agent(desactive=_t(5))), fuseau=KIN,
        )
        (ligne,) = v.lignes
        self.assertEqual(ligne.creancier, ('partner', 'P1'))

    def test_le_franc_congolais_sans_decimales(self):
        v = evaluer_vente(_vente('125000', devise='CDF', decimales=0), Vendeur(partenaire=_partenaire(materiel='7')), fuseau=KIN)
        self.assertEqual(v.lignes[0].montant, Decimal('8750'))

    def test_la_part_de_l_agent_porte_sur_le_montant_deja_arrondi(self):
        """7 % de 350 FC = 24,5 → 25 ; la moitié de 25 = 12,5 → 13. Sur le montant
        non arrondi, 12,25 donnerait 12 : la marge du partenaire tomberait fausse."""
        v = evaluer_vente(
            _vente('350', devise='CDF', decimales=0),
            Vendeur(partenaire=_partenaire(materiel='7'), agent=_agent(part_materiel='50')), fuseau=KIN,
        )
        p, a = v.lignes
        self.assertEqual((p.montant, a.assiette, a.montant), (Decimal('25'), Decimal('25'), Decimal('13')))


class AbonnementsTauxVideTests(SimpleTestCase):
    """Les abonnements gardent leur règle ; un taux vide n'y rapporte rien."""

    def test_un_partenaire_sans_taux_abonnement_ne_touche_rien(self):
        v = evaluer(_abonnement(), Periode(depuis=_t(0), partenaire=_partenaire(taux=None)), fuseau=KIN)
        self.assertEqual(v.issue, Issue.NON_ELIGIBLE)

    def test_sans_part_abonnement_le_partenaire_garde_tout(self):
        v = evaluer(
            _abonnement('10'), Periode(depuis=_t(0), partenaire=_partenaire(), agent=_agent(part=None)), fuseau=KIN,
        )
        (ligne,) = v.lignes
        self.assertEqual((ligne.creancier, ligne.montant), (('partner', 'P1'), Decimal('2.00')))

    def test_un_agent_direct_sans_taux_abonnement_ne_touche_rien(self):
        v = evaluer(
            _abonnement(), Periode(depuis=_t(0), agent=_agent(part=None, part_materiel='8', debut=date(2026, 1, 1))),
            fuseau=KIN,
        )
        self.assertEqual(v.issue, Issue.NON_ELIGIBLE)

    def test_le_taux_materiel_ne_s_applique_jamais_a_un_abonnement(self):
        v = evaluer(_abonnement('10'), Periode(depuis=_t(0), partenaire=_partenaire(taux='20', materiel='90')), fuseau=KIN)
        self.assertEqual(v.lignes[0].taux, Decimal('20'))
