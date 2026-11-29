"""
Les contraintes du modèle, posées en base : ce que le code ne doit jamais
pouvoir écrire, même par erreur.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from apps.organizations.models import Organization
from apps.partners.models import (
    Attribution,
    CommissionLine,
    FieldAgent,
    Partner,
    PartnerTerms,
    Payout,
    ReferralCode,
)

User = get_user_model()


class ContraintesTests(TestCase):
    def setUp(self):
        self.partenaire = Partner.objects.create(
            user=User.objects.create_user(email='p@vf.test', password='x', first_name='P', last_name='Un'),
        )
        self.agent = FieldAgent.objects.create(
            user=User.objects.create_user(email='a@vf.test', password='x', first_name='A', last_name='Un'),
            partner=self.partenaire,
        )
        self.org = Organization.objects.create(name='Boutique', slug='boutique-modele')

    def _refuse(self, fabrique):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                fabrique()

    def test_un_code_a_un_seul_titulaire(self):
        self._refuse(lambda: ReferralCode.objects.create(
            code='K7QM4P', key='K7QM4P', partner=self.partenaire, agent=self.agent,
        ))
        self._refuse(lambda: ReferralCode.objects.create(code='K7QM4P', key='K7QM4P'))

    def test_deux_codes_ne_partagent_pas_une_cle(self):
        ReferralCode.objects.create(code='K7QM4P', key='K7QM4P', partner=self.partenaire)
        self._refuse(lambda: ReferralCode.objects.create(code='K7QM4P', key='K7QM4P', agent=self.agent))

    def test_un_seul_code_vivant_par_titulaire(self):
        ReferralCode.objects.create(code='K7QM4P', key='K7QM4P', agent=self.agent)
        self._refuse(lambda: ReferralCode.objects.create(code='ZZZZ22', key='ZZZZ22', agent=self.agent))
        # Retiré, il laisse la place à un autre.
        ReferralCode.objects.filter(key='K7QM4P').update(retired_at=timezone.now())
        ReferralCode.objects.create(code='ZZZZ22', key='ZZZZ22', agent=self.agent)

    def test_un_code_s_ecrit_en_majuscules_sans_separateur(self):
        """La base refuse ce que `poser_code` n'aurait jamais écrit."""
        cas = (('awa2026', 'AWA2026'), ('AWA-26', 'AWA26'), ('AWA2026', 'awa2026'))
        for rang, (code, cle) in enumerate(cas):
            # Un titulaire par cas : sinon une première ligne fautive, une fois
            # écrite, ferait refuser les suivantes par une AUTRE contrainte (un
            # seul code vivant par partenaire), et le test passerait sans rien prouver.
            titulaire = Partner.objects.create(
                user=User.objects.create_user(email=f'maj{rang}@vf.test', password='x'),
            )
            with self.subTest(code=code, cle=cle):
                self._refuse(lambda: ReferralCode.objects.create(code=code, key=cle, partner=titulaire))
        ReferralCode.objects.create(code='AWA2026', key='AWA2026', partner=self.partenaire)

    def test_une_seule_periode_ouverte_par_etablissement(self):
        Attribution.objects.create(
            organization=self.org, partner=self.partenaire, source='registration', valid_from=timezone.now(),
        )
        self._refuse(lambda: Attribution.objects.create(
            organization=self.org, agent=self.agent, source='admin_attach', valid_from=timezone.now(),
        ))

    def test_un_rattachement_designe_quelqu_un(self):
        self._refuse(lambda: Attribution.objects.create(
            organization=self.org, source='admin_attach', valid_from=timezone.now(),
        ))

    def test_le_taux_est_borne(self):
        for taux in ('0', '100.01'):
            with self.subTest(taux=taux):
                self._refuse(lambda: PartnerTerms.objects.create(
                    partner=self.partenaire, valid_from=timezone.now(), rate=Decimal(taux),
                    contract_start=date(2026, 1, 1), contract_end=date(2026, 12, 31),
                ))

    def test_un_versement_est_positif_et_a_un_seul_creancier(self):
        commun = {'currency': 'USD', 'paid_on': date(2026, 1, 1), 'month': date(2026, 1, 1)}
        self._refuse(lambda: Payout.objects.create(creditor_partner=self.partenaire, amount=Decimal('0'), **commun))
        self._refuse(lambda: Payout.objects.create(
            creditor_partner=self.partenaire, creditor_agent=self.agent, amount=Decimal('1'), **commun,
        ))
        self._refuse(lambda: Payout.objects.create(
            creditor_partner=self.partenaire, amount=Decimal('1'), currency='', paid_on=date(2026, 1, 1),
            month=date(2026, 1, 1),
        ))

    def test_seule_une_contrepassation_est_negative(self):
        contrainte = {c.name for c in CommissionLine._meta.constraints}
        self.assertIn('partners_ligne_signe', contrainte)
