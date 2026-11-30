"""
Le matériel par l'API : qui peut quoi, et ce que chacun lit.

- l'administration : le support LIT, le catalogue, le stock et l'encaissement
  sont au super-administrateur ;
- l'espace : l'agent déclare ses ventes et ne lit jamais un taux ni une
  assiette ; le partenaire voit les ventes de ses agents, leur confie des
  appareils, et lit les commissions qu'il leur doit.
"""
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.partners import catalogue, services, stock
from apps.partners.journal import Role
from apps.platform_admin.models import PlatformRole
from apps.platform_admin.services import PlatformAdminService

from ._aide import AvecParrainage
from ._monde import Monde, jour

ADMIN = '/api/v1/partners/admin/materiel'
ESPACE = '/api/v1/partners/espace/materiel'
#: Ce qu'un agent ne lit jamais, à aucune profondeur d'une réponse.
INTERDITES = {'rate', 'basis', 'payment_amount', 'share', 'creditor_type', 'debtor'}


def _cles(valeur):
    if isinstance(valeur, dict):
        for cle, sous in valeur.items():
            yield cle
            yield from _cles(sous)
    elif isinstance(valeur, list):
        for sous in valeur:
            yield from _cles(sous)


class _Base(AvecParrainage, Monde, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.construire_le_monde()
        racine = type(self.admin).objects.create_user(email='racine-materiel@pa.test', password='x')
        racine.is_superuser = True
        racine.save(update_fields=['is_superuser', 'updated_at'])
        PlatformAdminService.grant(self.admin, PlatformRole.SUPER_ADMIN, granted_by=racine)
        self.support = type(self.admin).objects.create_user(email='support-materiel@pa.test', password='x')
        PlatformAdminService.grant(self.support, PlatformRole.SUPPORT, granted_by=racine)
        for compte in (self.partenaire.user, self.agent.user):
            compte.must_change_password = False
            compte.save(update_fields=['must_change_password', 'updated_at'])
        self.terminal = catalogue.creer_article(nom='Terminal NB55', genre='terminal', prix={'USD': '120'}, par=self.admin)
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(400), par=self.admin,
        )
        services.nouvelles_conditions_agent(self.agent, equipment_rate='50', par=self.partenaire.user, role=Role.PARTENAIRE)
        stock.remettre(self.terminal, partenaire=self.partenaire, unites=4, par=self.admin)
        self.client = APIClient()

    def en(self, compte):
        self.client.force_authenticate(compte)
        return self.client


class AdminTests(_Base):
    def test_le_support_lit_mais_ne_cree_pas_d_article(self):
        c = self.en(self.support)
        self.assertEqual(c.get(f'{ADMIN}/articles/').status_code, 200)
        r = c.post(f'{ADMIN}/articles/', {'name': 'Imprimante', 'kind': 'printer'}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_le_super_admin_cree_un_article_avec_ses_prix(self):
        r = self.en(self.admin).post(
            f'{ADMIN}/articles/', {'name': 'Imprimante T58', 'kind': 'printer', 'price_usd': '40'}, format='json',
        )
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['prices'], [{'currency': 'USD', 'amount': '40.00'}])

    def test_le_support_ne_remet_pas_de_stock(self):
        r = self.en(self.support).post(f'{ADMIN}/stock/remettre/', {
            'item': str(self.terminal.pk), 'partner': str(self.partenaire.pk), 'units': '1',
        }, format='json')
        self.assertEqual(r.status_code, 403)

    def test_le_stock_se_lit_par_detenteur(self):
        r = self.en(self.support).get(f'{ADMIN}/stock/', {'partner': str(self.partenaire.pk)})
        self.assertEqual(r.status_code, 200)
        (ligne,) = r.data['results'] if isinstance(r.data, dict) else r.data
        self.assertEqual((ligne['units'], ligne['holder']['type']), (4, 'partner'))

    def test_une_ligne_de_stock_porte_les_prix_de_son_article(self):
        """Le prix vient avec la ligne : aucun écran ne recharge le catalogue à part."""
        catalogue.poser_prix(self.terminal, devise='CDF', montant='336000', par=self.admin)
        r = self.en(self.support).get(f'{ADMIN}/stock/', {'partner': str(self.partenaire.pk)})
        (ligne,) = r.data['results']
        self.assertEqual(
            ligne['item']['prices'],
            [{'currency': 'CDF', 'amount': '336000'}, {'currency': 'USD', 'amount': '120.00'}],
        )

    def test_le_stock_se_cherche_par_article_au_serveur(self):
        imprimante = catalogue.creer_article(nom='Imprimante T58', genre='printer', prix={'USD': '40'}, par=self.admin)
        stock.remettre(imprimante, partenaire=self.partenaire, unites=2, par=self.admin)
        c = self.en(self.support)
        noms = lambda q: [l['item']['name'] for l in c.get(f'{ADMIN}/stock/', {'partner': str(self.partenaire.pk), 'q': q}).data['results']]
        self.assertEqual(noms('impri'), ['Imprimante T58'])
        self.assertEqual(noms('nb55'), ['Terminal NB55'])
        self.assertEqual(sorted(noms('')), ['Imprimante T58', 'Terminal NB55'])

    def test_seul_ecarte_ce_que_detiennent_ses_agents(self):
        """``?partner=`` rend aussi ce que détiennent SES agents ; ``seul`` ne rend que
        ce que le partenaire peut vendre en son nom."""
        stock.transferer(self.terminal, partenaire=self.partenaire, agent=self.agent, unites=1, sens='to_agent', par=self.partenaire.user)
        c = self.en(self.support)
        tous = c.get(f'{ADMIN}/stock/', {'partner': str(self.partenaire.pk)}).data['results']
        siens = c.get(f'{ADMIN}/stock/', {'partner': str(self.partenaire.pk), 'seul': 'true'}).data['results']
        self.assertEqual(sorted(l['holder']['type'] for l in tous), ['agent', 'partner'])
        self.assertEqual([(l['holder']['type'], l['units']) for l in siens], [('partner', 3)])

    def test_enregistrer_puis_lire_une_vente(self):
        c = self.en(self.admin)
        r = c.post(f'{ADMIN}/ventes/', {
            'partner': str(self.partenaire.pk), 'lines': [{'item': str(self.terminal.pk), 'units': '1'}],
            'currency': 'USD', 'buyer_name': 'Quincaillerie', 'buyer_phone': '0990000004', 'reference': 'Reçu 9',
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual((r.data['status'], r.data['total'], r.data['cash_reference']), ('confirmed', '120.00', 'Reçu 9'))
        self.assertEqual(r.data['commissions'][0]['amount'], '12.00')
        self.assertEqual(self.en(self.support).get(f"{ADMIN}/ventes/{r.data['id']}/").status_code, 200)

    def test_le_support_n_encaisse_pas(self):
        vente = self._vente_de_l_agent()
        r = self.en(self.support).post(f'{ADMIN}/ventes/{vente["id"]}/encaisser/', {}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_l_apercu_ne_cree_rien(self):
        r = self.en(self.support).post(f'{ADMIN}/ventes/apercu/', {
            'partner': str(self.partenaire.pk), 'lines': [{'item': str(self.terminal.pk), 'units': '2'}],
            'currency': 'USD',
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['total'], r.data['lines'][0]['amount']), ('240.00', '24.00'))

    def test_l_apercu_nomme_chaque_creancier(self):
        """L'agent ET son partenaire : « Partenaire · 10 % » ne dirait pas lequel."""
        r = self.en(self.support).post(f'{ADMIN}/ventes/apercu/', {
            'agent': str(self.agent.pk), 'lines': [{'item': str(self.terminal.pk), 'units': '1'}],
            'currency': 'USD',
        }, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        noms = {l['creditor']: l['creditor_name'] for l in r.data['lines']}
        self.assertEqual(noms, {'partner': str(self.partenaire), 'agent': str(self.agent)})

    def test_lier_l_acheteur_d_un_client_libre_puis_retirer_le_lien(self):
        vente = self._vente_de_l_agent()
        c = self.en(self.admin)
        r = c.post(f"{ADMIN}/ventes/{vente['id']}/lier-acheteur/", {'organization': str(self.org.pk)}, format='json')
        self.assertEqual((r.status_code, r.data['buyer']['organization']['name']), (200, self.org.name))
        # Le client libre garde son nom : retirer le lien le laisse acheteur.
        r = c.post(f"{ADMIN}/ventes/{vente['id']}/lier-acheteur/", {'organization': None}, format='json')
        self.assertEqual((r.status_code, r.data['buyer']['organization'], r.data['buyer']['name']), (200, None, 'Pharmacie'))

    def test_une_vente_a_la_boutique_du_vendeur_ne_perd_pas_son_seul_acheteur(self):
        self.rattacher(partenaire=self.partenaire)
        r = self.en(self.admin).post(f'{ADMIN}/ventes/', {
            'partner': str(self.partenaire.pk), 'lines': [{'item': str(self.terminal.pk), 'units': '1'}],
            'currency': 'USD', 'organization': str(self.org.pk),
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        retrait = self.en(self.admin).post(f"{ADMIN}/ventes/{r.data['id']}/lier-acheteur/", {'organization': None}, format='json')
        self.assertEqual((retrait.status_code, retrait.data['code']), (400, 'acheteur_requis'))

    def _vente_de_l_agent(self):
        stock.transferer(self.terminal, partenaire=self.partenaire, agent=self.agent, unites=2,
                         sens=stock.Sens.VERS_AGENT, par=self.partenaire.user)
        r = self.en(self.agent.user).post(f'{ESPACE}/ventes/', {
            'lines': [{'item': str(self.terminal.pk), 'units': '1'}], 'currency': 'USD',
            'buyer_name': 'Pharmacie', 'buyer_phone': '0990000001',
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        return r.data


class EspaceTests(_Base):
    def setUp(self):
        super().setUp()
        r = self.en(self.partenaire.user).post(f'{ESPACE}/stock/transferer/', {
            'item': str(self.terminal.pk), 'agent': str(self.agent.pk), 'units': '2', 'direction': 'to_agent',
        }, format='json')
        self.assertEqual(r.status_code, 201, r.data)

    def declarer(self, compte=None, units='1'):
        return self.en(compte or self.agent.user).post(f'{ESPACE}/ventes/', {
            'lines': [{'item': str(self.terminal.pk), 'units': units}], 'currency': 'USD',
            'buyer_name': 'Pharmacie', 'buyer_phone': '0990000001',
        }, format='json')

    def test_l_agent_voit_son_stock_et_son_catalogue(self):
        c = self.en(self.agent.user)
        stock_ = c.get(f'{ESPACE}/stock/').data
        lignes = stock_['results'] if isinstance(stock_, dict) else stock_
        self.assertEqual([l['units'] for l in lignes], [2])
        catalogue_ = c.get(f'{ESPACE}/catalogue/').data
        articles = catalogue_['results'] if isinstance(catalogue_, dict) else catalogue_
        self.assertEqual([(a['name'], a['held_units']) for a in articles], [('Terminal NB55', 2)])

    def test_le_catalogue_et_le_stock_de_l_espace_se_cherchent_au_serveur(self):
        imprimante = catalogue.creer_article(nom='Imprimante T58', genre='printer', prix={'USD': '40'}, par=self.admin)
        stock.remettre(imprimante, partenaire=self.partenaire, unites=1, par=self.admin)
        c = self.en(self.partenaire.user)
        catalogue_ = c.get(f'{ESPACE}/catalogue/', {'q': 'impri'}).data['results']
        self.assertEqual([a['name'] for a in catalogue_], ['Imprimante T58'])
        stock_ = c.get(f'{ESPACE}/stock/', {'q': 'nb55'}).data['results']
        self.assertEqual([(l['item']['name'], l['units']) for l in stock_], [('Terminal NB55', 2)])
        self.assertEqual(stock_[0]['item']['prices'], [{'currency': 'USD', 'amount': '120.00'}])
        # Le partenaire retrouve aussi l'agent qui détient, par son nom.
        chez_agents = c.get(f'{ESPACE}/stock/', {'detenteur': 'agents', 'q': 'kalala'}).data['results']
        self.assertEqual([l['holder']['name'] for l in chez_agents], [str(self.agent)])

    def test_les_boutiques_ouvertes_seules(self):
        """``?ouvert=true`` : les seules boutiques qu'on peut choisir comme acheteuse."""
        ouverte = self.etablissement('Pharmacie Ouverte')
        close = self.etablissement('Pharmacie Close')
        self.rattacher(ouverte, agent=self.agent, partenaire=self.partenaire)
        a = self.rattacher(close, agent=self.agent, partenaire=self.partenaire)
        type(a).objects.filter(pk=a.pk).update(valid_to=timezone.now())
        c = self.en(self.agent.user)
        noms = lambda **p: sorted(b['organization']['name'] for b in c.get('/api/v1/partners/espace/etablissements/', p).data)
        self.assertEqual(noms(), ['Pharmacie Close', 'Pharmacie Ouverte'])
        self.assertEqual(noms(ouvert='true'), ['Pharmacie Ouverte'])
        self.assertEqual(noms(ouvert='true', q='close'), [])

    def test_le_grand_livre_de_l_espace_ne_nomme_pas_qui_l_a_ecrit(self):
        """La remise de l'administration est écrite par un compte de Vente Facile :
        son adresse ne descend pas dans l'espace (comme ``declared_by``)."""
        for compte in (self.partenaire.user, self.agent.user):
            with self.subTest(compte=compte.email):
                page = self.en(compte).get(f'{ESPACE}/mouvements/').data
                lignes = page['results'] if isinstance(page, dict) else page
                self.assertTrue(lignes)
                self.assertEqual({l['recorded_by'] for l in lignes}, {None})

    def test_l_agent_ne_transfere_pas(self):
        r = self.en(self.agent.user).post(f'{ESPACE}/stock/transferer/', {
            'item': str(self.terminal.pk), 'agent': str(self.agent.pk), 'units': '1', 'direction': 'to_partner',
        }, format='json')
        self.assertEqual(r.status_code, 403)

    def test_l_agent_declare_et_ne_lit_jamais_un_taux(self):
        r = self.declarer()
        self.assertEqual(r.status_code, 201, r.data)
        self.en(self.admin).post(f"{ADMIN}/ventes/{r.data['id']}/encaisser/", {}, format='json')
        lu = self.en(self.agent.user).get(f"{ESPACE}/ventes/{r.data['id']}/").data
        self.assertEqual(lu['status'], 'confirmed')
        self.assertEqual([c['amount'] for c in lu['commissions']], ['6.00'])
        self.assertFalse(INTERDITES & set(_cles(lu)), INTERDITES & set(_cles(lu)))

    def test_le_partenaire_voit_la_vente_de_son_agent_et_ce_qu_il_lui_doit(self):
        r = self.declarer()
        self.en(self.admin).post(f"{ADMIN}/ventes/{r.data['id']}/encaisser/", {}, format='json')
        c = self.en(self.partenaire.user)
        liste = c.get(f'{ESPACE}/ventes/', {'vendeur': 'agents'}).data
        ventes = liste['results'] if isinstance(liste, dict) else liste
        self.assertEqual([v['number'] for v in ventes], [r.data['number']])
        lu = c.get(f"{ESPACE}/ventes/{r.data['id']}/").data
        self.assertFalse(lu['is_mine'])
        self.assertEqual(sorted(x['amount'] for x in lu['commissions']), ['12.00', '6.00'])

    def test_un_agent_ne_voit_pas_la_vente_d_un_autre(self):
        r = self.declarer(compte=self.partenaire.user)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.en(self.agent.user).get(f"{ESPACE}/ventes/{r.data['id']}/").status_code, 404)

    def test_les_commissions_de_l_espace_disent_leur_source(self):
        r = self.declarer()
        self.en(self.admin).post(f"{ADMIN}/ventes/{r.data['id']}/encaisser/", {}, format='json')
        liste = self.en(self.agent.user).get('/api/v1/partners/espace/commissions/').data
        lignes = liste['results'] if isinstance(liste, dict) else liste
        (ligne,) = lignes
        self.assertEqual((ligne['origin'], ligne['organization'], ligne['buyer']), ('equipment', None, 'Pharmacie'))
        self.assertEqual(ligne['sale']['number'], r.data['number'])

    def test_l_agent_annule_sa_vente_non_reglee(self):
        r = self.declarer()
        a = self.en(self.agent.user).post(f"{ESPACE}/ventes/{r.data['id']}/annuler/", {'reason': 'Client parti'}, format='json')
        self.assertEqual((a.status_code, a.data['status']), (200, 'cancelled'))
        self.assertEqual(stock.detenu(self.terminal, agent=self.agent), 2)

    def test_apres_la_fin_du_contrat_le_materiel_reste_ouvert(self):
        services.nouvelles_conditions_partenaire(
            self.partenaire, equipment_rate='10', contract_start=jour(-400), contract_end=jour(-1), par=self.admin,
        )
        r = self.declarer()
        self.assertEqual(r.status_code, 201, r.data)
