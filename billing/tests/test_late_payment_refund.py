"""A payment that lands after its hold expired, with no unit left, is refunded
through the payment provider instead of raising ``SlotsFull`` (spec §6.6)."""

from __future__ import annotations

import json
from datetime import timedelta

from django.test import Client, override_settings
from django.utils import timezone

from audit.models import CommandLog
from billing import jobs, reports, slots
from billing.models import CheckoutAttempt, Entitlement, PaymentReceipt, Slot, SlotPool, Tier
from billing.tests.base import DAY, T0, Role
from billing.tests.payments_base import ADAPTER_ID, WEBHOOK_SECRET, PaymentTestCase, sign
from osds.adapter_api import PaymentReport
from osds.tenancy import tenant_context
from tenants.models import InstallSetup
from tenants.secrets import set_secret

State = Slot.State
REF = {"adapter": ADAPTER_ID, "external_id": "sub_1", "customer": "cus_1"}
LATE = T0 + timedelta(minutes=20)


class _Base(PaymentTestCase):
    def setUp(self):
        super().setUp()
        Tier.all_tenants.filter(pk=self.featured.pk).update(uses_slot=True)
        self.featured.refresh_from_db()
        self.other = self.make_listing("other-co", "Other Co")
        self.admin = self.operator(Role.ADMIN)
        self.pool = self.make_pool(capacity=1)

    def make_pool(self, **kw):
        with tenant_context(self.tenant):
            return slots.create_pool(
                self.tenant, actor=self.admin, scope_type=SlotPool.Scope.GLOBAL,
                tier=self.featured, **kw,
            )

    def hold(self, listing, now=T0):
        with tenant_context(self.tenant):
            return slots.hold_slot(self.tenant, listing, self.featured, now=now)

    def attempt(self):
        return CheckoutAttempt.all_tenants.create(
            tenant=self.tenant, listing=self.listing, tier=self.featured,
            adapter_id=ADAPTER_ID, expires_at=T0 + DAY,
        )

    def report(self, kind, event_id, now=LATE, **kw):
        report = PaymentReport(kind=kind, external_event_id=event_id, **kw)
        with tenant_context(self.tenant):
            return reports.report_payment(self.tenant, adapter_id=ADAPTER_ID, report=report, now=now)

    def lose_the_unit(self):
        """The buyer's hold lapses and is reaped; another listing takes the unit."""
        self.hold(self.listing)
        jobs.slot_hold_expiry(now=T0 + slots.HOLD_TTL)
        self.hold(self.other, now=T0 + slots.HOLD_TTL)

    def late_checkout(self, event_id="evt_late", **kw):
        attempt = self.attempt()
        return attempt, self.report(
            "checkout_completed", event_id, checkout_attempt_id=attempt.public_id,
            period_end=LATE + 30 * DAY, payment_ref=REF, **kw,
        )


class LatePaymentRefundTests(_Base):
    def test_a_late_payment_with_no_unit_is_refunded_not_raised(self):
        self.lose_the_unit()
        attempt, result = self.late_checkout()
        self.assertEqual((result.outcome, result.reason), ("ignored", "slot_unavailable"))
        self.assertEqual(self.provider.refunds, [(REF, "")])
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, CheckoutAttempt.Status.COMPLETED)

    def test_the_refund_changes_no_slot_state_and_grants_nothing(self):
        self.lose_the_unit()
        before = self.last_event_id()
        self.late_checkout()
        self.assertFalse(Entitlement.all_tenants.filter(listing=self.listing).exists())
        held = Slot.all_tenants.get(pool=self.pool)
        self.assertEqual((held.state, held.listing_id), (State.HELD, self.other.pk))
        types = [e.type for e in self.events(since=before)]
        self.assertEqual(types, ["billing.refund_issued"])
        data = self.events("billing.refund_issued").get().data
        self.assertEqual((data["listing_id"], data["reason"], data["issued_by"]),
                         (self.listing.public_id, "slot_unavailable", "core"))

    def test_the_provider_is_called_outside_a_transaction(self):
        from django.db import connection

        seen = []
        original = self.provider.refund_payment

        def spy(ctx, payment_ref, *, invoice_ref=""):
            seen.append(connection.in_atomic_block)
            return original(ctx, payment_ref, invoice_ref=invoice_ref)

        self.provider.refund_payment = spy
        self.lose_the_unit()
        self.late_checkout()
        self.assertEqual(seen, [False])

    def test_the_first_invoice_before_the_checkout_names_its_invoice(self):
        self.lose_the_unit()
        attempt = self.attempt()
        result = self.report(
            "payment_succeeded", "evt_inv", checkout_attempt_id=attempt.public_id,
            period_end=LATE + 30 * DAY, payment_ref=REF, invoice_ref="in_1", amount_minor=2900,
        )
        self.assertEqual((result.outcome, result.reason), ("ignored", "slot_unavailable"))
        self.assertEqual(self.provider.refunds, [(REF, "in_1")])

    def test_a_redelivery_does_not_refund_twice(self):
        self.lose_the_unit()
        attempt, _ = self.late_checkout()
        again = self.report(
            "checkout_completed", "evt_late", checkout_attempt_id=attempt.public_id,
            period_end=LATE + 30 * DAY, payment_ref=REF,
        )
        self.assertEqual(again.outcome, "replayed")
        self.assertEqual(len(self.provider.refunds), 1)

    def test_a_refund_the_provider_fails_is_retried_not_swallowed(self):
        self.lose_the_unit()
        self.provider.fail_refund = True
        attempt = self.attempt()
        kw = dict(checkout_attempt_id=attempt.public_id, period_end=LATE + 30 * DAY, payment_ref=REF)
        with self.assertRaises(reports.RefundFailed):
            self.report("checkout_completed", "evt_late", **kw)
        self.assertFalse(PaymentReceipt.all_tenants.exists())
        row = CommandLog.objects.filter(command="entitlement.reportPayment").latest("id")
        self.assertEqual(row.outcome, "rejected")
        self.provider.fail_refund = False
        result = self.report("checkout_completed", "evt_late", **kw)
        self.assertEqual((result.outcome, result.reason), ("ignored", "slot_unavailable"))
        self.assertEqual(len(self.provider.refunds), 2)

    def test_the_later_refund_report_releases_no_slot(self):
        self.lose_the_unit()
        attempt, _ = self.late_checkout()
        result = self.report(
            "refunded", "evt_refunded", checkout_attempt_id=attempt.public_id,
            payment_ref=REF, amount_minor=2900, currency="USD",
        )
        self.assertEqual(result.outcome, "ignored")
        held = Slot.all_tenants.get(pool=self.pool)
        self.assertEqual((held.state, held.listing_id), (State.HELD, self.other.pk))

    def test_a_late_payment_with_a_free_unit_still_occupies_and_is_not_refunded(self):
        self.hold(self.listing)
        jobs.slot_hold_expiry(now=T0 + slots.HOLD_TTL)
        attempt, result = self.late_checkout()
        self.assertEqual(result.outcome, "applied")
        self.assertEqual(self.provider.refunds, [])
        self.assertEqual(Slot.all_tenants.get(pool=self.pool).state, State.OCCUPIED)


@override_settings(ALLOWED_HOSTS=["*"], OSDS_CONSOLE_HOST="console.test")
class InboundRefundTests(_Base):
    def setUp(self):
        super().setUp()
        InstallSetup.objects.create(token_hash="x" * 64, completed_at=timezone.now())
        set_secret("stubpay_webhook_secret", WEBHOOK_SECRET, tenant=self.tenant)
        base = timezone.now() - timedelta(minutes=20)
        self.hold(self.listing, now=base)
        jobs.slot_hold_expiry(now=base + slots.HOLD_TTL)
        self.hold(self.other, now=base + slots.HOLD_TTL)
        self.chk = self.attempt()

    def post(self):
        body = json.dumps({"events": [{
            "kind": "checkout_completed", "id": "evt_in", "attempt": self.chk.public_id,
            "period_end": (timezone.now() + 30 * DAY).isoformat(), "sub": "sub_9",
        }]}).encode()
        return Client().post(
            "/_adapters/stubpay/inbound/", data=body, content_type="application/json",
            HTTP_HOST="acme.test", HTTP_X_STUB_SIGNATURE=sign(body),
        )

    def test_a_late_payment_is_acknowledged_as_ignored_after_the_refund(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"received": 1, "applied": 0, "replayed": 0, "ignored": 1})
        self.assertEqual(len(self.provider.refunds), 1)

    def test_a_failed_refund_answers_503_so_the_provider_redelivers(self):
        self.provider.fail_refund = True
        self.assertEqual(self.post().status_code, 503)
        self.provider.fail_refund = False
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(len(self.provider.refunds), 2)
