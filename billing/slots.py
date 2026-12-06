"""Slot pools and capacity (spec §6.6).

A pool owns one ``Slot`` row per unit of capacity. Sellable capacity is
``capacity - locked - occupied``. A buyer takes an available row with
``SELECT ... FOR UPDATE SKIP LOCKED`` -- the row is the lock, so over-selling is
impossible by construction. Pool writes are operator commands: one
``settings.update`` row each, and ``slot.capacity_changed`` through the outbox
when capacity changes.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from audit import events
from audit.command_log import settings_command
from audit.outbox import emit
from audit.mail import enqueue
from billing import machine
from billing.models import Entitlement, Slot, SlotPool, SlotWaitlistEntry, Tier
from directory.models import Category, DirectoryUser, Listing

HOLD_TTL = timedelta(minutes=15)  # spec §6.6: holds expire after 15 minutes
TERM_DAYS = (30, 60, 90, 365)  # spec §6.6: the lengths a pool may sell
HOLD_RELEASE_REASONS = ("expired", "abandoned", "payment_failed")
WAITLIST_CLEAR_REASONS = ("renewed", "sold")

Scope = SlotPool.Scope
State = Slot.State

_IN_USE = (State.HELD, State.OCCUPIED, State.RELEASING)


class PoolError(ValueError):
    """A pool value core refuses. Nothing is written."""


def pool_value(pool: SlotPool) -> dict:
    return {
        "scope_type": pool.scope_type,
        "category": pool.category.public_id if pool.category_id else None,
        "locality": pool.locality,
        "tier": pool.tier.key,
        "capacity": pool.capacity,
        "locked": pool.locked,
        "default_listing_id": pool.default_listing.public_id if pool.default_listing_id else None,
        "billing_mode": pool.billing_mode,
        "term_days": pool.term_days,
        "trial_enabled": pool.trial_enabled,
    }


def sellable(pool: SlotPool) -> int:
    """``capacity - locked - occupied`` (spec §6.6)."""
    occupied = Slot.all_tenants.filter(tenant_id=pool.tenant_id, pool=pool, state=State.OCCUPIED).count()
    return max(pool.capacity - pool.locked - occupied, 0)


def lock_available_slot(pool: SlotPool) -> Slot | None:
    """Take one available row of ``pool`` under a row lock, or ``None`` when every
    available row is already taken by a concurrent transaction. The lock lasts
    until the caller's transaction ends, so this must run inside one."""
    if not transaction.get_connection().in_atomic_block:
        raise PoolError("A slot is allocated inside a transaction.")
    return (
        Slot.all_tenants.select_for_update(skip_locked=True)
        .filter(tenant_id=pool.tenant_id, pool=pool, state=State.AVAILABLE)
        .order_by("id")
        .first()
    )


def _validate_scope(tenant, scope_type, category, locality) -> None:
    if scope_type not in Scope.values:
        raise PoolError("Choose a scope: category, location, category and location, or global.")
    wants_category = scope_type in (Scope.CATEGORY, Scope.CATEGORY_LOCATION)
    wants_locality = scope_type in (Scope.LOCATION, Scope.CATEGORY_LOCATION)
    if wants_category and category is None:
        raise PoolError("This scope needs a category.")
    if not wants_category and category is not None:
        raise PoolError("This scope does not take a category.")
    if wants_locality and not locality:
        raise PoolError("This scope needs a location.")
    if not wants_locality and locality:
        raise PoolError("This scope does not take a location.")
    if category is not None and category.tenant_id != tenant.pk:
        raise PoolError("That category does not belong to this directory.")


def _validate_numbers(capacity, locked) -> None:
    if capacity is None or capacity < 0 or locked is None or locked < 0:
        raise PoolError("Capacity and locked are zero or more.")
    if locked > capacity:
        raise PoolError("Locked cannot exceed capacity.")


def _validate_terms(billing_mode, term_days) -> None:
    if billing_mode not in SlotPool.BillingMode.values:
        raise PoolError("Choose how the slot is sold: a fixed term or recurring.")
    if term_days is not None and term_days not in TERM_DAYS:
        raise PoolError("A term is 30, 60, 90 or 365 days.")
    if billing_mode == SlotPool.BillingMode.TERM and term_days is None:
        raise PoolError("A fixed-term pool needs a term length.")


def _check_listing(tenant, listing) -> None:
    if listing is not None and listing.tenant_id != tenant.pk:
        raise PoolError("That listing does not belong to this directory.")


def _emit_capacity(pool: SlotPool, *, actor, before: int, after: int) -> None:
    emit(
        events.SLOT_CAPACITY_CHANGED,
        subject=pool.public_id,
        tenant=pool.tenant,
        actor={"type": "admin", "id": actor.public_id},
        data={
            "pool_id": pool.public_id, "from": before, "to": after,
            "changed_by": actor.public_id,
        },
    )


def create_pool(tenant, *, scope_type, tier: Tier, capacity: int, locked: int = 0,
                category: Category | None = None, locality: str = "",
                default_listing: Listing | None = None,
                billing_mode: str = SlotPool.BillingMode.RECURRING,
                term_days: int | None = None, trial_enabled: bool = False, actor) -> SlotPool:
    with settings_command(tenant, actor, page="slots", op="add", refused=(PoolError,)) as cmd:
        pool = _create_pool(
            tenant, scope_type=scope_type, tier=tier, capacity=capacity, locked=locked,
            category=category, locality=(locality or "").strip(),
            default_listing=default_listing, billing_mode=billing_mode,
            term_days=term_days, trial_enabled=trial_enabled, actor=actor,
        )
        cmd.named(*pool_value(pool))
    return pool


@transaction.atomic
def _create_pool(tenant, *, scope_type, tier, capacity, locked, category, locality,
                 default_listing, billing_mode, term_days, trial_enabled, actor) -> SlotPool:
    _validate_scope(tenant, scope_type, category, locality)
    _validate_numbers(capacity, locked)
    _validate_terms(billing_mode, term_days)
    _check_listing(tenant, default_listing)
    if tier.tenant_id != tenant.pk:
        raise PoolError("That tier does not belong to this directory.")
    try:
        with transaction.atomic():
            pool = SlotPool.objects.create(
                tenant=tenant, scope_type=scope_type, category=category, locality=locality,
                tier=tier, capacity=capacity, locked=locked, default_listing=default_listing,
                billing_mode=billing_mode, term_days=term_days, trial_enabled=bool(trial_enabled),
            )
    except IntegrityError as exc:
        raise PoolError("A pool for that scope and tier already exists.") from exc
    Slot.objects.bulk_create(
        [Slot(tenant=tenant, pool=pool, state=State.LOCKED) for _ in range(locked)]
        + [Slot(tenant=tenant, pool=pool, state=State.AVAILABLE) for _ in range(capacity - locked)]
    )
    _emit_capacity(pool, actor=actor, before=0, after=capacity)
    return pool


_CHANGEABLE = (
    "capacity", "locked", "default_listing", "billing_mode", "term_days", "trial_enabled",
)


def update_pool(pool: SlotPool, *, actor, **changes) -> SlotPool:
    """Change capacity, locked count, default listing or the term settings. Scope
    and tier are the pool's identity and cannot change. New terms apply to later
    purchases; units already occupied keep the term they were sold on."""
    with settings_command(pool.tenant, actor, page="slots", refused=(PoolError,)) as cmd:
        before = pool_value(pool)
        _update_pool(pool, actor=actor, **changes)
        cmd.changed(before, pool_value(pool))
    return pool


@transaction.atomic
def _update_pool(pool: SlotPool, *, actor, **changes) -> SlotPool:
    unknown = set(changes) - set(_CHANGEABLE)
    if unknown:
        raise PoolError(f"Unknown or fixed field(s): {', '.join(sorted(unknown))}")
    # Lock the pool so two edits serialise, then work from the stored values.
    locked_pool = SlotPool.objects.select_for_update().get(pk=pool.pk)
    old_capacity, old_locked = locked_pool.capacity, locked_pool.locked
    capacity = changes.get("capacity", old_capacity)
    locked = changes.get("locked", old_locked)
    listing = changes.get("default_listing", locked_pool.default_listing)
    billing_mode = changes.get("billing_mode", locked_pool.billing_mode)
    term_days = changes.get("term_days", locked_pool.term_days)
    _validate_numbers(capacity, locked)
    _validate_terms(billing_mode, term_days)
    _check_listing(pool.tenant, listing)

    rows = Slot.objects.select_for_update().filter(pool=locked_pool)
    in_use = rows.filter(state__in=_IN_USE).count()
    if capacity < in_use + locked:
        raise PoolError(
            "Capacity cannot drop below the slots that are locked or in use "
            f"({in_use + locked})."
        )

    # Rows are the capacity: reshape them to (locked, in-use, available).
    locked_rows = list(rows.filter(state=State.LOCKED).order_by("id").values_list("pk", flat=True))
    available = list(rows.filter(state=State.AVAILABLE).order_by("id").values_list("pk", flat=True))
    if locked > len(locked_rows):
        take = available[: locked - len(locked_rows)]
        Slot.objects.filter(pk__in=take).update(state=State.LOCKED)
        available = available[len(take):]
    elif locked < len(locked_rows):
        free = locked_rows[locked:]
        Slot.objects.filter(pk__in=free).update(state=State.AVAILABLE)
        available = available + free
    want_available = capacity - locked - in_use
    if want_available > len(available):
        Slot.objects.bulk_create(
            [Slot(tenant=pool.tenant, pool=locked_pool, state=State.AVAILABLE)
             for _ in range(want_available - len(available))]
        )
    elif want_available < len(available):
        Slot.objects.filter(pk__in=available[want_available:]).delete()

    trial_enabled = bool(changes.get("trial_enabled", locked_pool.trial_enabled))
    locked_pool.capacity, locked_pool.locked, locked_pool.default_listing = capacity, locked, listing
    locked_pool.billing_mode, locked_pool.term_days = billing_mode, term_days
    locked_pool.trial_enabled = trial_enabled
    locked_pool.save()
    pool.capacity, pool.locked, pool.default_listing = capacity, locked, listing
    pool.billing_mode, pool.term_days, pool.trial_enabled = billing_mode, term_days, trial_enabled
    pool.updated_at = locked_pool.updated_at
    if capacity != old_capacity:
        _emit_capacity(pool, actor=actor, before=old_capacity, after=capacity)
    return pool


def delete_pool(pool: SlotPool, *, actor) -> None:
    """Refused while any slot is held, occupied or releasing."""
    with settings_command(pool.tenant, actor, page="slots", op="remove", refused=(PoolError,)):
        _delete_pool(pool, actor=actor)


@transaction.atomic
def _delete_pool(pool: SlotPool, *, actor) -> None:
    locked_pool = SlotPool.objects.select_for_update().get(pk=pool.pk)
    if Slot.objects.select_for_update().filter(pool=locked_pool, state__in=_IN_USE).exists():
        raise PoolError("Slots in this pool are held or occupied; it cannot be deleted.")
    capacity = locked_pool.capacity
    _emit_capacity(pool, actor=actor, before=capacity, after=0)
    locked_pool.delete()


# --- comps --------------------------------------------------------------------


class NoPool(PoolError):
    """No pool of the tier covers the listing."""


class SlotsFull(PoolError):
    """Every covering pool has no sellable unit left."""


# Most specific scope first: a comp draws on the narrowest pool with room.
_SPECIFICITY = {
    Scope.CATEGORY_LOCATION: 0, Scope.CATEGORY: 1, Scope.LOCATION: 2, Scope.GLOBAL: 3,
}


def pools_covering(tenant, tier: Tier, listing: Listing) -> list[SlotPool]:
    """Pools of ``tier`` whose scope contains ``listing``, most specific first."""
    category_ids = set(listing.categories.values_list("pk", flat=True))
    locality = listing.locality
    found = []
    for pool in SlotPool.objects.filter(tenant=tenant, tier=tier):
        wants_category = pool.scope_type in (Scope.CATEGORY, Scope.CATEGORY_LOCATION)
        wants_locality = pool.scope_type in (Scope.LOCATION, Scope.CATEGORY_LOCATION)
        if wants_category and pool.category_id not in category_ids:
            continue
        if wants_locality and (not locality or pool.locality != locality):
            continue
        found.append(pool)
    return sorted(found, key=lambda p: (_SPECIFICITY[p.scope_type], p.pk))


def occupy_for_comp(tenant, listing: Listing, tier: Tier) -> Slot:
    """Consume one unit of sellable capacity for a comped ``listing``. Runs inside
    the caller's transaction; raises ``NoPool`` or ``SlotsFull`` and writes
    nothing. A comp has no term, so ``slot.occupied`` carries a null
    ``term_days`` and the comp's end is the release."""
    pools = pools_covering(tenant, tier, listing)
    if not pools:
        raise NoPool("No slot pool covers this listing for that tier.")
    for pool in pools:
        slot = lock_available_slot(pool)
        if slot is None:
            continue
        slot.state, slot.listing = State.OCCUPIED, listing
        slot.save(update_fields=["state", "listing"])
        emit(
            events.SLOT_OCCUPIED,
            subject=slot.public_id,
            tenant=tenant,
            actor={"type": "system", "id": "billing"},
            data={
                "pool_id": pool.public_id, "listing_id": listing.public_id,
                "term_days": None, "ends_at": None,
            },
        )
        return slot
    raise SlotsFull("No slot is available in any pool covering this listing.")


def release_listing(tenant, listing: Listing, *, reason: str) -> int:
    """Return every unit ``listing`` occupies to its pool, and end any hold it
    has. Runs inside the caller's transaction; returns how many were freed."""
    rows = list(
        Slot.all_tenants.select_for_update()
        .select_related("pool")
        .filter(tenant_id=tenant.pk, listing=listing, state__in=(State.OCCUPIED, State.HELD))
    )
    for slot in rows:
        if slot.state == State.HELD:
            _free_hold(slot, tenant, reason="abandoned")
            continue
        slot.state, slot.listing = State.AVAILABLE, None
        slot.save(update_fields=["state", "listing"])
        emit(
            events.SLOT_RELEASED,
            subject=slot.public_id,
            tenant=tenant,
            actor=_SYSTEM,
            data={
                "pool_id": slot.pool.public_id, "previous_listing_id": listing.public_id,
                "reason": reason,
            },
        )
    return len(rows)


# --- holds --------------------------------------------------------------------

_SYSTEM = {"type": "system", "id": "billing"}


def _free_hold(slot: Slot, tenant, *, reason: str) -> None:
    slot.state, slot.listing, slot.hold_expires_at = State.AVAILABLE, None, None
    slot.save(update_fields=["state", "listing", "hold_expires_at"])
    emit(
        events.SLOT_HOLD_RELEASED,
        subject=slot.public_id,
        tenant=tenant,
        actor=_SYSTEM,
        data={"reason": reason},
    )


def hold_slot(tenant, listing: Listing, tier: Tier, *, now: datetime | None = None) -> Slot:
    """Take an atomic hold on one unit for ``listing`` as checkout starts.

    The first buyer to reach the last unit gets it; the next is refused at once
    with ``SlotsFull`` rather than after payment. A listing that already has a
    live hold gets the same row back (no second event); one that already
    occupies a unit is refused. Raises ``NoPool`` or ``SlotsFull`` and writes
    nothing.
    """
    now = now or timezone.now()
    with transaction.atomic():
        mine = list(
            Slot.all_tenants.select_for_update()
            .select_related("pool")
            .filter(tenant_id=tenant.pk, listing=listing, pool__tier=tier,
                    state__in=(State.HELD, State.OCCUPIED))
        )
        for slot in mine:
            if slot.state == State.OCCUPIED:
                raise PoolError("This listing already occupies a slot.")
        if mine:
            return mine[0]
        pools = pools_covering(tenant, tier, listing)
        if not pools:
            raise NoPool("No slot pool covers this listing for that tier.")
        for pool in pools:
            slot = lock_available_slot(pool)
            if slot is None:
                continue
            slot.state, slot.listing = State.HELD, listing
            slot.hold_expires_at = now + HOLD_TTL
            slot.save(update_fields=["state", "listing", "hold_expires_at"])
            emit(
                events.SLOT_HELD,
                subject=slot.public_id,
                tenant=tenant,
                actor=_SYSTEM,
                data={
                    "pool_id": pool.public_id, "listing_id": listing.public_id,
                    "expires_at": slot.hold_expires_at.isoformat(),
                },
            )
            return slot
        raise SlotsFull("No slot is available in any pool covering this listing.")


def release_hold(tenant, listing: Listing, *, reason: str) -> int:
    """End ``listing``'s hold: the checkout was ``abandoned`` or the payment
    failed. Returns how many holds were ended (0 when there was none)."""
    if reason not in HOLD_RELEASE_REASONS:
        raise PoolError(f"Unknown hold release reason {reason!r}.")
    with transaction.atomic():
        rows = list(
            Slot.all_tenants.select_for_update()
            .filter(tenant_id=tenant.pk, listing=listing, state=State.HELD)
        )
        for slot in rows:
            _free_hold(slot, tenant, reason=reason)
    return len(rows)


def expire_holds(tenant, *, now: datetime, limit: int = 200) -> int:
    """Free ``tenant``'s holds whose TTL has passed. A row whose payment landed
    in the meantime is no longer held and is skipped."""
    with transaction.atomic():
        rows = list(
            Slot.all_tenants.select_for_update(skip_locked=True)
            .filter(tenant_id=tenant.pk, state=State.HELD, hold_expires_at__lte=now)
            .order_by("id")[:limit]
        )
        for slot in rows:
            _free_hold(slot, tenant, reason="expired")
    return len(rows)


class TrialsOff(PoolError):
    """A trial asked for a unit of a pool that does not offer trials."""


def term_end(pool: SlotPool, start: datetime) -> datetime:
    """When a fixed-term sale of ``pool`` starting at ``start`` ends."""
    return start + timedelta(days=pool.term_days)


def occupied_pool(tenant, listing: Listing) -> SlotPool | None:
    """The pool whose unit ``listing`` currently occupies, if any."""
    slot = (
        Slot.all_tenants.select_related("pool")
        .filter(tenant_id=tenant.pk, listing=listing, state=State.OCCUPIED)
        .first()
    )
    return slot.pool if slot else None


def occupy_held(tenant, listing: Listing, *, term_days: int | None, ends_at: datetime | None,
                now: datetime | None = None, trial: bool = False) -> Slot:
    """Payment succeeded: turn ``listing``'s hold into an occupation. A hold
    whose TTL lapsed but was not yet reaped still converts -- the money is
    taken. If it was already reaped, a free unit is taken instead; with none
    left ``SlotsFull`` is raised and nothing is written. Runs inside the
    caller's transaction.

    The pool decides the term: a fixed-term pool occupies for its own length
    from ``now``, a recurring pool records its length against the caller's end.
    A trial occupies until ``ends_at`` (the trial's end) with no term, and is
    refused with ``TrialsOff`` when the pool does not offer trials."""
    if not transaction.get_connection().in_atomic_block:
        raise PoolError("A slot is occupied inside a transaction.")
    slot = (
        Slot.all_tenants.select_for_update().select_related("pool")
        .filter(tenant_id=tenant.pk, listing=listing, state=State.HELD)
        .first()
    )
    if slot is None:
        slot = _lock_any_available(tenant, listing)
    pool = slot.pool
    if trial:
        if not pool.trial_enabled:
            raise TrialsOff("This slot pool does not offer trials.")
        term_days = None
    elif pool.billing_mode == SlotPool.BillingMode.TERM:
        term_days, ends_at = pool.term_days, term_end(pool, now or timezone.now())
    elif pool.term_days:
        term_days = pool.term_days
    slot.state, slot.listing, slot.hold_expires_at = State.OCCUPIED, listing, None
    slot.save(update_fields=["state", "listing", "hold_expires_at"])
    emit(
        events.SLOT_OCCUPIED,
        subject=slot.public_id,
        tenant=tenant,
        actor=_SYSTEM,
        data={
            "pool_id": slot.pool.public_id, "listing_id": listing.public_id,
            "term_days": term_days,
            "ends_at": ends_at.isoformat() if ends_at else None,
        },
    )
    _after_sale(tenant, pool, listing, now=now or timezone.now())
    return slot


def _lock_any_available(tenant, listing: Listing) -> Slot:
    for tier in Tier.all_tenants.filter(tenant_id=tenant.pk, uses_slot=True):
        for pool in pools_covering(tenant, tier, listing):
            slot = lock_available_slot(pool)
            if slot is not None:
                slot.pool = pool
                return slot
    raise SlotsFull("No slot is available in any pool covering this listing.")


# --- waitlist -----------------------------------------------------------------
#
# Membership reserves nothing and orders nothing. A member is told once, ten
# days out, that a unit *may* free up; the hold on the unit still decides who
# gets it. The list is cleared when the incumbent renews or the unit is sold.

WAITLIST_KIND = "slot.waitlist_notified"


def scope_label(tenant, pool: SlotPool) -> str:
    """The scope as a reader names it, for the waitlist notice."""
    place = pool.locality
    category = pool.category.name if pool.category_id else ""
    if category and place:
        return f"{category} in {place}"
    return category or place or tenant.name


def _expiring_end(tenant, pool: SlotPool, now: datetime) -> datetime | None:
    """The earliest end among the pool's occupying term entitlements that falls
    inside the renewal window: when a unit *may* come free."""
    occupants = Slot.all_tenants.filter(
        tenant_id=tenant.pk, pool=pool, state=State.OCCUPIED, listing__isnull=False
    ).values("listing_id")
    return (
        Entitlement.all_tenants.filter(
            tenant_id=tenant.pk,
            listing_id__in=occupants,
            status=Entitlement.Status.ACTIVE,
            billing_mode=Entitlement.BillingMode.TERM,
            current_period_end__gt=now,
            current_period_end__lte=now + machine.RENEWAL_NOTICE,
        )
        .order_by("current_period_end")
        .values_list("current_period_end", flat=True)
        .first()
    )


def join_waitlist(tenant, pool: SlotPool, listing: Listing, *, user: DirectoryUser,
                  now: datetime | None = None) -> SlotWaitlistEntry:
    """Queue ``listing`` for a unit of ``pool``. Joining again returns the
    existing entry with no second event. A listing that already holds or occupies
    a unit of the pool has nothing to wait for and is refused."""
    now = now or timezone.now()
    if pool.tenant_id != tenant.pk or listing.tenant_id != tenant.pk or user.tenant_id != tenant.pk:
        raise PoolError("The pool, listing and user must belong to one tenant.")
    with transaction.atomic():
        if Slot.all_tenants.filter(
            tenant_id=tenant.pk, pool=pool, listing=listing, state__in=(State.HELD, State.OCCUPIED)
        ).exists():
            raise PoolError("This listing already has a unit of this pool.")
        existing = SlotWaitlistEntry.all_tenants.filter(
            tenant_id=tenant.pk, pool=pool, listing=listing, cleared_at__isnull=True
        ).first()
        if existing is not None:
            return existing
        entry = SlotWaitlistEntry.all_tenants.create(
            tenant=tenant, pool=pool, listing=listing, user=user, created_at=now
        )
        emit(
            events.SLOT_WAITLIST_JOINED,
            subject=entry.public_id,
            tenant=tenant,
            actor=_SYSTEM,
            data={
                "pool_id": pool.public_id, "user_id": user.public_id,
                "listing_id": listing.public_id,
            },
        )
    return entry


def notify_waitlist(tenant, pool: SlotPool, *, now: datetime) -> int:
    """T-10: tell each member not yet told that a unit of ``pool`` may become
    available on the end of the soonest-ending term. Returns how many were told;
    nothing is written when no term is ending or everyone was already told."""
    end = _expiring_end(tenant, pool, now)
    if end is None:
        return 0
    with transaction.atomic():
        entries = list(
            SlotWaitlistEntry.all_tenants.select_for_update()
            .select_related("user")
            .filter(tenant_id=tenant.pk, pool=pool, cleared_at__isnull=True, notified_at__isnull=True)
            .order_by("id")
        )
        if not entries:
            return 0
        scope = scope_label(tenant, pool)
        for entry in entries:
            entry.notified_at, entry.expected_available_at = now, end
            entry.save(update_fields=["notified_at", "expected_available_at"])
            enqueue(
                tenant=tenant, kind=WAITLIST_KIND, to_address=entry.user.email,
                subject=f"A {pool.tier.name} slot in {scope} may become available",
                body_text=(
                    f"A {pool.tier.name} slot in {scope} may become available on "
                    f"{end:%Y-%m-%d} UTC.\n\nThe current holder may renew, in which "
                    f"case it will not. No slot is reserved for anyone on the waitlist: "
                    f"if it does become available, the first completed checkout wins."
                ),
                expires_at=end,
            )
        emit(
            events.SLOT_WAITLIST_NOTIFIED,
            subject=pool.public_id,
            tenant=tenant,
            actor=_SYSTEM,
            data={
                "pool_id": pool.public_id, "recipient_count": len(entries),
                "expected_available_at": end.isoformat(),
            },
        )
    return len(entries)


def clear_waitlist(tenant, pool: SlotPool, *, reason: str, now: datetime,
                   buyer: Listing | None = None) -> int:
    """End the notified members' wait: the incumbent ``renewed`` or the unit was
    ``sold``. Members never told anything stay queued. ``buyer``'s own entry, if
    it has one, ends silently. Emits one ``slot.waitlist_cleared`` when anyone
    who was told is cleared; returns how many entries ended."""
    if reason not in WAITLIST_CLEAR_REASONS:
        raise PoolError(f"Unknown waitlist clear reason {reason!r}.")
    with transaction.atomic():
        active = SlotWaitlistEntry.all_tenants.select_for_update().filter(
            tenant_id=tenant.pk, pool=pool, cleared_at__isnull=True
        )
        rows = [e for e in active if e.notified_at is not None
                or (buyer is not None and e.listing_id == buyer.pk)]
        told = sum(1 for e in rows if e.notified_at is not None)
        for entry in rows:
            entry.cleared_at = now
            entry.save(update_fields=["cleared_at"])
        if told:
            emit(
                events.SLOT_WAITLIST_CLEARED,
                subject=pool.public_id,
                tenant=tenant,
                actor=_SYSTEM,
                data={"pool_id": pool.public_id, "reason": reason},
            )
    return len(rows)


def after_renewal(tenant, pool: SlotPool, *, now: datetime) -> None:
    """A payment landed on an occupant of ``pool``: if no unit is still due to
    end inside the window, the notified members were told something no longer
    true."""
    if _expiring_end(tenant, pool, now) is None:
        clear_waitlist(tenant, pool, reason="renewed", now=now)


def _after_sale(tenant, pool: SlotPool, listing: Listing, *, now: datetime) -> None:
    """A unit of ``pool`` was taken. With none left to sell the notified members
    lost the race."""
    if not Slot.all_tenants.filter(
        tenant_id=tenant.pk, pool=pool, state__in=(State.AVAILABLE, State.HELD)
    ).exists():
        clear_waitlist(tenant, pool, reason="sold", now=now, buyer=listing)
