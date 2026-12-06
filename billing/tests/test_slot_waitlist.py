"""Waitlist for a full slot scope (spec §6.6): joining, the T-10 notice that
says a slot *may* become available, no reservation at T-0, and clearing when the
incumbent renews or the unit is sold."""

from __future__ import annotations

from datetime import timedelta

from audit.models import OutboundMessage
from billing import jobs, slots
from billing.machine import Trigger
from billing.models import Slot, SlotWaitlistEntry
from billing.tests.base import T0
from billing.tests.test_slot_terms import TermBase
from directory.models import DirectoryUser
from osds.tenancy import tenant_context

State = Slot.State
DAY = timedelta(days=1)


class WaitlistBase(TermBase):
    def setUp(self):
        super().setUp()
        self.pool = self.make_pool(capacity=1, billing_mode="term", term_days=30)
        self.end = T0 + 30 * DAY
        self.notice = self.end - 10 * DAY
        self.third = self.make_listing("third-co", "Third Co")
        self.member_a = self.make_member(self.other, "a@member-a.example")
        self.member_b = self.make_member(self.third, "b@member-b.example")

    def make_member(self, listing, email):
        user = DirectoryUser.all_tenants.create(tenant=self.tenant, email=email, name="Member")
        return user

    def join(self, listing, user, now=T0):
        with tenant_context(self.tenant):
            return slots.join_waitlist(self.tenant, self.pool, listing, user=user, now=now)

    def mail(self):
        return OutboundMessage.all_tenants.filter(
            tenant=self.tenant, kind="slot.waitlist_notified"
        ).order_by("id")

    def entry(self, listing):
        return SlotWaitlistEntry.all_tenants.get(pool=self.pool, listing=listing)

    def fill_and_queue(self):
        self.buy(self.pool)
        self.join(self.other, self.member_a)
        self.join(self.third, self.member_b)


class JoinTests(WaitlistBase):
    def test_joining_records_an_entry_and_emits_the_event(self):
        self.buy(self.pool)
        before = self.last_event_id()
        entry = self.join(self.other, self.member_a)
        self.assertIsNone(entry.cleared_at)
        ev = self.events("slot.waitlist_joined", since=before).get()
        self.assertEqual(ev.subject, entry.public_id)
        self.assertEqual(ev.data, {
            "pool_id": self.pool.public_id, "user_id": self.member_a.public_id,
            "listing_id": self.other.public_id,
        })

    def test_joining_twice_keeps_one_entry_and_one_event(self):
        self.buy(self.pool)
        first = self.join(self.other, self.member_a)
        before = self.last_event_id()
        again = self.join(self.other, self.member_a)
        self.assertEqual(first.pk, again.pk)
        self.assertFalse(self.events("slot.waitlist_joined", since=before).exists())
        self.assertEqual(SlotWaitlistEntry.all_tenants.filter(pool=self.pool).count(), 1)

    def test_the_incumbent_cannot_join_the_waitlist_of_its_own_unit(self):
        self.buy(self.pool)
        before = self.last_event_id()
        with self.assertRaises(slots.PoolError):
            self.join(self.listing, self.member_a)
        self.assertFalse(self.events("slot.waitlist_joined", since=before).exists())
        self.assertFalse(SlotWaitlistEntry.all_tenants.exists())


class NoticeTests(WaitlistBase):
    def test_members_are_told_ten_days_out_that_a_slot_may_become_available(self):
        self.fill_and_queue()
        self.assertEqual(jobs.slot_waitlist_notices(now=self.notice - timedelta(seconds=1)).done, 0)
        self.assertFalse(self.events("slot.waitlist_notified").exists())
        before = self.last_event_id()
        self.assertEqual(jobs.slot_waitlist_notices(now=self.notice).done, 2)
        ev = self.events("slot.waitlist_notified", since=before).get()
        self.assertEqual(ev.data, {
            "pool_id": self.pool.public_id, "recipient_count": 2,
            "expected_available_at": self.end.isoformat(),
        })
        sent = {m.to_address: m for m in self.mail()}
        self.assertEqual(set(sent), {"a@member-a.example", "b@member-b.example"})
        for message in sent.values():
            self.assertIn(
                f"A Featured slot in {self.tenant.name} may become available on "
                f"{self.end:%Y-%m-%d}",
                message.body_text,
            )
            self.assertNotIn("is available", message.body_text)

    def test_the_notice_goes_out_once_per_member(self):
        self.fill_and_queue()
        jobs.slot_waitlist_notices(now=self.notice)
        before = self.last_event_id()
        self.assertEqual(jobs.slot_waitlist_notices(now=self.notice + DAY).done, 0)
        self.assertFalse(self.events(since=before).exists())
        self.assertEqual(self.mail().count(), 2)

    def test_a_member_who_joins_after_the_notice_is_told_on_the_next_run(self):
        self.buy(self.pool)
        self.join(self.other, self.member_a)
        jobs.slot_waitlist_notices(now=self.notice)
        self.join(self.third, self.member_b, now=self.notice + DAY)
        before = self.last_event_id()
        self.assertEqual(jobs.slot_waitlist_notices(now=self.notice + 2 * DAY).done, 1)
        ev = self.events("slot.waitlist_notified", since=before).get()
        self.assertEqual(ev.data["recipient_count"], 1)
        self.assertEqual(self.mail().count(), 2)

    def test_nothing_is_sent_when_the_incumbent_has_no_term_ending(self):
        self.buy(self.pool)
        self.join(self.other, self.member_a)
        self.assertEqual(jobs.slot_waitlist_notices(now=T0 + 5 * DAY).done, 0)
        self.assertEqual(self.mail().count(), 0)


class ReleaseRaceTests(WaitlistBase):
    def test_at_expiry_the_unit_is_released_and_nothing_is_reserved(self):
        self.fill_and_queue()
        jobs.slot_waitlist_notices(now=self.notice)
        before = self.last_event_id()
        jobs.entitlement_transitions(now=self.end)
        self.assertEqual(self.events("slot.released", since=before).get().data["reason"], "term_ended")
        # A buyer who never joined gets the unit ahead of both members.
        outsider = self.make_listing("walk-in", "Walk In")
        self.assertEqual(self.hold(outsider, now=self.end).pool_id, self.pool.pk)
        for member in (self.other, self.third):
            with self.assertRaises(slots.SlotsFull):
                self.hold(member, now=self.end)
        # Waiting did not move a member to the front, or out of the list.
        self.assertIsNone(self.entry(self.other).cleared_at)

    def test_the_first_member_to_hold_wins_and_the_other_is_refused(self):
        self.fill_and_queue()
        jobs.slot_waitlist_notices(now=self.notice)
        jobs.entitlement_transitions(now=self.end)
        # The second member is first to the unit: order of joining is irrelevant.
        self.assertEqual(self.hold(self.third, now=self.end).pool_id, self.pool.pk)
        with self.assertRaises(slots.SlotsFull):
            self.hold(self.other, now=self.end)


class ClearTests(WaitlistBase):
    def test_a_renewal_clears_the_notified_members(self):
        self.fill_and_queue()
        jobs.slot_waitlist_notices(now=self.notice)
        before = self.last_event_id()
        self.apply(Trigger.PAYMENT_SUCCEEDED, now=self.end - 5 * DAY, period_end=self.end)
        ev = self.events("slot.waitlist_cleared", since=before).get()
        self.assertEqual(ev.data, {"pool_id": self.pool.public_id, "reason": "renewed"})
        self.assertIsNotNone(self.entry(self.other).cleared_at)
        self.assertIsNotNone(self.entry(self.third).cleared_at)
        # Cleared, not sold to: the incumbent still holds the unit.
        self.assertEqual(self.rows(self.pool, State.OCCUPIED).get().listing_id, self.listing.pk)
        self.assertFalse(self.events("slot.occupied", since=before).exists())

    def test_a_renewal_before_any_notice_clears_nobody(self):
        self.fill_and_queue()
        before = self.last_event_id()
        self.apply(Trigger.PAYMENT_SUCCEEDED, now=T0 + 5 * DAY, period_end=T0 + 6 * DAY)
        self.assertFalse(self.events("slot.waitlist_cleared", since=before).exists())
        self.assertIsNone(self.entry(self.other).cleared_at)

    def test_the_unit_being_sold_clears_the_notified_members(self):
        self.fill_and_queue()
        jobs.slot_waitlist_notices(now=self.notice)
        jobs.entitlement_transitions(now=self.end)
        before = self.last_event_id()
        self.hold(self.other, now=self.end)
        self.apply(Trigger.START, listing=self.other, tier=self.featured, now=self.end,
                   period_end=self.end + 30 * DAY)
        ev = self.events("slot.waitlist_cleared", since=before).get()
        self.assertEqual(ev.data, {"pool_id": self.pool.public_id, "reason": "sold"})
        self.assertIsNotNone(self.entry(self.other).cleared_at)
        self.assertIsNotNone(self.entry(self.third).cleared_at)

    def test_a_sale_that_leaves_a_unit_free_clears_nobody(self):
        with tenant_context(self.tenant):
            slots.update_pool(self.pool, actor=self.admin, capacity=3)
        self.buy(self.pool)
        entry = self.join(self.other, self.member_a)
        SlotWaitlistEntry.all_tenants.filter(pk=entry.pk).update(notified_at=T0)
        before = self.last_event_id()
        self.buy(self.pool, listing=self.third)
        self.assertEqual(self.rows(self.pool, State.AVAILABLE).count(), 1)
        self.assertFalse(self.events("slot.waitlist_cleared", since=before).exists())
        self.assertIsNone(self.entry(self.other).cleared_at)
