"""
Le moteur de règles, cas par cas.

Fonction pure : aucun accès à la base, d'où `SimpleTestCase`. Chaque cas porte
la décision qu'il tient ; un écart y est donc une règle qui a changé.
"""
from datetime import date, datetime, timedelta, timezone as tz
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from apps.partners.regles import (
    Agent,
    Conditions,
    Fermeture,
    Issue,
    Paiement,
    Partenaire,
    Periode,
    REGLES_VERSION,
    arrondir,
    evaluer,
)

KIN = ZoneInfo('Africa/Kinshasa')
DEBUT = datetime(2026, 1, 1, 8, 0, tzinfo=tz.utc)


def _t(jours=0, heures=0):
    return DEBUT + timedelta(days=jours, hours=heures)


def _paiement(montant='10', devise='USD', decimales=2, quand=None):
    return Paiement(Decimal(montant), devise, decimales, quand or _t(10))


def _partenaire(taux='20', debut=date(2026, 1, 1), fin=date(2026, 12, 31), fermetures=(), conditions=None):
    return Partenaire(
        id='P1',
        conditions=conditions or (Conditions(_t(0), Decimal(taux), debut, fin),),
        fermetures=fermetures,
    )


def _agent(taux='40', cree=None, desactive=None, debut=None, fin=None):
    return Agent(
        id='A1', cree_le=cree or _t(0),
        conditions=(Conditions(_t(0), Decimal(taux), debut, fin),),
        desactive_le=desactive,
    )


def _periode(partenaire=None, agent=None, depuis=None, jusqu_a=None):
    return Periode(depuis=depuis or _t(0), jusqu_a=jusqu_a, partenaire=partenaire, agent=agent)


def _verdict(paiement, periode):
    return evaluer(paiement, periode, fuseau=KIN)


class PartenaireSeulTests(SimpleTestCase):
    def test_le_taux_du_partenaire_sur_le_montant_paye(self):
        verdict = _verdict(_paiement('10'), _periode(_partenaire('20')))
        self.assertEqual(verdict.issue, Issue.COMMISSIONNE)
        self.assertEqual(verdict.regles_version, REGLES_VERSION)
        (ligne,) = verdict.lignes
        self.assertIsNone(ligne.debiteur, 'La plateforme doit au partenaire.')
        self.assertEqual(ligne.creancier, ('partner', 'P1'))
        self.assertEqual((ligne.assiette, ligne.taux, ligne.montant), (Decimal('10'), Decimal('20'), Decimal('2.00')))

    def test_le_franc_congolais_n_a_pas_de_decimales(self):
        (ligne,) = _verdict(_paiement('12345', 'CDF', 0), _periode(_partenaire('15'))).lignes
        self.assertEqual(ligne.montant, Decimal('1852'))

    def test_le_demi_s_arrondit_vers_le_haut(self):
        """⚠ 2,5 FC donne 3 FC, pas 2 : ROUND_HALF_UP, pas l'arrondi bancaire."""
        (ligne,) = _verdict(_paiement('5', 'CDF', 0), _periode(_partenaire('50'))).lignes
        self.assertEqual(ligne.montant, Decimal('3'))
        self.assertEqual(arrondir(Decimal('2.5'), 0), Decimal('3'))

    def test_un_montant_arrondi_a_zero_ne_donne_rien(self):
        verdict = _verdict(_paiement('0.01'), _periode(_partenaire('1')))
        self.assertEqual((verdict.issue, verdict.lignes), (Issue.MONTANT_NUL, ()))


class ContratTests(SimpleTestCase):
    def test_le_dernier_jour_du_contrat_compte_encore(self):
        partenaire = _partenaire(fin=date(2026, 1, 11))
        paye = datetime(2026, 1, 11, 20, 0, tzinfo=tz.utc)  # 21 h à Kinshasa, le 11
        self.assertEqual(_verdict(_paiement(quand=paye), _periode(partenaire)).issue, Issue.COMMISSIONNE)

    def test_le_jour_se_lit_a_kinshasa(self):
        """⚠ 23 h 30 UTC le 11 est déjà le 12 à Kinshasa : hors contrat."""
        partenaire = _partenaire(fin=date(2026, 1, 11))
        paye = datetime(2026, 1, 11, 23, 30, tzinfo=tz.utc)
        self.assertEqual(_verdict(_paiement(quand=paye), _periode(partenaire)).issue, Issue.HORS_CONTRAT)

    def test_avant_le_debut_du_contrat(self):
        partenaire = _partenaire(debut=date(2026, 2, 1))
        self.assertEqual(_verdict(_paiement(quand=_t(10)), _periode(partenaire)).issue, Issue.HORS_CONTRAT)

    def test_le_premier_jour_du_contrat_compte(self):
        partenaire = _partenaire(debut=date(2026, 1, 11))
        self.assertEqual(_verdict(_paiement(quand=_t(10)), _periode(partenaire)).issue, Issue.COMMISSIONNE)

    def test_un_contrat_sans_fin_rapporte_sans_limite(self):
        """Durée indéterminée : un paiement très lointain y rapporte encore."""
        partenaire = _partenaire(fin=None)
        tres_tard = datetime(2099, 6, 1, 8, 0, tzinfo=tz.utc)
        self.assertEqual(_verdict(_paiement(quand=tres_tard), _periode(partenaire)).issue, Issue.COMMISSIONNE)


class ChangementDeTauxTests(SimpleTestCase):
    def setUp(self):
        self.partenaire = _partenaire(conditions=(
            Conditions(_t(0), Decimal('20'), date(2026, 1, 1), date(2026, 12, 31)),
            Conditions(_t(20), Decimal('10'), date(2026, 1, 1), date(2026, 12, 31)),
        ))

    def test_un_nouveau_taux_ne_vaut_que_pour_les_paiements_suivants(self):
        avant = _verdict(_paiement('10', quand=_t(19)), _periode(self.partenaire))
        apres = _verdict(_paiement('10', quand=_t(21)), _periode(self.partenaire))
        self.assertEqual(avant.lignes[0].montant, Decimal('2.00'))
        self.assertEqual(apres.lignes[0].montant, Decimal('1.00'))

    def test_a_l_instant_meme_du_changement_le_nouveau_taux_vaut(self):
        verdict = _verdict(_paiement('10', quand=_t(20)), _periode(self.partenaire))
        self.assertEqual(verdict.lignes[0].taux, Decimal('10'))

    def test_avant_les_premieres_conditions_ce_sont_elles_qui_valent(self):
        """Rattachement rétroactif : le paiement précède la fiche du partenaire."""
        partenaire = _partenaire(conditions=(
            Conditions(_t(30), Decimal('20'), date(2026, 1, 1), date(2026, 12, 31)),
        ))
        verdict = _verdict(_paiement('10', quand=_t(5)), _periode(partenaire))
        self.assertEqual((verdict.issue, verdict.lignes[0].montant), (Issue.COMMISSIONNE, Decimal('2.00')))


class FermetureTests(SimpleTestCase):
    def test_partenaire_ferme_au_paiement(self):
        partenaire = _partenaire(fermetures=(Fermeture(_t(5)),))
        self.assertEqual(_verdict(_paiement(quand=_t(10)), _periode(partenaire)).issue, Issue.PARTENAIRE_FERME)

    def test_reactive_il_touche_sur_les_paiements_d_apres(self):
        partenaire = _partenaire(fermetures=(Fermeture(_t(5), _t(8)),))
        self.assertEqual(_verdict(_paiement(quand=_t(10)), _periode(partenaire)).issue, Issue.COMMISSIONNE)

    def test_reactive_il_ne_touche_rien_sur_la_periode_fermee(self):
        partenaire = _partenaire(fermetures=(Fermeture(_t(5), _t(8)),))
        self.assertEqual(_verdict(_paiement(quand=_t(6)), _periode(partenaire)).issue, Issue.PARTENAIRE_FERME)

    def test_l_instant_de_la_reouverture_compte(self):
        partenaire = _partenaire(fermetures=(Fermeture(_t(5), _t(8)),))
        self.assertEqual(_verdict(_paiement(quand=_t(8)), _periode(partenaire)).issue, Issue.COMMISSIONNE)


class AgentDePartenaireTests(SimpleTestCase):
    def test_l_agent_touche_une_part_de_la_commission_du_partenaire(self):
        verdict = _verdict(_paiement('10'), _periode(_partenaire('20'), _agent('40')))
        partenaire, agent = verdict.lignes
        self.assertEqual(partenaire.montant, Decimal('2.00'))
        self.assertEqual(agent.debiteur, 'P1', "C'est le partenaire qui doit à son agent.")
        self.assertEqual(agent.creancier, ('agent', 'A1'))
        self.assertEqual((agent.assiette, agent.montant), (Decimal('2.00'), Decimal('0.80')))

    def test_la_part_se_calcule_sur_le_montant_deja_arrondi(self):
        """9,99 × 15 % = 1,4985 → 1,50 ; 33 % de 1,50 = 0,495 → 0,50.
        Sur le montant brut on aurait 0,494505 → 0,49 : la marge tomberait faux."""
        verdict = _verdict(_paiement('9.99'), _periode(_partenaire('15'), _agent('33')))
        self.assertEqual([ligne.montant for ligne in verdict.lignes], [Decimal('1.50'), Decimal('0.50')])

    def test_agent_desactive_le_partenaire_garde_tout(self):
        verdict = _verdict(_paiement(quand=_t(10)), _periode(_partenaire(), _agent(desactive=_t(5))))
        self.assertEqual(verdict.issue, Issue.COMMISSIONNE)
        self.assertEqual([ligne.creancier for ligne in verdict.lignes], [('partner', 'P1')])
        self.assertEqual(verdict.lignes[0].montant, Decimal('2.00'))

    def test_desactive_a_l_instant_meme_du_paiement(self):
        verdict = _verdict(_paiement(quand=_t(10)), _periode(_partenaire(), _agent(desactive=_t(10))))
        self.assertEqual(len(verdict.lignes), 1)

    def test_desactive_apres_le_paiement_il_touche(self):
        verdict = _verdict(_paiement(quand=_t(10)), _periode(_partenaire(), _agent(desactive=_t(11))))
        self.assertEqual(len(verdict.lignes), 2)

    def test_un_agent_cree_apres_le_paiement_ne_touche_rien(self):
        """Rattachement rétroactif : l'agent n'existait pas encore."""
        verdict = _verdict(_paiement(quand=_t(10)), _periode(_partenaire(), _agent(cree=_t(12))))
        self.assertEqual(len(verdict.lignes), 1)

    def test_une_part_arrondie_a_zero_n_ouvre_pas_de_ligne(self):
        verdict = _verdict(_paiement('1', 'CDF', 0), _periode(_partenaire('100'), _agent('1')))
        self.assertEqual(len(verdict.lignes), 1)


class AgentDirectTests(SimpleTestCase):
    def _direct(self, **kw):
        kw.setdefault('debut', date(2026, 1, 1))
        kw.setdefault('fin', date(2026, 12, 31))
        return _agent('5', **kw)

    def test_un_pourcentage_du_paiement_du_par_la_plateforme(self):
        (ligne,) = _verdict(_paiement('10'), _periode(agent=self._direct())).lignes
        self.assertEqual((ligne.debiteur, ligne.creancier, ligne.montant), (None, ('agent', 'A1'), Decimal('0.50')))

    def test_hors_de_son_contrat(self):
        verdict = _verdict(_paiement(quand=_t(10)), _periode(agent=self._direct(fin=date(2026, 1, 5))))
        self.assertEqual(verdict.issue, Issue.HORS_CONTRAT)

    def test_desactive(self):
        verdict = _verdict(_paiement(quand=_t(10)), _periode(agent=self._direct(desactive=_t(3))))
        self.assertEqual(verdict.issue, Issue.AGENT_INACTIF)


class PeriodeTests(SimpleTestCase):
    def test_avant_le_rattachement(self):
        verdict = _verdict(_paiement(quand=_t(3)), _periode(_partenaire(), depuis=_t(5)))
        self.assertEqual(verdict.issue, Issue.HORS_PERIODE)

    def test_a_la_fin_du_rattachement_il_ne_compte_plus(self):
        verdict = _verdict(_paiement(quand=_t(8)), _periode(_partenaire(), jusqu_a=_t(8)))
        self.assertEqual(verdict.issue, Issue.HORS_PERIODE)

    def test_un_rattachement_sans_titulaire_est_une_erreur(self):
        with self.assertRaises(ValueError):
            _verdict(_paiement(), _periode())
