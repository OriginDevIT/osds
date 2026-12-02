"""Fixed terms and renewal on slot pools (spec §6.6): term lengths per pool,
term and recurring billing, the T-10 notice, the incumbent's right of first
refusal until expiry, trials that hold a unit, and expiry that drops rank to 0
without unpublishing."""

from __future__ import annotations

import random
from datetime import timedelta

from billing import jobs, slot_fill, slots
from billing.machine import Trigger
from billing.models import Entitlement, Slot, SlotPool
from directory.models import Listing
from billing.tests.base import T0
from billing.tests.test_slot_lifecycle import LifecycleBase
from osds.tenancy import tenant_context

State = Slot.State
S = Entitlement.Status
DAY = timedelta(days=1)


class TermBase(LifecycleBase):
    def buy(self, pool, listing=None, *, now=T0, period_end=None, **params):
        """Checkout for ``listing``: hold a unit, then the payment starts the entitlement."""
        listing = listing or self.listing
        self.hold(listing, now=now)
        return self.apply(
            Trigger.START, listing=listing, tier=self.featured, now=now,
            period_end=period_end or now + 30 * DAY, **params,
        )

    def pool_row(self, pool):
        return SlotPool.all_tenants.get(pk=pool.pk)


class PoolTermConfigTests(TermBase):
    def test_a_pool_defaults_to_recurring_with_no_term_and_trials_off(self):
        pool = self.pool_row(self.make_pool())
        self.assertEqual(
            (pool.billing_mode, pool.term_days, pool.trial_enabled),
            (SlotPool.BillingMode.RECURRING, None, False),
        )

    def test_each_offered_term_length_is_accepted(self):
        for i, days in enumerate((30, 60, 90, 365)):
            with self.subTest(days=days):
                pool = self.make_pool(
                    scope_type=SlotPool.Scope.CATEGORY, category=self.plumbers,
                    locality="", billing_mode="term", term_days=days,
                ) if i == 0 else None
                if pool is None:
                    pool = self.make_pool(
                        scope_type=SlotPool.Scope.LOCATION, locality=f"town-{i}",
                        billing_mode="term", term_days=days,
                    )
                self.assertEqual(self.pool_row(pool).term_days, days)

    def test_any_other_term_length_is_refused(self):
        for days in (0, 7, 45, 366):
            with self.subTest(days=days), self.assertRaises(slots.PoolError):
                self.make_pool(billing_mode="term", term_days=days)

    def test_a_term_pool_needs_a_term_length(self):
        with self.assertRaises(slots.PoolError):
            self.make_pool(billing_mode="term")

    def test_an_unknown_billing_mode_is_refused(self):
        with self.assertRaises(slots.PoolError):
            self.make_pool(billing_mode="comp", term_days=30)

    def test_term_mode_trials_and_length_can_be_changed_later(self):
        pool = self.make_pool()
        with tenant_context(self.tenant):
            slots.update_pool(
                pool, actor=self.admin, billing_mode="term", term_days=90, trial_enabled=True
            )
            row = self.pool_row(pool)
            self.assertEqual((row.billing_mode, row.term_days, row.trial_enabled), ("term", 90, True))
            with self.assertRaises(slots.PoolError):
                slots.update_pool(pool, actor=self.admin, term_days=10)


class TermPurchaseTests(TermBase):
    def test_a_term_pool_sets_the_entitlement_term_and_end(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=60)
        before = self.last_event_id()
        # The adapter's own period end is not what a fixed term runs to.
        self.buy(pool, period_end=T0 + 5 * DAY)
        ent = self.ent()
        self.assertEqual((ent.billing_mode, ent.term_days), (Entitlement.BillingMode.TERM, 60))
        self.assertEqual(ent.current_period_end, T0 + 60 * DAY)
        ev = self.events("slot.occupied", since=before).get()
        self.assertEqual(ev.data["term_days"], 60)
        self.assertEqual(ev.data["ends_at"], (T0 + 60 * DAY).isoformat())

    def test_a_recurring_pool_keeps_the_adapters_period_and_records_the_length(self):
        pool = self.make_pool(capacity=1, term_days=30)
        self.buy(pool, period_end=T0 + 31 * DAY)
        ent = self.ent()
        self.assertEqual((ent.billing_mode, ent.term_days), (Entitlement.BillingMode.RECURRING, 30))
        self.assertEqual(ent.current_period_end, T0 + 31 * DAY)

    def test_a_term_renewal_extends_from_the_old_end(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=60)
        self.buy(pool)
        self.apply(Trigger.PAYMENT_SUCCEEDED, now=T0 + 55 * DAY, period_end=T0 + 56 * DAY)
        ent = self.ent()
        self.assertEqual(ent.current_period_end, T0 + 120 * DAY)
        self.assertEqual(ent.status, S.ACTIVE)
        self.assertEqual(self.rows(pool, State.OCCUPIED).count(), 1)


class RenewalNoticeTests(TermBase):
    def test_the_incumbent_is_told_ten_days_before_the_term_ends(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=60)
        self.buy(pool)
        edge = T0 + 50 * DAY
        self.assertEqual(jobs.renewal_notices(now=edge - timedelta(seconds=1)).done, 0)
        self.assertEqual(jobs.renewal_notices(now=edge).done, 1)
        ev = self.events("entitlement.renewal_due").get()
        self.assertEqual(ev.data["listing_id"], self.listing.public_id)
        self.assertEqual((ev.data["days_remaining"], ev.data["term_days"]), (10, 60))
        self.assertEqual(jobs.renewal_notices(now=edge + DAY).done, 0)


class FirstRefusalTests(TermBase):
    def test_nobody_else_gets_the_unit_until_the_term_ends(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=30, default_listing=self.other)
        self.buy(pool)
        end = T0 + 30 * DAY
        for moment in (T0 + 19 * DAY, T0 + 20 * DAY, end - timedelta(seconds=1)):
            with self.subTest(moment=moment):
                jobs.entitlement_transitions(now=moment)
                with self.assertRaises(slots.SlotsFull):
                    self.hold(self.other, now=moment)
                self.assertEqual(self.state_of(self.rows(pool).get()).state, State.OCCUPIED)
        with tenant_context(self.tenant):
            self.assertEqual(slot_fill.fill_pool(pool, rng=random.Random(1)), [])

    def test_the_unit_is_free_at_the_moment_of_expiry(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=30)
        self.buy(pool)
        end = T0 + 30 * DAY
        before = self.last_event_id()
        self.assertEqual(jobs.entitlement_transitions(now=end).done, 1)
        ev = self.events("slot.released", since=before).get()
        self.assertEqual(ev.data["previous_listing_id"], self.listing.public_id)
        self.assertEqual(ev.data["reason"], "term_ended")
        self.assertEqual(self.rows(pool, State.AVAILABLE).count(), 1)
        self.assertEqual(self.hold(self.other, now=end).pool_id, pool.pk)

    def test_renewing_inside_the_window_keeps_the_unit_past_the_old_end(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=30)
        self.buy(pool)
        self.apply(Trigger.PAYMENT_SUCCEEDED, now=T0 + 25 * DAY, period_end=T0 + 26 * DAY)
        end = T0 + 30 * DAY
        self.assertEqual(jobs.entitlement_transitions(now=end).done, 0)
        self.assertEqual(self.ent().status, S.ACTIVE)
        with self.assertRaises(slots.SlotsFull):
            self.hold(self.other, now=end)


class TrialTests(TermBase):
    def start_trial(self, pool, days=7):
        self.hold()
        return self.apply(
            Trigger.START_TRIAL, tier=self.featured, now=T0, trial_ends_at=T0 + days * DAY,
        )

    def test_trials_are_off_by_default_and_the_refusal_writes_nothing(self):
        pool = self.make_pool(capacity=1)
        self.hold()
        before = self.last_event_id()
        with self.assertRaises(slots.PoolError):
            self.apply(Trigger.START_TRIAL, tier=self.featured, now=T0, trial_ends_at=T0 + 7 * DAY)
        self.assertFalse(Entitlement.all_tenants.filter(listing=self.listing).exists())
        self.assertEqual(self.rows(pool, State.HELD).count(), 1)
        self.assertFalse(self.events("slot.occupied", since=before).exists())

    def test_a_trial_listing_holds_its_unit_for_the_trial_duration(self):
        pool = self.make_pool(capacity=1, trial_enabled=True, billing_mode="term", term_days=30)
        before = self.last_event_id()
        self.start_trial(pool, days=7)
        ev = self.events("slot.occupied", since=before).get()
        self.assertEqual(ev.data["ends_at"], (T0 + 7 * DAY).isoformat())
        self.assertIsNone(ev.data["term_days"])
        self.assertEqual(self.ent().status, S.TRIALING)
        with self.assertRaises(slots.SlotsFull):
            self.hold(self.other, now=T0 + 6 * DAY)

    def test_converting_a_trial_starts_the_pools_term(self):
        pool = self.make_pool(capacity=1, trial_enabled=True, billing_mode="term", term_days=30)
        self.start_trial(pool, days=7)
        self.apply(Trigger.PAYMENT_SUCCEEDED, now=T0 + 7 * DAY, period_end=T0 + 8 * DAY)
        ent = self.ent()
        self.assertEqual((ent.status, ent.billing_mode, ent.term_days), (S.ACTIVE, "term", 30))
        self.assertEqual(ent.current_period_end, T0 + 37 * DAY)
        self.assertEqual(self.rows(pool, State.OCCUPIED).count(), 1)


class ExpiryTests(TermBase):
    def test_expiry_drops_rank_to_zero_and_never_unpublishes(self):
        pool = self.make_pool(capacity=1, billing_mode="term", term_days=30)
        self.buy(pool)
        self.assertEqual(self.fresh().current_tier, self.featured)
        jobs.entitlement_transitions(now=T0 + 30 * DAY)
        listing = self.fresh()
        self.assertEqual(listing.current_tier, self.free)
        self.assertEqual(listing.current_tier.rank, 0)
        self.assertEqual(listing.visibility, Listing.Visibility.PUBLISHED)
        self.assertEqual(self.ent().status, S.EXPIRED)
