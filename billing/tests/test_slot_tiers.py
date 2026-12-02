"""Slot-backed tiers: creating one, and comping a listing onto one (spec §6.6,
§6.8). A comp consumes exactly one unit of sellable capacity and gives it back
when the comp ends."""

from __future__ import annotations

from datetime import timedelta

from django.test import Client, override_settings
from django.utils import timezone

from audit.models import CommandLog
from billing import commands, machine, slots, tiers
from billing.models import Entitlement, Slot, SlotPool, Tier
from billing.tests.base import T0, BillingTransactionTestCase, Role
from directory.models import Category
from osds.tenancy import tenant_context
from tenants.models import InstallSetup

S = Entitlement.Status
Scope = SlotPool.Scope


class SlotTierBase(BillingTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.operator(Role.ADMIN)
        self.manager = self.operator(Role.MANAGER)
        Tier.all_tenants.filter(pk=self.featured.pk).update(uses_slot=True)
        self.featured.refresh_from_db()

    def make_pool(self, **kw):
        kw.setdefault("scope_type", Scope.GLOBAL)
        kw.setdefault("tier", self.featured)
        kw.setdefault("capacity", 3)
        with tenant_context(self.tenant):
            return slots.create_pool(self.tenant, actor=self.admin, **kw)

    def sellable(self, pool):
        return slots.sellable(SlotPool.all_tenants.get(pk=pool.pk))

    def grant(self, listing=None, **kw):
        kw.setdefault("tier_key", "featured")
        kw.setdefault("reason", "launch partner")
        with tenant_context(self.tenant):
            return commands.grant_comp(
                self.tenant, listing=listing or self.listing, operator=self.manager, **kw
            )

    def refused(self, **kw) -> str:
        with self.assertRaises(commands.EntitlementRefused) as cm:
            self.grant(**kw)
        return cm.exception.reason


class SlotTierCreateTests(SlotTierBase):
    def create(self, **kw):
        kw.setdefault("key", "gold")
        kw.setdefault("name", "Gold")
        kw.setdefault("rank", 3)
        with tenant_context(self.tenant):
            return tiers.create_tier(self.tenant, actor=self.admin, **kw)

    def test_a_slot_backed_tier_can_be_created(self):
        tier = self.create(uses_slot=True, purchasable=True, price_minor=9900,
                           currency="USD", interval="month")
        self.assertTrue(Tier.all_tenants.get(pk=tier.pk).uses_slot)

    def test_the_settings_event_carries_uses_slot(self):
        self.create(uses_slot=True)
        change = self.events("tenant.settings_changed").last().data["changes"][0]
        self.assertTrue(change["value"]["uses_slot"])

    def test_a_non_purchasable_slot_backed_tier_can_be_created_for_comps(self):
        self.assertTrue(self.create(uses_slot=True).uses_slot)

    def test_the_free_fallback_cannot_be_slot_backed(self):
        with self.assertRaises(tiers.TierError):
            self.create(key="free2", rank=0, uses_slot=True)
        self.assertFalse(Tier.all_tenants.filter(key="free2").exists())

    def test_a_tier_can_become_slot_backed_while_nothing_uses_it(self):
        tier = self.create()
        with tenant_context(self.tenant):
            tiers.update_tier(tier, actor=self.admin, uses_slot=True)
        self.assertTrue(Tier.all_tenants.get(pk=tier.pk).uses_slot)

    def test_the_slot_flag_is_fixed_once_listings_hold_the_tier(self):
        self.apply(machine.Trigger.START, tier=self.verified,
                   period_end=T0 + timedelta(days=30))
        with self.assertRaises(tiers.TierError):
            with tenant_context(self.tenant):
                tiers.update_tier(Tier.all_tenants.get(pk=self.verified.pk),
                                  actor=self.admin, uses_slot=True)
        self.assertFalse(Tier.all_tenants.get(pk=self.verified.pk).uses_slot)

    def test_the_slot_flag_is_fixed_once_a_pool_uses_the_tier(self):
        self.make_pool()
        with self.assertRaises(tiers.TierError):
            with tenant_context(self.tenant):
                tiers.update_tier(Tier.all_tenants.get(pk=self.featured.pk),
                                  actor=self.admin, uses_slot=False)
        self.assertTrue(Tier.all_tenants.get(pk=self.featured.pk).uses_slot)


class SlotCompTests(SlotTierBase):
    def test_a_comp_reduces_sellable_capacity_by_exactly_one(self):
        pool = self.make_pool(capacity=3, locked=1)
        self.assertEqual(self.sellable(pool), 2)
        self.grant()
        self.assertEqual(self.sellable(pool), 1)
        self.assertEqual(self.ent().status, S.COMPED)
        self.assertEqual(self.fresh().current_tier, self.featured)
        taken = Slot.all_tenants.get(pool=pool, state=Slot.State.OCCUPIED)
        self.assertEqual(taken.listing, self.listing)

    def test_a_second_listing_takes_a_second_unit(self):
        pool = self.make_pool(capacity=3)
        other = self.make_listing("b-co", "B Co")
        self.grant()
        self.grant(listing=other)
        self.assertEqual(self.sellable(pool), 1)

    def test_a_full_pool_refuses_the_comp_and_writes_nothing(self):
        pool = self.make_pool(capacity=1)
        self.grant()
        other = self.make_listing("b-co", "B Co")
        self.assertEqual(self.refused(listing=other), "slot_full")
        self.assertFalse(Entitlement.all_tenants.filter(listing=other).exists())
        self.assertIsNone(self.fresh(other).current_tier)
        self.assertEqual(self.sellable(pool), 0)
        self.assertEqual(CommandLog.objects.filter(command="entitlement.grant").last().outcome,
                         "rejected")

    def test_locked_units_are_not_available_to_a_comp(self):
        self.make_pool(capacity=2, locked=2)
        self.assertEqual(self.refused(), "slot_full")

    def test_a_tier_with_no_pool_for_the_listing_refuses(self):
        self.assertEqual(self.refused(), "no_pool")
        self.assertFalse(Entitlement.all_tenants.exists())

    def test_the_comp_draws_from_the_pool_matching_the_listing(self):
        cat = Category.all_tenants.create(
            tenant=self.tenant, listing_type=self.lt, slug="plumbers", name="Plumbers")
        elsewhere = Category.all_tenants.create(
            tenant=self.tenant, listing_type=self.lt, slug="roofers", name="Roofers")
        mine = self.make_pool(scope_type=Scope.CATEGORY, category=cat, capacity=1)
        other = self.make_pool(scope_type=Scope.CATEGORY, category=elsewhere, capacity=1)
        self.assertEqual(self.refused(), "no_pool")
        self.listing.categories.add(cat)
        self.grant()
        self.assertEqual(self.sellable(mine), 0)
        self.assertEqual(self.sellable(other), 1)

    def test_a_location_pool_matches_the_listing_locality(self):
        pool = self.make_pool(scope_type=Scope.LOCATION, locality="Lakeview", capacity=1)
        self.assertEqual(self.refused(), "no_pool")
        type(self.listing).all_tenants.filter(pk=self.listing.pk).update(locality="Lakeview")
        self.listing.refresh_from_db()
        self.grant()
        self.assertEqual(self.sellable(pool), 0)

    def test_the_most_specific_pool_with_room_is_used(self):
        cat = Category.all_tenants.create(
            tenant=self.tenant, listing_type=self.lt, slug="plumbers", name="Plumbers")
        self.listing.categories.add(cat)
        broad = self.make_pool(capacity=2)
        narrow = self.make_pool(scope_type=Scope.CATEGORY, category=cat, capacity=1)
        self.grant()
        self.assertEqual((self.sellable(narrow), self.sellable(broad)), (0, 2))
        other = self.make_listing("b-co", "B Co")
        other_obj = type(other).all_tenants.get(pk=other.pk)
        other_obj.categories.add(cat)
        self.grant(listing=other_obj)
        self.assertEqual(self.sellable(broad), 1)

    def test_revoking_the_comp_gives_the_unit_back(self):
        pool = self.make_pool(capacity=2)
        self.grant()
        with tenant_context(self.tenant):
            commands.revoke_comp(self.tenant, listing=self.listing, operator=self.manager,
                                 reason="ended")
        self.assertEqual(self.sellable(pool), 2)
        self.assertFalse(Slot.all_tenants.filter(pool=pool, listing=self.listing).exists())

    def test_an_expired_comp_gives_the_unit_back(self):
        pool = self.make_pool(capacity=1)
        end = timezone.now() + timedelta(days=5)
        self.grant(expires_at=end)
        self.assertEqual(self.sellable(pool), 0)
        self.apply(machine.Trigger.COMP_EXPIRED, now=end + timedelta(minutes=1))
        self.assertEqual(self.sellable(pool), 1)

    def test_regranting_a_comp_does_not_take_a_second_unit(self):
        pool = self.make_pool(capacity=3)
        self.grant()
        self.grant(reason="renewed")
        self.assertEqual(self.sellable(pool), 2)

    def test_moving_a_comp_to_a_non_slot_tier_gives_the_unit_back(self):
        pool = self.make_pool(capacity=1)
        self.grant()
        self.grant(tier_key="verified")
        self.assertEqual(self.sellable(pool), 1)

    def test_a_non_slot_comp_touches_no_capacity(self):
        pool = self.make_pool(capacity=2)
        self.grant(tier_key="verified")
        self.assertEqual(self.sellable(pool), 2)

    def test_the_old_refusal_is_gone(self):
        self.assertNotIn("not available yet", " ".join(commands.REFUSAL_TEXT.values()))
        self.make_pool()
        self.grant()
        self.assertEqual(self.ent().status, S.COMPED)

    def test_override_still_cannot_land_on_a_slot_tier(self):
        self.make_pool()
        with tenant_context(self.tenant):
            with self.assertRaises(commands.EntitlementRefused) as cm:
                commands.override_entitlement(
                    self.tenant, listing=self.listing, operator=self.manager,
                    to_status="active", reason="x", tier_key="featured",
                    period_end=timezone.now() + timedelta(days=3))
        self.assertEqual(cm.exception.reason, "tier_slot")

    def test_the_comp_emits_occupied_and_release_emits_released(self):
        pool = self.make_pool(capacity=1)
        before = self.last_event_id()
        self.grant()
        occ = self.events("slot.occupied", since=before).get()
        self.assertEqual(occ.data["pool_id"], pool.public_id)
        self.assertEqual(occ.data["listing_id"], self.listing.public_id)
        self.assertIsNone(occ.data["term_days"])
        before = self.last_event_id()
        with tenant_context(self.tenant):
            commands.revoke_comp(self.tenant, listing=self.listing, operator=self.manager,
                                 reason="ended")
        rel = self.events("slot.released", since=before).get()
        self.assertEqual(rel.data["previous_listing_id"], self.listing.public_id)
        self.assertEqual(rel.data["reason"], "comp_ended")


@override_settings(ALLOWED_HOSTS=["*"], OSDS_CONSOLE_HOST="console.test",
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SlotTierPageTests(SlotTierBase):
    def setUp(self):
        super().setUp()
        InstallSetup.objects.create(token_hash="x" * 64, completed_at=timezone.now())

    def client_for(self, role):
        c = Client()
        c.force_login(self.operator(role))
        return c

    def post(self, c, path, data=None, **kw):
        return c.post(path, data or {}, HTTP_HOST="acme.test", **kw)

    def test_the_tier_form_creates_a_slot_backed_tier(self):
        c = self.client_for(Role.ADMIN)
        r = self.post(c, "/admin/tiers/new/", {
            "key": "gold", "name": "Gold", "rank": 3, "uses_slot": "on"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Tier.all_tenants.get(tenant=self.tenant, key="gold").uses_slot)

    def test_the_tier_edit_form_shows_and_keeps_the_flag(self):
        c = self.client_for(Role.ADMIN)
        page = c.get("/admin/tiers/featured/", HTTP_HOST="acme.test")
        self.assertContains(page, 'name="uses_slot"')
        self.assertContains(page, "checked")

    def test_the_grant_form_offers_slot_backed_tiers_and_comps_through(self):
        pool = self.make_pool(capacity=2)
        c = self.client_for(Role.MANAGER)
        page = c.get("/admin/entitlements/", HTTP_HOST="acme.test")
        self.assertContains(page, "Featured")
        r = self.post(c, "/admin/entitlements/grant/", {
            "listing": self.listing.public_id, "tier": "featured", "reason": "partner"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.sellable(pool), 1)

    def test_a_full_pool_shows_a_message(self):
        self.make_pool(capacity=1, locked=1)
        c = self.client_for(Role.MANAGER)
        r = self.post(c, "/admin/entitlements/grant/", {
            "listing": self.listing.public_id, "tier": "featured", "reason": "partner"},
            follow=True)
        self.assertContains(r, "No slot is available")
        self.assertFalse(Entitlement.all_tenants.exists())
