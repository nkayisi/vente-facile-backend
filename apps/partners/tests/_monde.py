"""
Un petit monde de parrainage pour les tests de l'argent : un partenaire, son
agent, un agent direct, un établissement, et des paiements de l'opérateur.

⚠ Les dates sont RELATIVES à aujourd'hui : un contrat écrit en dur finirait par
expirer, et la moitié des tests passeraient « hors contrat » pour une raison qui
n'est pas la leur.
"""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.organizations.models import Organization, OrganizationMembership
from apps.partners import services
from apps.partners.journal import Role
from apps.partners.models import Attribution
from apps.settings.models import Currency
from apps.subscriptions.models import Invoice, Plan, SubscriptionPayment

User = get_user_model()


def jour(decalage=0):
    return timezone.localdate() + timedelta(days=decalage)


def il_y_a(jours=0, heures=0):
    return timezone.now() - timedelta(days=jours, hours=heures)


class Monde:
    def construire_le_monde(self):
        suf = uuid.uuid4().hex[:6]
        self.usd = Currency.objects.filter(code='USD').first() or Currency.objects.create(
            code='USD', name='US Dollar', symbol='$', decimal_places=2,
        )
        self.cdf = Currency.objects.filter(code='CDF').first() or Currency.objects.create(
            code='CDF', name='Franc congolais', symbol='FC', decimal_places=0,
        )
        self.admin = User.objects.create_user(
            email=f'admin-{suf}@pa.test', password='x', first_name='Ad', last_name='Min',
        )
        self.partenaire, _ = services.creer_partenaire(
            par=self.admin, email=f'jean-{suf}@vf.test', first_name='Jean', last_name='Mukendi',
            rate='20', contract_start=jour(-400), contract_end=jour(400),
        )
        self.agent, _ = services.creer_agent(
            partenaire=self.partenaire, par=self.partenaire.user, role=Role.PARTENAIRE,
            email=f'awa-{suf}@vf.test', first_name='Awa', last_name='Kalala', rate='40',
        )
        self.direct, _ = services.creer_agent(
            partenaire=None, par=self.admin, role=Role.ADMIN, email=f'paul-{suf}@vf.test',
            first_name='Paul', last_name='Ilunga', rate='5',
            contract_start=jour(-400), contract_end=jour(400),
        )
        # Les comptes du réseau et leurs conditions sont nés « maintenant » :
        # on les antidate pour que les paiements passés tombent dans leur vie.
        self._antidater(self.partenaire, self.agent, self.direct)
        self.plan = Plan.objects.create(
            name='Standard', code=f'std-{suf}', description='', price_monthly=Decimal('10'),
            price_yearly=Decimal('100'), currency=self.usd, tier=2,
        )
        self.org = self.etablissement('Boutique Kalala')

    def _antidater(self, *titulaires):
        debut = il_y_a(500)
        for t in titulaires:
            t.terms.update(valid_from=debut)
            type(t).objects.filter(pk=t.pk).update(created_at=debut)
            t.refresh_from_db()

    def etablissement(self, nom):
        suf = uuid.uuid4().hex[:6]
        org = Organization.objects.create(name=nom, slug=f'org-{suf}')
        proprietaire = User.objects.create_user(
            email=f'prop-{suf}@vf.test', password='x', first_name='Pro', last_name='Prio',
        )
        OrganizationMembership.objects.create(
            organization=org, user=proprietaire, role=OrganizationMembership.Role.OWNER,
        )
        return org

    def rattacher(self, org=None, *, partenaire=None, agent=None, depuis=None):
        return Attribution.objects.create(
            organization=org or self.org, partner=partenaire, agent=agent,
            source=Attribution.Source.REGISTRATION, valid_from=depuis or il_y_a(450),
        )

    def paiement(self, *, montant='100', devise='USD', paye_le=None, org=None, **autres):
        """Un paiement CONFIRMÉ PAR L'OPÉRATEUR : tous les marqueurs du chemin Moko."""
        org = org or self.org
        paye_le = paye_le or timezone.now()
        facture = Invoice.objects.create(
            organization=org, invoice_number=f'INV-{uuid.uuid4().hex[:10]}', status=Invoice.Status.PAID,
            total=Decimal(montant), currency=devise, issue_date=paye_le.date(), due_date=paye_le.date(),
            period_start=paye_le.date(), period_end=paye_le.date(),
        )
        champs = {
            'organization': org,
            'amount': Decimal(montant),
            'currency': devise,
            'payment_method': SubscriptionPayment.PaymentMethod.MOBILE_MONEY,
            'status': SubscriptionPayment.Status.COMPLETED,
            'reference': f'vf_sub_{uuid.uuid4().hex[:20]}',
            'metadata': {'plan_id': str(self.plan.id)},
            'invoice': facture,
            'paid_at': paye_le,
        }
        champs.update(autres)
        return SubscriptionPayment.objects.create(**champs)
