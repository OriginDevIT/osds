"""Slot pools and capacity (spec §6.6): the capacity math, one row per capacity
unit allocated with a row lock, the capacity event, and the admin pages."""

from __future__ import annotations

import threading

from django.db import connection, transaction
from django.test import Client, override_settings
from django.utils import timezone

from billing import slots
from billing.models import Slot, SlotPool
from billing.tests.base import BillingTransactionTestCase, Role
from directory.models import Category
from osds.tenancy import tenant_context
from tenants.models import InstallSetup, Tenant

Scope = SlotPool.Scope


class SlotPoolTestBase(BillingTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.operator(Role.ADMIN)
        self.plumbers = Category.all_tenants.create(
            tenant=self.tenant, listing_type=self.lt, slug="plumbers", name="Plumbers"
        )

    def make_pool(self, **kw):
        kw.setdefault("scope_type", Scope.GLOBAL)
        kw.setdefault("tier", self.featured)
        kw.setdefault("capacity", 3)
        with tenant_context(self.tenant):
            return slots.create_pool(self.tenant, actor=self.admin, **kw)

    def rows(self, pool, state=None):
        qs = Slot.all_tenants.filter(pool=pool)
        return qs.filter(state=state) if state else qs

    def capacity_events(self):
        return self.events("slot.capacity_changed")


class CapacityMathTests(SlotPoolTestBase):
    def test_sellable_is_capacity_minus_locked_minus_occupied(self):
        pool = self.make_pool(capacity=5, locked=1)
        self.assertEqual(slots.sellable(pool), 4)
        Slot.all_tenants.filter(pool=pool, state=Slot.State.AVAILABLE).first()
        s = self.rows(pool, Slot.State.AVAILABLE).first()
        Slot.all_tenants.filter(pk=s.pk).update(state=Slot.State.OCCUPIED, listing=self.listing)
        self.assertEqual(slots.sellable(pool), 3)

    def test_a_fully_locked_pool_sells_nothing(self):
        self.assertEqual(slots.sellable(self.make_pool(capacity=2, locked=2)), 0)

    def test_there_is_one_row_per_capacity_unit(self):
        pool = self.make_pool(capacity=4, locked=1)
        self.assertEqual(self.rows(pool).count(), 4)
        self.assertEqual(self.rows(pool, Slot.State.LOCKED).count(), 1)
        self.assertEqual(self.rows(pool, Slot.State.AVAILABLE).count(), 3)

    def test_growing_adds_available_rows(self):
        pool = self.make_pool(capacity=2)
        with tenant_context(self.tenant):
            slots.update_pool(pool, actor=self.admin, capacity=5)
        self.assertEqual(self.rows(pool).count(), 5)
        self.assertEqual(slots.sellable(SlotPool.all_tenants.get(pk=pool.pk)), 5)

    def test_shrinking_removes_available_rows_only(self):
        pool = self.make_pool(capacity=4, locked=1)
        s = self.rows(pool, Slot.State.AVAILABLE).first()
        Slot.all_tenants.filter(pk=s.pk).update(state=Slot.State.OCCUPIED, listing=self.listing)
        with tenant_context(self.tenant):
            slots.update_pool(pool, actor=self.admin, capacity=2)
        self.assertEqual(self.rows(pool).count(), 2)
        self.assertEqual(self.rows(pool, Slot.State.OCCUPIED).count(), 1)
        self.assertEqual(self.rows(pool, Slot.State.LOCKED).count(), 1)

    def test_capacity_cannot_drop_below_what_is_locked_or_in_use(self):
        pool = self.make_pool(capacity=4, locked=1)
        s = self.rows(pool, Slot.State.AVAILABLE).first()
        Slot.all_tenants.filter(pk=s.pk).update(state=Slot.State.OCCUPIED, listing=self.listing)
        with tenant_context(self.tenant), self.assertRaises(slots.PoolError):
            slots.update_pool(pool, actor=self.admin, capacity=1)
        self.assertEqual(self.rows(pool).count(), 4)

    def test_locking_and_unlocking_moves_rows_and_leaves_capacity(self):
        pool = self.make_pool(capacity=3)
        with tenant_context(self.tenant):
            slots.update_pool(pool, actor=self.admin, locked=2)
        self.assertEqual(self.rows(pool, Slot.State.LOCKED).count(), 2)
        self.assertEqual(slots.sellable(SlotPool.all_tenants.get(pk=pool.pk)), 1)
        with tenant_context(self.tenant):
            slots.update_pool(SlotPool.all_tenants.get(pk=pool.pk), actor=self.admin, locked=0)
        self.assertEqual(self.rows(pool, Slot.State.LOCKED).count(), 0)
        self.assertEqual(self.rows(pool, Slot.State.AVAILABLE).count(), 3)

    def test_locked_cannot_exceed_the_unsold_capacity(self):
        pool = self.make_pool(capacity=2)
        with tenant_context(self.tenant), self.assertRaises(slots.PoolError):
            slots.update_pool(pool, actor=self.admin, locked=3)

    def test_the_database_refuses_locked_above_capacity_or_negative(self):
        from django.db import IntegrityError

        for kw in ({"capacity": 1, "locked": 2}, {"capacity": -1}):
            with self.subTest(kw=kw), self.assertRaises(IntegrityError), transaction.atomic():
                SlotPool.all_tenants.create(
                    tenant=self.tenant, scope_type=Scope.GLOBAL, tier=self.featured, **kw
                )


class ScopeTests(SlotPoolTestBase):
    def test_each_scope_takes_exactly_its_fields(self):
        self.make_pool(scope_type=Scope.CATEGORY, category=self.plumbers)
        self.make_pool(scope_type=Scope.LOCATION, locality="Lakeview")
        self.make_pool(scope_type=Scope.CATEGORY_LOCATION, category=self.plumbers, locality="Lakeview")
        self.make_pool(scope_type=Scope.GLOBAL)
        self.assertEqual(SlotPool.all_tenants.filter(tenant=self.tenant).count(), 4)

    def test_wrong_fields_for_a_scope_are_refused(self):
        bad = [
            {"scope_type": Scope.CATEGORY},
            {"scope_type": Scope.CATEGORY, "category": self.plumbers, "locality": "X"},
            {"scope_type": Scope.LOCATION},
            {"scope_type": Scope.LOCATION, "locality": "X", "category": self.plumbers},
            {"scope_type": Scope.CATEGORY_LOCATION, "category": self.plumbers},
            {"scope_type": Scope.CATEGORY_LOCATION, "locality": "X"},
            {"scope_type": Scope.GLOBAL, "locality": "X"},
            {"scope_type": "galaxy"},
        ]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(slots.PoolError):
                self.make_pool(**kw)
        self.assertFalse(SlotPool.all_tenants.exists())

    def test_one_pool_per_scope_and_tier(self):
        self.make_pool(scope_type=Scope.LOCATION, locality="Lakeview")
        with self.assertRaises(slots.PoolError):
            self.make_pool(scope_type=Scope.LOCATION, locality="Lakeview")
        with self.assertRaises(slots.PoolError):
            self.make_pool(scope_type=Scope.GLOBAL) and self.make_pool(scope_type=Scope.GLOBAL)

    def test_another_tenants_category_or_listing_is_refused(self):
        other = Tenant.objects.create(slug="o", name="O")
        from directory.models import ListingType, Listing

        olt = ListingType.all_tenants.create(
            tenant=other, key="b", label_singular="B", label_plural="Bs", path_segment="bs"
        )
        ocat = Category.all_tenants.create(tenant=other, listing_type=olt, slug="c", name="C")
        olisting = Listing.all_tenants.create(
            tenant=other, listing_type=olt, slug="l", name="L",
            visibility=Listing.Visibility.PUBLISHED,
        )
        with self.assertRaises(slots.PoolError):
            self.make_pool(scope_type=Scope.CATEGORY, category=ocat)
        with self.assertRaises(slots.PoolError):
            self.make_pool(default_listing=olisting)

    def test_the_default_listing_is_optional_and_settable(self):
        pool = self.make_pool(default_listing=self.listing)
        self.assertEqual(pool.default_listing_id, self.listing.pk)
        with tenant_context(self.tenant):
            slots.update_pool(pool, actor=self.admin, default_listing=None)
        self.assertIsNone(SlotPool.all_tenants.get(pk=pool.pk).default_listing_id)

    def test_pool_ids_are_prefixed(self):
        pool = self.make_pool()
        self.assertTrue(pool.public_id.startswith("pool_"))
        self.assertTrue(self.rows(pool).first().public_id.startswith("slot_"))


class CapacityEventTests(SlotPoolTestBase):
    def test_a_capacity_change_emits_slot_capacity_changed(self):
        pool = self.make_pool(capacity=2)
        before = self.capacity_events().count()
        with tenant_context(self.tenant):
            slots.update_pool(pool, actor=self.admin, capacity=5)
        self.assertEqual(self.capacity_events().count(), before + 1)
        ev = self.capacity_events().last()
        self.assertEqual(ev.subject, pool.public_id)
        self.assertEqual(ev.data, {
            "pool_id": pool.public_id, "from": 2, "to": 5, "changed_by": self.admin.public_id,
        })
        self.assertEqual(ev.actor["id"], self.admin.public_id)

    def test_creating_a_pool_emits_the_change_from_zero(self):
        pool = self.make_pool(capacity=3)
        ev = self.capacity_events().last()
        self.assertEqual((ev.data["pool_id"], ev.data["from"], ev.data["to"]),
                         (pool.public_id, 0, 3))

    def test_changes_that_leave_capacity_alone_emit_nothing(self):
        pool = self.make_pool(capacity=3)
        before = self.capacity_events().count()
        with tenant_context(self.tenant):
            slots.update_pool(pool, actor=self.admin, locked=1, default_listing=self.listing)
            slots.update_pool(SlotPool.all_tenants.get(pk=pool.pk), actor=self.admin, capacity=3)
        self.assertEqual(self.capacity_events().count(), before)

    def test_a_refused_change_emits_nothing(self):
        pool = self.make_pool(capacity=3, locked=3)
        before = self.capacity_events().count()
        with tenant_context(self.tenant), self.assertRaises(slots.PoolError):
            slots.update_pool(pool, actor=self.admin, capacity=1)
        self.assertEqual(self.capacity_events().count(), before)

    def test_deleting_a_pool_reports_capacity_going_to_zero(self):
        pool = self.make_pool(capacity=2)
        pid = pool.public_id
        with tenant_context(self.tenant):
            slots.delete_pool(pool, actor=self.admin)
        self.assertFalse(SlotPool.all_tenants.filter(public_id=pid).exists())
        self.assertEqual(Slot.all_tenants.filter(pool__public_id=pid).count(), 0)
        ev = self.capacity_events().last()
        self.assertEqual((ev.data["from"], ev.data["to"]), (2, 0))

    def test_a_pool_with_a_slot_in_use_cannot_be_deleted(self):
        pool = self.make_pool(capacity=2)
        s = self.rows(pool, Slot.State.AVAILABLE).first()
        Slot.all_tenants.filter(pk=s.pk).update(state=Slot.State.OCCUPIED, listing=self.listing)
        with tenant_context(self.tenant), self.assertRaises(slots.PoolError):
            slots.delete_pool(pool, actor=self.admin)
        self.assertTrue(SlotPool.all_tenants.filter(pk=pool.pk).exists())


class AllocationTests(SlotPoolTestBase):
    def test_allocation_returns_an_available_row_and_never_a_locked_one(self):
        pool = self.make_pool(capacity=2, locked=1)
        with tenant_context(self.tenant), transaction.atomic():
            first = slots.lock_available_slot(pool)
            self.assertEqual(first.state, Slot.State.AVAILABLE)
        with tenant_context(self.tenant), transaction.atomic():
            # The only available row is free again once the first transaction ends.
            self.assertEqual(slots.lock_available_slot(pool).pk, first.pk)

    def test_an_empty_pool_allocates_nothing(self):
        pool = self.make_pool(capacity=1, locked=1)
        with tenant_context(self.tenant), transaction.atomic():
            self.assertIsNone(slots.lock_available_slot(pool))

    def test_allocation_outside_a_transaction_is_refused(self):
        pool = self.make_pool(capacity=1)
        with tenant_context(self.tenant), self.assertRaises(slots.PoolError):
            slots.lock_available_slot(pool)

    def test_two_buyers_cannot_take_the_same_last_row(self):
        pool = self.make_pool(capacity=1)
        result = {}

        def other_buyer():
            try:
                with tenant_context(self.tenant), transaction.atomic():
                    result["row"] = slots.lock_available_slot(pool)
            finally:
                connection.close()

        with tenant_context(self.tenant), transaction.atomic():
            mine = slots.lock_available_slot(pool)
            self.assertIsNotNone(mine)
            t = threading.Thread(target=other_buyer)
            t.start()
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
        self.assertIsNone(result["row"])

    def test_concurrent_buyers_get_distinct_rows(self):
        pool = self.make_pool(capacity=3)
        got, barrier = [], threading.Barrier(3)

        def buyer():
            try:
                with tenant_context(self.tenant), transaction.atomic():
                    row = slots.lock_available_slot(pool)
                    got.append(row.pk if row else None)
                    barrier.wait(timeout=10)
            finally:
                connection.close()

        threads = [threading.Thread(target=buyer) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(len(got), 3)
        self.assertEqual(len(set(got)), 3)
        self.assertNotIn(None, got)


@override_settings(ALLOWED_HOSTS=["*"], OSDS_CONSOLE_HOST="console.test",
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PoolPageTests(SlotPoolTestBase):
    def setUp(self):
        super().setUp()
        InstallSetup.objects.create(token_hash="x" * 64, completed_at=timezone.now())

    def client_for(self, role):
        c = Client()
        c.force_login(self.operator(role))
        return c

    def get(self, c, path):
        return c.get(path, HTTP_HOST="acme.test")

    def post(self, c, path, data=None):
        return c.post(path, data or {}, HTTP_HOST="acme.test")

    def test_only_the_admin_reaches_pool_pages(self):
        for role in (Role.SUPPORT, Role.MODERATOR, Role.EDITOR, Role.MANAGER):
            with self.subTest(role=role):
                c = self.client_for(role)
                self.assertEqual(self.get(c, "/admin/slots/").status_code, 403)
                self.assertEqual(self.post(c, "/admin/slots/new/", {}).status_code, 403)
        self.assertEqual(self.get(self.client_for(Role.ADMIN), "/admin/slots/").status_code, 200)

    def test_the_list_shows_capacity_and_sellable(self):
        self.make_pool(scope_type=Scope.LOCATION, locality="Lakeview", capacity=5, locked=2)
        r = self.get(self.client_for(Role.ADMIN), "/admin/slots/")
        self.assertContains(r, "Lakeview")
        self.assertContains(r, "Sellable")

    def test_admin_can_create_and_edit_a_pool(self):
        c = self.client_for(Role.ADMIN)
        r = self.post(c, "/admin/slots/new/", {
            "scope_type": "category_location", "category": self.plumbers.public_id,
            "locality": "Lakeview", "tier": self.featured.key, "capacity": "3", "locked": "1",
        })
        self.assertEqual(r.status_code, 302)
        pool = SlotPool.all_tenants.get(tenant=self.tenant)
        self.assertEqual((pool.capacity, pool.locked, pool.locality), (3, 1, "Lakeview"))
        before = self.capacity_events().count()
        r = self.post(c, f"/admin/slots/{pool.public_id}/", {"capacity": "6", "locked": "1"})
        self.assertEqual(r.status_code, 302)
        pool = SlotPool.all_tenants.get(pk=pool.pk)
        self.assertEqual(pool.capacity, 6)
        self.assertEqual(self.capacity_events().count(), before + 1)

    def test_a_refused_pool_shows_the_reason_and_saves_nothing(self):
        c = self.client_for(Role.ADMIN)
        r = self.post(c, "/admin/slots/new/", {
            "scope_type": "category", "tier": self.featured.key, "capacity": "3", "locked": "0",
        })
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "category")
        self.assertFalse(SlotPool.all_tenants.exists())

    def test_delete_is_post_only_and_another_tenants_pool_is_404(self):
        c = self.client_for(Role.ADMIN)
        pool = self.make_pool()
        self.assertEqual(self.get(c, f"/admin/slots/{pool.public_id}/delete/").status_code, 405)
        self.assertEqual(self.post(c, f"/admin/slots/{pool.public_id}/delete/").status_code, 302)
        self.assertFalse(SlotPool.all_tenants.filter(pk=pool.pk).exists())
        other = Tenant.objects.create(slug="o", name="O")
        foreign = SlotPool.all_tenants.create(
            tenant=other, scope_type=Scope.GLOBAL, tier=self.featured, capacity=1
        )
        self.assertEqual(self.get(c, f"/admin/slots/{foreign.public_id}/").status_code, 404)
