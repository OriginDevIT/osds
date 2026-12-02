"""Unsold slot fill (spec §6.6).

A featured placement that is not sold is never shown empty. In order:

1. **Locked** -- a locked, held or occupied unit is not filled. Only a unit in
   state ``available`` is unsold.
2. **Default featured** -- the pool's ``default_listing``, always the same one.
3. **Rotation** -- a random draw per call from the published listings in the
   pool's scope.

This module only reads. It writes no rows and emits no events.
"""

from __future__ import annotations

import random
from collections.abc import Iterable

from billing.models import Slot, SlotPool
from directory.models import Category, Listing

Scope = SlotPool.Scope
State = Slot.State


def _unsold_units(pool: SlotPool) -> int:
    return Slot.all_tenants.filter(
        tenant_id=pool.tenant_id, pool=pool, state=State.AVAILABLE
    ).count()


def _placed_listing_ids(pool: SlotPool) -> set[int]:
    """Listings already holding or occupying a unit of ``pool``."""
    return set(
        Slot.all_tenants.filter(
            tenant_id=pool.tenant_id, pool=pool,
            state__in=(State.HELD, State.OCCUPIED, State.RELEASING),
            listing__isnull=False,
        ).values_list("listing_id", flat=True)
    )


def _eligible_ids(pool: SlotPool, exclude: set[int]) -> list[int]:
    """Published listings in ``pool``'s scope, minus ``exclude``."""
    qs = Listing.all_tenants.filter(
        tenant_id=pool.tenant_id, visibility=Listing.Visibility.PUBLISHED
    )
    if pool.scope_type in (Scope.CATEGORY, Scope.CATEGORY_LOCATION):
        qs = qs.filter(categories=pool.category_id)
    if pool.scope_type in (Scope.LOCATION, Scope.CATEGORY_LOCATION):
        qs = qs.filter(locality=pool.locality)
    return list(qs.exclude(pk__in=exclude).order_by("pk").values_list("pk", flat=True))


def fill_pool(pool: SlotPool, *, rng: random.Random | None = None) -> list[Listing]:
    """The listings to show in ``pool``'s unsold units. Empty when nothing is
    unsold. The default, when it is published and not already placed, is shown
    once; otherwise each unsold unit takes a distinct listing at random.
    ``rng`` is injected so a test is deterministic; production draws fresh."""
    unsold = _unsold_units(pool)
    if unsold == 0:
        return []
    rng = rng or random.SystemRandom()
    placed = _placed_listing_ids(pool)
    published = Listing.all_tenants.filter(
        tenant_id=pool.tenant_id, visibility=Listing.Visibility.PUBLISHED
    )
    if pool.default_listing_id and pool.default_listing_id not in placed:
        default = published.filter(pk=pool.default_listing_id).first()
        if default is not None:
            return [default]
    ids = _eligible_ids(pool, placed)
    picked = rng.sample(ids, min(unsold, len(ids)))
    by_id = published.in_bulk(picked)
    return [by_id[pk] for pk in picked]


def _pool_applies(pool: SlotPool, category: Category | None, locality: str | None) -> bool:
    if pool.scope_type == Scope.GLOBAL:
        return True
    if pool.scope_type == Scope.CATEGORY:
        return category is not None and pool.category_id == category.pk
    if pool.scope_type == Scope.LOCATION:
        return bool(locality) and pool.locality == locality
    return (
        category is not None and pool.category_id == category.pk
        and bool(locality) and pool.locality == locality
    )


def pools_for_page(tenant, *, category: Category | None = None,
                   locality: str | None = None) -> Iterable[SlotPool]:
    for pool in (
        SlotPool.all_tenants.filter(tenant_id=tenant.pk)
        .order_by("pk")
    ):
        if _pool_applies(pool, category, locality):
            yield pool


def featured_fill(tenant, *, category: Category | None = None, locality: str | None = None,
                  rng: random.Random | None = None) -> list[Listing]:
    """Everything the featured area of a page shows for unsold units: each
    applicable pool's fill, a listing at most once."""
    shown: list[Listing] = []
    seen: set[int] = set()
    for pool in pools_for_page(tenant, category=category, locality=locality):
        for listing in fill_pool(pool, rng=rng):
            if listing.pk not in seen:
                seen.add(listing.pk)
                shown.append(listing)
    return shown
