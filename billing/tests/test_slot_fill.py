"""Unsold slot fill (spec §6.6): locked -> default featured -> random rotation."""

from __future__ import annotations

import random

from django.test import Client, override_settings

from billing import slot_fill, slots
from billing.models import Slot, SlotPool
from billing.tests.test_slots import SlotPoolTestBase
from directory.models import Listing
from osds.tenancy import tenant_context

State = Slot.State


class FillBase(SlotPoolTestBase):
    def setUp(self):
        super().setUp()
        self.a = self.make_listing("a-co", "A Co")
        self.b = self.make_listing("b-co", "B Co")
        self.c = self.make_listing("c-co", "C Co")

    def fill(self, pool, rng=None):
        with tenant_context(self.tenant):
            return slot_fill.fill_pool(pool, rng=rng or random.Random(1))

    def set_state(self, pool, state, listing=None, n=1):
        for row in self.rows(pool, State.AVAILABLE)[:n]:
            Slot.all_tenants.filter(pk=row.pk).update(state=state, listing=listing)

    def ids(self, listings):
        return sorted(item.slug for item in listings)


class DefaultTests(FillBase):
    def test_a_pool_with_a_default_shows_it(self):
        pool = self.make_pool(capacity=2, default_listing=self.a)
        self.assertEqual(self.ids(self.fill(pool)), ["a-co"])

    def test_the_default_is_always_the_same_listing(self):
        pool = self.make_pool(capacity=2, default_listing=self.a)
        for seed in range(10):
            self.assertEqual(self.ids(self.fill(pool, random.Random(seed))), ["a-co"])

    def test_an_unpublished_default_falls_through_to_rotation(self):
        pool = self.make_pool(capacity=1, default_listing=self.a)
        Listing.all_tenants.filter(pk=self.a.pk).update(visibility=Listing.Visibility.DRAFT)
        self.assertNotIn("a-co", self.ids(self.fill(pool)))
        self.assertEqual(len(self.fill(pool)), 1)


class RotationTests(FillBase):
    def test_no_default_picks_from_eligible_listings(self):
        pool = self.make_pool(capacity=1)
        shown = self.fill(pool)
        self.assertEqual(len(shown), 1)
        self.assertIn(shown[0].slug, {"a-co", "b-co", "c-co", self.listing.slug})

    def test_rotation_varies_per_call(self):
        pool = self.make_pool(capacity=1)
        seen = {self.fill(pool, random.Random(seed))[0].slug for seed in range(40)}
        self.assertGreater(len(seen), 1)

    def test_one_listing_fills_at_most_one_unit(self):
        pool = self.make_pool(capacity=3)
        shown = self.fill(pool)
        self.assertEqual(len(shown), 3)
        self.assertEqual(len({item.pk for item in shown}), 3)

    def test_fewer_eligible_listings_than_units_shows_what_exists(self):
        pool = self.make_pool(capacity=10)
        total = Listing.all_tenants.filter(tenant=self.tenant).count()
        self.assertEqual(len(self.fill(pool)), total)

    def test_only_published_listings_are_eligible(self):
        pool = self.make_pool(capacity=10)
        Listing.all_tenants.filter(pk=self.b.pk).update(visibility=Listing.Visibility.DRAFT)
        self.assertNotIn("b-co", self.ids(self.fill(pool)))

    def test_a_category_pool_draws_only_from_its_category(self):
        pool = self.make_pool(capacity=10, scope_type=SlotPool.Scope.CATEGORY, category=self.plumbers)
        with tenant_context(self.tenant):
            self.a.categories.set([self.plumbers])
        self.assertEqual(self.ids(self.fill(pool)), ["a-co"])

    def test_a_location_pool_draws_only_from_its_locality(self):
        pool = self.make_pool(capacity=10, scope_type=SlotPool.Scope.LOCATION, locality="Leeds")
        Listing.all_tenants.filter(pk=self.b.pk).update(locality="Leeds")
        self.assertEqual(self.ids(self.fill(pool)), ["b-co"])

    def test_a_listing_already_placed_in_the_pool_is_not_filled_again(self):
        pool = self.make_pool(capacity=3)
        self.set_state(pool, State.OCCUPIED, self.a)
        self.assertNotIn("a-co", self.ids(self.fill(pool)))


class LockedTests(FillBase):
    def test_locked_units_are_never_filled(self):
        pool = self.make_pool(capacity=3, locked=3, default_listing=self.a)
        self.assertEqual(self.fill(pool), [])

    def test_locked_units_reduce_the_number_filled(self):
        pool = self.make_pool(capacity=4, locked=2)
        self.assertEqual(len(self.fill(pool)), 2)

    def test_occupied_units_are_not_filled(self):
        pool = self.make_pool(capacity=2)
        self.set_state(pool, State.OCCUPIED, self.a, n=2)
        self.assertEqual(self.fill(pool), [])

    def test_a_held_unit_is_not_filled(self):
        pool = self.make_pool(capacity=2)
        self.set_state(pool, State.HELD, self.a, n=2)
        self.assertEqual(self.fill(pool), [])

    def test_a_fully_unavailable_pool_shows_no_default(self):
        pool = self.make_pool(capacity=1, default_listing=self.b)
        self.set_state(pool, State.HELD, self.a)
        self.assertEqual(self.fill(pool), [])


class ScopeTests(FillBase):
    def page_fill(self, **kw):
        with tenant_context(self.tenant):
            return slot_fill.featured_fill(self.tenant, rng=random.Random(2), **kw)

    def test_a_new_directory_never_shows_empty_featured_slots(self):
        self.make_pool(capacity=2)
        self.assertEqual(len(self.page_fill()), 2)

    def test_a_global_pool_applies_to_a_category_page(self):
        self.make_pool(capacity=1, default_listing=self.a)
        self.assertEqual(self.ids(self.page_fill(category=self.plumbers)), ["a-co"])

    def test_a_category_pool_applies_only_to_its_category(self):
        self.make_pool(capacity=1, scope_type=SlotPool.Scope.CATEGORY, category=self.plumbers,
                       default_listing=self.a)
        self.assertEqual(self.page_fill(), [])
        self.assertEqual(self.ids(self.page_fill(category=self.plumbers)), ["a-co"])

    def test_a_listing_is_shown_once_across_pools(self):
        self.make_pool(capacity=1, default_listing=self.a)
        self.make_pool(capacity=1, scope_type=SlotPool.Scope.CATEGORY, category=self.plumbers,
                       default_listing=self.a)
        self.assertEqual(self.ids(self.page_fill(category=self.plumbers)), ["a-co"])

    def test_pools_of_another_tenant_are_not_used(self):
        from tenants.models import Tenant
        other = Tenant.objects.create(slug="other", name="Other", primary_domain="other.test")
        with tenant_context(self.tenant):
            self.assertEqual(slot_fill.featured_fill(other), [])


@override_settings(ALLOWED_HOSTS=["*"], OSDS_CONSOLE_HOST="console.test")
class CategoryPageTests(FillBase):
    def test_the_category_page_shows_the_featured_fill(self):
        from django.utils import timezone
        from tenants.models import InstallSetup
        InstallSetup.objects.create(token_hash="x" * 64, completed_at=timezone.now())
        host = self.tenant.primary_domain
        Tenant = type(self.tenant)
        Tenant.objects.filter(pk=self.tenant.pk).update(primary_domain="acme.test")
        host = "acme.test"
        with tenant_context(self.tenant):
            self.a.categories.set([self.plumbers])
        self.make_pool(capacity=1, default_listing=self.b)
        body = Client().get(f"/{self.plumbers.slug}", HTTP_HOST=host, follow=True).content.decode()
        self.assertIn("B Co", body)
        self.assertIn('class="featured"', body)
