"""Slot hold / occupy / release lifecycle (spec §6.6): an atomic hold when
checkout starts, a 15 minute TTL, occupation on payment, release on refund."""

from __future__ import annotations

from datetime import timedelta

from django.db import transaction

from billing import jobs, slots
from billing.machine import Trigger
from billing.models import Entitlement, Slot, Tier
from billing.tests.base import T0
from billing.tests.test_slots import SlotPoolTestBase
from osds.tenancy import tenant_context

State = Slot.State


class LifecycleBase(SlotPoolTestBase):
    def setUp(self):
        super().setUp()
        Tier.all_tenants.filter(pk=self.featured.pk).update(uses_slot=True)
        self.featured.refresh_from_db()
        self.other = self.make_listing("other-co", "Other Co")

    def hold(self, listing=None, now=T0):
        with tenant_context(self.tenant):
            return slots.hold_slot(self.tenant, listing or self.listing, self.featured, now=now)

    def run_in_tx(self, fn, *args, **kw):
        with tenant_context(self.tenant), transaction.atomic():
            return fn(self.tenant, *args, **kw)

    def state_of(self, slot):
        return Slot.all_tenants.get(pk=slot.pk)


class HoldTests(LifecycleBase):
    def test_a_hold_takes_one_available_row_for_fifteen_minutes(self):
        pool = self.make_pool(capacity=2)
        before = self.last_event_id()
        slot = self.hold()
        row = self.state_of(slot)
        self.assertEqual(row.state, State.HELD)
        self.assertEqual(row.listing_id, self.listing.pk)
        self.assertEqual(row.hold_expires_at, T0 + timedelta(minutes=15))
        self.assertEqual(slots.HOLD_TTL, timedelta(minutes=15))
        ev = self.events("slot.held", since=before).get()
        self.assertEqual(ev.subject, slot.public_id)
        self.assertEqual(ev.data, {
            "pool_id": pool.public_id, "listing_id": self.listing.public_id,
            "expires_at": (T0 + timedelta(minutes=15)).isoformat(),
        })

    def test_the_second_buyer_for_the_last_slot_is_refused_at_once(self):
        self.make_pool(capacity=1)
        self.hold()
        before = self.last_event_id()
        with self.assertRaises(slots.SlotsFull):
            self.hold(self.other)
        self.assertFalse(self.events("slot.held", since=before).exists())

    def test_a_held_slot_is_not_given_to_a_comp(self):
        pool = self.make_pool(capacity=1)
        self.hold()
        with self.assertRaises(slots.SlotsFull):
            self.run_in_tx(slots.occupy_for_comp, self.other, self.featured)
        self.assertEqual(self.rows(pool, State.HELD).count(), 1)

    def test_holding_again_returns_the_same_hold_without_a_second_event(self):
        self.make_pool(capacity=2)
        first = self.hold()
        before = self.last_event_id()
        again = self.hold(now=T0 + timedelta(minutes=1))
        self.assertEqual(first.pk, again.pk)
        self.assertFalse(self.events("slot.held", since=before).exists())
        self.assertEqual(self.rows(first.pool, State.HELD).count(), 1)

    def test_no_pool_is_refused(self):
        with self.assertRaises(slots.NoPool):
            self.hold()

    def test_a_listing_that_already_occupies_a_slot_cannot_hold_another(self):
        pool = self.make_pool(capacity=2)
        self.hold()
        self.run_in_tx(slots.occupy_held, self.listing, term_days=30,
                       ends_at=T0 + timedelta(days=30), now=T0)
        with self.assertRaises(slots.PoolError):
            self.hold()
        self.assertEqual(self.rows(pool, State.HELD).count(), 0)


class ExpiryAndReleaseTests(LifecycleBase):
    def test_a_hold_expires_and_the_slot_is_sellable_again(self):
        pool = self.make_pool(capacity=1)
        slot = self.hold()
        before = self.last_event_id()
        edge = T0 + slots.HOLD_TTL
        self.assertEqual(jobs.slot_hold_expiry(now=edge - timedelta(seconds=1)).done, 0)
        self.assertEqual(self.state_of(slot).state, State.HELD)
        self.assertEqual(jobs.slot_hold_expiry(now=edge).done, 1)
        row = self.state_of(slot)
        self.assertEqual((row.state, row.listing_id, row.hold_expires_at),
                         (State.AVAILABLE, None, None))
        ev = self.events("slot.hold_released", since=before).get()
        self.assertEqual(ev.subject, slot.public_id)
        self.assertEqual(ev.data, {"reason": "expired"})
        self.assertEqual(self.rows(pool, State.AVAILABLE).count(), 1)
        self.assertEqual(self.hold(self.other, now=edge).pool_id, pool.pk)

    def test_expiry_is_idempotent(self):
        self.make_pool(capacity=1)
        self.hold()
        edge = T0 + slots.HOLD_TTL
        jobs.slot_hold_expiry(now=edge)
        before = self.last_event_id()
        self.assertEqual(jobs.slot_hold_expiry(now=edge).done, 0)
        self.assertFalse(self.events(since=before).exists())

    def test_expiry_leaves_occupied_slots_alone(self):
        pool = self.make_pool(capacity=1)
        self.hold()
        self.run_in_tx(slots.occupy_held, self.listing, term_days=30,
                       ends_at=T0 + timedelta(days=30), now=T0)
        jobs.slot_hold_expiry(now=T0 + timedelta(days=1))
        self.assertEqual(self.rows(pool, State.OCCUPIED).count(), 1)

    def test_abandoned_and_payment_failed_release_the_hold(self):
        for reason in ("abandoned", "payment_failed"):
            with self.subTest(reason=reason):
                self.make_pool(capacity=1) if reason == "abandoned" else None
                slot = self.hold()
                before = self.last_event_id()
                with tenant_context(self.tenant):
                    self.assertEqual(
                        slots.release_hold(self.tenant, self.listing, reason=reason), 1)
                self.assertEqual(self.state_of(slot).state, State.AVAILABLE)
                ev = self.events("slot.hold_released", since=before).get()
                self.assertEqual(ev.data, {"reason": reason})

    def test_releasing_a_hold_that_is_not_there_is_a_no_op(self):
        self.make_pool(capacity=1)
        with tenant_context(self.tenant):
            self.assertEqual(slots.release_hold(self.tenant, self.listing, reason="abandoned"), 0)

    def test_an_unknown_hold_release_reason_is_refused(self):
        self.make_pool(capacity=1)
        self.hold()
        with tenant_context(self.tenant):
            with self.assertRaises(slots.PoolError):
                slots.release_hold(self.tenant, self.listing, reason="because")

    def test_release_listing_ends_a_hold_with_hold_released_not_released(self):
        self.make_pool(capacity=1)
        slot = self.hold()
        before = self.last_event_id()
        self.run_in_tx(slots.release_listing, self.listing, reason="comp_ended")
        self.assertEqual(self.state_of(slot).state, State.AVAILABLE)
        self.assertFalse(self.events("slot.released", since=before).exists())
        self.assertEqual(self.events("slot.hold_released", since=before).get().data,
                         {"reason": "abandoned"})

    def test_the_expiry_job_is_registered_on_the_tick(self):
        import io
        from audit.worker.jobs import build_tick_registry
        registry = build_tick_registry(out=io.StringIO())
        self.assertIn("slot_hold_expiry", [j.name for j in registry.jobs])


class OccupyTests(LifecycleBase):
    def occupy(self, now=T0):
        return self.run_in_tx(slots.occupy_held, self.listing, term_days=90,
                              ends_at=T0 + timedelta(days=90), now=now)

    def test_payment_turns_the_hold_into_an_occupation(self):
        pool = self.make_pool(capacity=1)
        held = self.hold()
        before = self.last_event_id()
        slot = self.occupy()
        row = self.state_of(slot)
        self.assertEqual((row.pk, row.state, row.hold_expires_at), (held.pk, State.OCCUPIED, None))
        ev = self.events("slot.occupied", since=before).get()
        self.assertEqual(ev.data, {
            "pool_id": pool.public_id, "listing_id": self.listing.public_id,
            "term_days": 90, "ends_at": (T0 + timedelta(days=90)).isoformat(),
        })
        self.assertEqual(slots.sellable(pool), 0)

    def test_a_payment_after_the_hold_lapsed_but_was_not_reaped_still_occupies(self):
        self.make_pool(capacity=1)
        held = self.hold()
        self.assertEqual(self.occupy(now=T0 + timedelta(minutes=20)).pk, held.pk)

    def test_a_payment_after_the_hold_was_reaped_takes_a_free_row(self):
        self.make_pool(capacity=1)
        self.hold()
        jobs.slot_hold_expiry(now=T0 + slots.HOLD_TTL)
        self.assertEqual(self.occupy(now=T0 + timedelta(minutes=20)).state, State.OCCUPIED)

    def test_a_payment_with_no_row_left_is_refused_and_writes_nothing(self):
        pool = self.make_pool(capacity=1)
        self.hold()
        jobs.slot_hold_expiry(now=T0 + slots.HOLD_TTL)
        self.hold(self.other, now=T0 + slots.HOLD_TTL)
        before = self.last_event_id()
        with self.assertRaises(slots.SlotsFull):
            self.occupy(now=T0 + timedelta(minutes=20))
        self.assertFalse(self.events("slot.occupied", since=before).exists())
        self.assertEqual(self.rows(pool, State.HELD).get().listing_id, self.other.pk)


class EntitlementWiringTests(LifecycleBase):
    def start(self):
        return self.apply(
            Trigger.START, tier=self.featured, period_end=T0 + timedelta(days=90),
            billing_mode=Entitlement.BillingMode.TERM, term_days=90,
        )

    def test_a_started_slot_tier_occupies_the_held_slot_with_its_term(self):
        pool = self.make_pool(capacity=1)
        held = self.hold()
        before = self.last_event_id()
        self.start()
        self.assertEqual(self.state_of(held).state, State.OCCUPIED)
        ev = self.events("slot.occupied", since=before).get()
        self.assertEqual(ev.data["pool_id"], pool.public_id)
        self.assertEqual(ev.data["term_days"], 90)
        self.assertEqual(ev.data["ends_at"], (T0 + timedelta(days=90)).isoformat())

    def test_a_refund_releases_the_slot(self):
        pool = self.make_pool(capacity=1)
        held = self.hold()
        self.start()
        before = self.last_event_id()
        self.apply(Trigger.REFUND, now=T0 + timedelta(days=1))
        self.assertEqual(self.state_of(held).state, State.AVAILABLE)
        ev = self.events("slot.released", since=before).get()
        self.assertEqual(ev.data, {
            "pool_id": pool.public_id, "previous_listing_id": self.listing.public_id,
            "reason": "refund",
        })
        self.assertEqual(slots.sellable(pool), 1)

    def test_a_start_on_a_tier_without_a_slot_touches_no_slot(self):
        pool = self.make_pool(capacity=1)
        before = self.last_event_id()
        self.apply(Trigger.START, tier=self.verified, period_end=T0 + timedelta(days=30))
        self.assertFalse(self.events("slot.occupied", since=before).exists())
        self.assertEqual(self.rows(pool, State.AVAILABLE).count(), 1)
