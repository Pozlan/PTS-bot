"""/resetall: balances back to the starting amount, owned gifts back to the shop."""
import pytest
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.config import ECONOMY
from app.database.models import Base, Gift, GiftListing, Challenge, Transaction, PlayerState, GiftEvent
from app.services.economy import get_or_create_user, get_or_create_group, get_or_create_state, adjust_balance
from app.services.maintenance import plan_full_reset, run_full_reset, plan_ledger_fix, MaintenanceError
from app.utils.time import utcnow


@pytest.fixture
async def session_maker():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _setup(session):
    await get_or_create_group(session, 1, "g")
    states = []
    for uid in (1, 2):
        await get_or_create_user(session, uid, f"P{uid}", None)
        states.append(await get_or_create_state(session, uid, 1))
    await adjust_balance(session, states[0], 5_000_000, "farm", group_id=1)
    await adjust_balance(session, states[1], -50_000, "game", ref="house", group_id=1)
    states[0].reserved = 1000
    g_low = Gift(category="Cars", tier="low", emoji_id="1", price=10_000_000, owner_user_id=1, purchased_at=utcnow())
    g_stock = Gift(category="Cars", tier="low", emoji_id="2", price=10_000_000)
    g_badge = Gift(category="streak", tier=None, emoji_id="3", price=0, owner_user_id=2, soulbound=True)
    session.add_all([g_low, g_stock, g_badge])
    await session.flush()
    states[0].equipped_gift_id = g_low.id
    states[1].equipped_gift_id = g_badge.id
    session.add(GiftListing(token="t1", gift_id=g_low.id, seller_id=1, price=15_000_000, status="active",
                            expires_at=utcnow()))
    session.add(Challenge(group_id=1, game="coin", creator_id=1, wager=1000, status="pending", expires_at=utcnow()))
    await session.flush()
    return g_low, g_stock, g_badge


@pytest.mark.asyncio
async def test_reset_balances_gifts_and_ledger(session_maker):
    async with session_maker() as session:
        g_low, g_stock, g_badge = await _setup(session)
        await session.commit()
    async with session_maker() as session:
        plan = await plan_full_reset(session)
        assert plan.n_gifts == 1 and plan.n_listings == 1 and plan.n_challenges == 1
        assert plan.n_badges_kept == 1 and plan.n_equipped == 1
        await run_full_reset(session, plan.token)
        await session.commit()
    async with session_maker() as session:
        for st in (await session.execute(select(PlayerState))).scalars():
            assert st.balance == ECONOMY.STARTING_BALANCE and st.reserved == 0
        low = await session.get(Gift, g_low.id)
        assert low.owner_user_id is None and low.purchased_at is None and low.price == 10_000_000
        badge = await session.get(Gift, g_badge.id)
        assert badge.owner_user_id == 2                       # streak badge stays
        p1 = (await session.execute(select(PlayerState).where(PlayerState.user_id == 1))).scalar_one()
        p2 = (await session.execute(select(PlayerState).where(PlayerState.user_id == 2))).scalar_one()
        assert p1.equipped_gift_id is None and p2.equipped_gift_id == g_badge.id
        assert (await session.execute(select(GiftListing.status))).scalar_one() == "cancelled"
        assert (await session.execute(select(Challenge.status))).scalar_one() == "cancelled"
        assert (await session.execute(select(func.count(GiftEvent.id)).where(GiftEvent.kind == "reset"))).scalar() == 1
        # ledger still adds up to every wallet
        assert (await plan_ledger_fix(session)).rows == []


@pytest.mark.asyncio
async def test_reset_rejects_stale_token_and_changes_nothing(session_maker):
    async with session_maker() as session:
        await _setup(session)
        await session.commit()
    async with session_maker() as session:
        with pytest.raises(MaintenanceError):
            await run_full_reset(session, "deadbeef")
        await session.rollback()
    async with session_maker() as session:
        p1 = (await session.execute(select(PlayerState).where(PlayerState.user_id == 1))).scalar_one()
        assert p1.balance == ECONOMY.STARTING_BALANCE + 5_000_000


@pytest.mark.asyncio
async def test_second_run_with_old_token_does_nothing(session_maker):
    async with session_maker() as session:
        await _setup(session)
        await session.commit()
    async with session_maker() as session:
        plan = await plan_full_reset(session)
        await run_full_reset(session, plan.token)
        await session.commit()
    async with session_maker() as session:
        with pytest.raises(MaintenanceError):
            await run_full_reset(session, plan.token)
