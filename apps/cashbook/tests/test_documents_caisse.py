"""
Les documents de caisse : une colonne par devise, une colonne convertie dès deux
devises, et le même contenu que l'écran.

Le fichier est comparé à la réponse JSON de la même fenêtre : un document qui
dirait autre chose que l'écran qui l'a déclenché est le défaut que ce socle
existe pour empêcher.
"""
from decimal import Decimal

from apps.cashbook.reports import build_daily_cash_report
from apps.cashbook.models import CashMovement
from apps.cashbook.tests.test_bilan_caisse import _MoisDuGerant
from apps.core.exports import _largeurs_pdf, currency_decimals, format_number
from apps.settings.models import Currency

BASE = '/api/v1/cash-movements'


class _Document(_MoisDuGerant):
    def setUp(self):
        super().setUp()
        Currency.objects.update_or_create(
            code='CDF', defaults={'name': 'Franc congolais', 'symbol': 'FC', 'decimal_places': 0},
        )
        Currency.objects.update_or_create(
            code='USD', defaults={'name': 'Dollar', 'symbol': '$', 'decimal_places': 2},
        )

    def lignes_du_csv(self, **params):
        r = self.client.get(f'{BASE}/export-report/', {'export_format': 'csv', **params})
        self.assertEqual(r.status_code, 200, r.content[:300])
        return [
            [c.strip('"') for c in l.split(';')]
            for l in r.content.decode('utf-8-sig').splitlines()
        ]

    def tableau(self, en_tete, **params):
        """Les rangées du tableau d'un CSV, à partir de sa ligne d'en-tête."""
        lignes = self.lignes_du_csv(**params)
        # ⚠ La ligne de filtre « Période ; Octobre 2026 » commence aussi par
        # « Période » : l'en-tête du tableau est celle qui porte des colonnes.
        debut = next(i for i, l in enumerate(lignes) if l[0] == en_tete and len(l) > 2)
        return lignes[debut], lignes[debut + 1:]

    @staticmethod
    def montant(valeur, devise):
        return format_number(Decimal(valeur), currency_decimals(devise))


class JournalDuJourTests(_Document):
    def test_chaque_devise_a_ses_colonnes_et_plus_aucune_colonne_devise(self):
        en_tete, _ = self.tableau('Heure', scope='daily', date='2026-10-03')
        for intitule in ('Entrée CDF', 'Sortie CDF', 'Solde CDF', 'Entrée USD', 'Solde USD'):
            self.assertIn(intitule, en_tete)
        self.assertNotIn('Devise', en_tete)

    def test_le_journal_se_lit_dans_l_ordre_des_heures(self):
        en_tete, rangs = self.tableau('Heure', scope='daily', date='2026-10-03')
        heures = [r[0] for r in rangs if r[0]]
        self.assertEqual(heures, sorted(heures))
        self.assertEqual(rangs[0][2], 'Report à nouveau')
        self.assertEqual(rangs[-1][2], 'Solde de clôture')

    def test_un_mouvement_ne_remplit_que_les_colonnes_de_sa_devise(self):
        en_tete, rangs = self.tableau('Heure', scope='daily', date='2026-10-03')
        vente_usd = next(r for r in rangs if r[0] == '15:00')
        self.assertEqual(vente_usd[en_tete.index('Entrée USD')], self.montant('20', 'USD'))
        self.assertEqual(vente_usd[en_tete.index('Entrée CDF')], '')
        self.assertEqual(vente_usd[en_tete.index('Solde CDF')], '')

    def test_la_cloture_du_document_egale_celle_de_l_ecran(self):
        en_tete, rangs = self.tableau('Heure', scope='daily', date='2026-10-03')
        ecran = {l['currency']: l for l in self.get('daily-report', date='2026-10-03')['by_currency']}
        cloture = rangs[-1]
        for devise in ('CDF', 'USD'):
            self.assertEqual(
                cloture[en_tete.index(f'Solde {devise}')],
                self.montant(ecran[devise]['closing_balance'], devise),
            )


    def test_chaque_mouvement_porte_son_net_converti(self):
        en_tete, rangs = self.tableau('Heure', scope='daily', date='2026-10-03')
        colonne = en_tete.index('Net converti (CDF)')
        monnaie = next(r for r in rangs if r[1] == 'Monnaie rendue')
        self.assertEqual(monnaie[colonne], self.montant('-500', 'CDF'))
        total = next(r for r in rangs if r[2] == 'Total')
        # 5 000 − 500 + 20 $ au taux figé de 1 (la fixture n'en pose pas d'autre)
        self.assertEqual(total[colonne], self.montant('4520', 'CDF'))

    def test_l_ouverture_et_la_cloture_converties_sont_en_tete(self):
        libelles = [l[0] for l in self.lignes_du_csv(scope='daily', date='2026-10-03')]
        self.assertIn('Ouverture convertie (CDF, taux du jour)', libelles)
        self.assertIn('Clôture convertie (CDF, taux du jour)', libelles)

    def test_une_seule_devise_n_a_pas_de_colonne_convertie(self):
        CashMovement.objects.filter(currency='USD').delete()
        en_tete, _ = self.tableau('Heure', scope='daily', date='2026-10-03')
        self.assertFalse(any(c.startswith('Net converti') for c in en_tete))
        libelles = [l[0] for l in self.lignes_du_csv(scope='daily', date='2026-10-03')]
        self.assertNotIn('Ouverture convertie (CDF, taux du jour)', libelles)


class DocumentDePeriodeTests(_Document):
    def test_le_detail_porte_le_solde_reporte_de_chaque_devise(self):
        en_tete, rangs = self.tableau('Période', scope='monthly', year=2026, month=10)
        par_libelle = {r[0]: r for r in rangs}
        # Le 3 : 700 + 5 000 − 500 en francs ; 20 $ ; le 7 : 20 + 50 + 100 $.
        self.assertEqual(par_libelle['03/10/2026'][en_tete.index('Solde CDF')],
                         self.montant('5200', 'CDF'))
        self.assertEqual(par_libelle['03/10/2026'][en_tete.index('Solde USD')],
                         self.montant('20', 'USD'))
        self.assertEqual(par_libelle['07/10/2026'][en_tete.index('Solde USD')],
                         self.montant('170', 'USD'))

    def test_chaque_periode_porte_son_net_converti(self):
        en_tete, rangs = self.tableau('Période', scope='monthly', year=2026, month=10)
        colonne = en_tete.index('Net converti (CDF)')
        par_libelle = {r[0]: r for r in rangs}
        self.assertEqual(par_libelle['03/10/2026'][colonne], self.montant('4520', 'CDF'))
        self.assertEqual(par_libelle['Report à nouveau'][colonne], '')


class DocumentDuBilanTests(_Document):
    @staticmethod
    def libelles_du_csv(lignes_de_l_ecran):
        """
        Les libellés de l'écran tels que le CSV les écrit : une sous-ligne y
        nomme sa ligne (« Ventes · encaissé »), aucun retrait n'y survivant.
        """
        from apps.core.exports import libelle_de_sous_ligne

        parent, libelles = None, []
        for ligne in lignes_de_l_ecran:
            if ligne['style'] == 'detail':
                libelles.append(libelle_de_sous_ligne(parent, ligne['label']))
            else:
                parent = ligne['label']
                libelles.append(ligne['label'])
        return libelles

    def test_le_document_porte_les_lignes_de_l_ecran(self):
        ecran = self.octobre()['vues']
        for vue in ('actif', 'passif', 'synthese'):
            with self.subTest(vue=vue):
                en_tete, rangs = self.tableau(
                    'Motif', scope='monthly', year=2026, month=10, vue=vue,
                )
                self.assertEqual(
                    en_tete, ['Motif', 'Nombre', 'CDF', 'USD', 'Total converti (CDF)'],
                )
                self.assertEqual([r[0] for r in rangs], self.libelles_du_csv(ecran[vue]))
                for rang, ligne in zip(rangs, ecran[vue]):
                    for devise in ('CDF', 'USD'):
                        valeur = (ligne['amounts'] or {}).get(devise)
                        attendu = '' if valeur is None else self.montant(valeur, devise)
                        self.assertEqual(rang[en_tete.index(devise)], attendu)
                    attendu = (
                        '' if ligne['count'] is None else str(ligne['count'])
                    )
                    self.assertEqual(rang[en_tete.index('Nombre')], attendu)

    def test_le_fichier_suit_le_tri_et_l_ecrit(self):
        ecran = self.get('bilan', scope='monthly', year=2026, month=10, tri='montant_asc')
        lignes = self.lignes_du_csv(
            scope='monthly', year=2026, month=10, vue='actif', tri='montant_asc',
        )
        self.assertIn(['Tri', 'Montant croissant'], lignes)
        _, rangs = self.tableau(
            'Motif', scope='monthly', year=2026, month=10, vue='actif', tri='montant_asc',
        )
        self.assertEqual(
            [r[0] for r in rangs], self.libelles_du_csv(ecran['vues']['actif']),
        )

    def test_les_sous_lignes_des_ventes_sont_dans_le_document(self):
        _, rangs = self.tableau('Motif', scope='monthly', year=2026, month=10, vue='actif')
        libelles = [r[0] for r in rangs]
        i = libelles.index('Ventes')
        self.assertEqual(
            libelles[i + 1:i + 3], ['Ventes · encaissé', 'Ventes · dont monnaie rendue'],
        )

    def test_le_cartouche_du_bilan_dit_son_actif_et_son_passif(self):
        """
        La monnaie rendue est une sortie de caisse que le bilan déduit des
        ventes : un cartouche aux sorties BRUTES écrirait, au-dessus du Passif,
        un total que le tableau dessous contredit.
        """
        ecran = self.octobre()
        lignes = self.lignes_du_csv(scope='monthly', year=2026, month=10, vue='passif')
        cartouche = {l[0]: l[1] for l in lignes if len(l) == 2}
        for devise in ('CDF', 'USD'):
            with self.subTest(devise=devise):
                for cle, libelle in (('opening', 'Report à nouveau'), ('total_in', 'Actif'),
                                     ('total_out', 'Passif'), ('closing', 'Solde de fin')):
                    self.assertEqual(
                        cartouche[f'{devise} · {libelle}'],
                        self.montant(ecran[cle]['amounts'][devise], devise),
                    )
                self.assertNotIn(f'{devise} · Sorties', cartouche)

    def test_le_bilan_d_une_journee_est_refuse(self):
        r = self.client.get(f'{BASE}/export-report/', {
            'export_format': 'csv', 'scope': 'daily', 'date': '2026-10-03', 'vue': 'actif',
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn('scope', r.data)

    def test_la_synthese_dit_le_report_les_motifs_et_le_solde_de_fin(self):
        _, rangs = self.tableau('Motif', scope='monthly', year=2026, month=10, vue='synthese')
        libelles = [r[0] for r in rangs]
        for libelle in ('Report à nouveau au 01/10/2026', 'Apport', "Total de l'actif",
                        'Total du passif', 'Solde du mois', 'Écart de conversion',
                        'Solde de fin de mois'):
            self.assertIn(libelle, libelles)
        # Ni rubrique ni sous-total : une liste de motifs, puis les soldes.
        for libelle in ('Les entrées', 'Apport en capital', 'Total des entrées',
                        'Résultat hors apports'):
            self.assertNotIn(libelle, libelles)


class LargeurDuJournalTests(_Document):
    """
    Une colonne de montants ne passe pas sous 18 mm jusqu'à trois devises,
    net converti compris. Au-delà, une cellule se replie sur deux lignes.
    """

    def test_trois_devises_tiennent_dans_la_page(self):
        spec = build_daily_cash_report(
            self.org, libelle='Journée', movements=[],
            devises=['CDF', 'USD', 'EUR'], by_currency=[], currency='CDF', taux={},
        )
        largeurs = _largeurs_pdf(spec.columns, 272.766)
        argent = [l for c, l in zip(spec.columns, largeurs) if c.currency]
        # Trois colonnes par devise, plus le net converti.
        self.assertEqual(len(argent), 10)
        self.assertGreaterEqual(min(argent), 18)
