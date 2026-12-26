from __future__ import annotations

import asyncio
import datetime
import json
import logging
import random
import secrets
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from string import ascii_letters
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    ClassVar,
    Generator,
    Iterable,
    Literal,
    NamedTuple,
    Protocol,
    overload,
    TYPE_CHECKING,
)

import asyncpg
import discord.utils
from discord.ext.commands import BadArgument
from discord.utils import cached_property, format_dt

from app.data.abilities import Ability, Abilities
from app.data.digging import Backpack, Backpacks, Biome, Biomes, DrillSkin, DrillSkins
from app.data.items import CropMetadata, Item, Items, Price, Reward, LEVEL_REWARDS
from app.data.jobs import Job, Jobs
from app.data.pets import Pet, Pets
from app.data.quests import (
    QUEST_PASS_CURVE,
    QUEST_PASS_REWARDS,
    Quest,
    QuestCategory,
    QuestTemplate,
    QuestTemplates,
    QuestSlot,
)
from app.data.skills import Skill, Skills
from app.database.migrations import Migrator
from app.features.digging import DiggingState, RawDiggingState
from app.util.common import (
    CubicCurve,
    ExponentialCurve,
    PolynomialCurve,
    expansion_list,
    get_by_key,
    image_url_from_emoji,
    next_utc_midnight,
    next_weekday_utc_midnight,
    pick,
    progress_bar,
)
from app.util.views import StaticCommandButton
from config import Colors, DatabaseConfig, Emojis, multiplier_guilds

if TYPE_CHECKING:
    from typing import Self

    from app.core import Bot, Command, Context

__all__ = (
    'Database',
    'Migrator',
    'OpenBet',
)

log = logging.getLogger(__name__)


class InsufficientFunds(BadArgument):
    """Raised when an operation would take more coins or orbs than the user has."""

    def __init__(self) -> None:
        super().__init__('There aren\'t enough coins or orbs left to do that anymore.')


class InsufficientItems(BadArgument):
    """Raised when an operation would take more items than the user has."""

    def __init__(self, item: Item | str) -> None:
        if isinstance(item, str):
            item = get_by_key(Items, item)
        super().__init__(f'There aren\'t enough {item.get_display_name(bold=True, plural=True)} left to do that anymore.')


class _Database:
    _internal_pool: asyncpg.Pool

    # Waiting forever for a connection or a query would eventually leave none for anyone else, freezing the entire bot
    ACQUIRE_TIMEOUT: ClassVar[float] = 30
    COMMAND_TIMEOUT: ClassVar[float] = 60

    def __init__(self, *, loop: asyncio.AbstractEventLoop = None) -> None:
        self.loop: asyncio.AbstractEventLoop = loop or asyncio.get_event_loop()
        self.__connect_task = self.loop.create_task(self._connect())

    async def wait(self) -> None:
        await self.__connect_task

    async def _connect(self) -> None:
        self._internal_pool = await asyncpg.create_pool(
            host=DatabaseConfig.host,
            port=DatabaseConfig.port,
            user=DatabaseConfig.user,
            database=DatabaseConfig.name,
            password=DatabaseConfig.password,
            command_timeout=self.COMMAND_TIMEOUT,
        )

        async with self.acquire() as conn:
            migrator = Migrator(conn)
            await migrator.run_migrations()
            try:
                await self._refund_open_bets(conn)
            except Exception:
                log.exception('Failed to refund bets of games which were interrupted')

    @staticmethod
    async def _refund_open_bets(conn: asyncpg.Connection) -> None:
        """Gives back what was bet on games which were still being played when the bot was last stopped."""
        query = """
                WITH
                    interrupted AS (DELETE FROM open_bets RETURNING user_id, amount),
                    refunds AS (SELECT user_id, SUM(amount)::BIGINT AS amount FROM interrupted GROUP BY user_id)
                UPDATE users SET wallet = wallet + refunds.amount
                FROM refunds WHERE users.user_id = refunds.user_id
                RETURNING users.user_id
                """
        if refunded := await conn.fetch(query):
            log.info('Refunded bets of %s user(s) whose games were interrupted', len(refunded))

    @overload
    def acquire(self, *, timeout: float = None) -> Awaitable[asyncpg.Connection]:
        ...

    def acquire(self, *, timeout: float = None) -> asyncpg.pool.PoolAcquireContext:
        return self._internal_pool.acquire(timeout=self.ACQUIRE_TIMEOUT if timeout is None else timeout)

    def release(self, conn: asyncpg.Connection, *, timeout: float = None) -> Awaitable[None]:
        return self._internal_pool.release(conn, timeout=timeout)

    # The methods of the pool with the same names would wait for a connection without any timeout

    async def execute(self, query: str, *args: Any, timeout: float = None) -> str:
        async with self.acquire() as conn:
            return await conn.execute(query, *args, timeout=timeout)

    async def executemany(self, query: str, args: Iterable[Any], *, timeout: float = None) -> None:
        async with self.acquire() as conn:
            return await conn.executemany(query, args, timeout=timeout)

    async def fetch(self, query: str, *args: Any, timeout: float = None) -> list[asyncpg.Record]:
        async with self.acquire() as conn:
            return await conn.fetch(query, *args, timeout=timeout)

    async def fetchrow(self, query: str, *args: Any, timeout: float = None) -> asyncpg.Record | None:
        async with self.acquire() as conn:
            return await conn.fetchrow(query, *args, timeout=timeout)

    async def fetchval(self, query: str, *args: Any, column: str | int = 0, timeout: float = None) -> Any:
        async with self.acquire() as conn:
            return await conn.fetchval(query, *args, column=column, timeout=timeout)


class Database(_Database):
    """Manages transactions to and from the database.

    Additionally, this is where you will find the cache which stores records to be used later.
    """

    def __init__(self, bot: Bot, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(loop=loop)
        self.user_records: dict[int, UserRecord] = {}
        self.guild_records: dict[int, GuildRecord] = {}
        self.bot: Bot = bot

        # FIXME: for now, fetch all users and cache them
        #  since there aren't that many records to fetch.
        #  if we ever have to scale, we can remove the following line.
        bot.loop.create_task(self.register_all_records())

    @asynccontextmanager
    async def transaction(self, *records: UserRecord) -> AsyncIterator[asyncpg.Connection]:
        """Runs all queries made with the yielded connection as one: if anything fails, then nothing is saved.

        All records which are modified should be passed, so that their cache can be restored on failure.

        Everything which modifies the same users has to use the yielded connection, or else it will wait forever for
        this transaction to finish. For the same reason, never wait on Discord or a user in here.
        """
        for record in records:
            await record.preload()

        async with self.acquire() as conn:
            try:
                async with conn.transaction():
                    yield conn
            except BaseException:
                for record in records:
                    await record.reload(connection=conn)
                raise

    async def register_all_records(self) -> None:
        await self.__connect_task

        query = 'SELECT * FROM users'
        for data in await self.fetch(query):
            user_id = data['user_id']
            self.user_records[user_id] = record = UserRecord(user_id, db=self)
            record.data.update(data)

    @overload
    def get_user_record(self, user_id: int, *, fetch: Literal[True] = True) -> Awaitable[UserRecord]:
        ...

    @overload
    def get_user_record(self, user_id: int, *, fetch: Literal[False] = True) -> UserRecord:
        ...

    def get_user_record(self, user_id: int, *, fetch: bool = True):
        try:
            record = self.user_records[user_id]
        except KeyError:
            record = self.user_records[user_id] = UserRecord(user_id, db=self)

        if not fetch:
            return record

        return record.fetch_if_necessary()

    @overload
    def get_guild_record(self, guild_id: int, *, fetch: Literal[True] | None = None) -> Awaitable[GuildRecord]:
        ...

    @overload
    def get_guild_record(self, guild_id: int, *, fetch: Literal[False] = None) -> GuildRecord | None:
        ...

    def get_guild_record(self, guild_id: int, *, fetch: bool | None = None) -> GuildRecord | Awaitable[GuildRecord]:
        """Fetches a guild record."""
        try:
            record = self.guild_records[guild_id]
        except KeyError:
            record = self.guild_records[guild_id] = GuildRecord(guild_id, db=self)

        if fetch:
            return record.fetch()
        elif fetch is None:
            return record.fetch_if_necessary()
        return record


class InventoryMapping(dict[Item, int]):
    def get(self, k: Item | str, d: Any = None) -> int:
        try:
            return self[k]
        except KeyError:
            return d

    def quantity_of(self, item: Item | str) -> int:
        try:
            return self[item]
        except KeyError:
            return 0

    def __getitem__(self, item: Item | str) -> int:
        if isinstance(item, str):
            item = get_by_key(Items, item)

        if item is None:
            raise RuntimeError(f'Item {item!r} does not exist')

        return super().__getitem__(item)

    def __setitem__(self, item: Item | str, value: int) -> None:
        if isinstance(item, str):
            item = get_by_key(Items, item)

        if item is None:
            return

        return super().__setitem__(item, value)

    def __contains__(self, item: Item | str) -> bool:
        if isinstance(item, str):
            item = get_by_key(Items, item)

        if item is None:
            return False

        return super().__contains__(item)


async def _wait_until_loaded(manager: Any, load: Callable[[], Awaitable[None]]) -> None:
    """Waits until a manager has loaded, trying again if that failed or was cancelled before.

    Without this, a single failure would prevent the user from using most commands until the bot restarts.
    """
    task: asyncio.Task[None] = manager._task
    if task.done() and (task.cancelled() or task.exception()):
        manager._task = task = asyncio.create_task(load())
    await asyncio.shield(task)  # others could be waiting for this too, even if this command is cancelled


class InventoryManager:
    def __init__(self, record: UserRecord) -> None:
        self.cached: InventoryMapping = InventoryMapping()
        self.damage: InventoryMapping = InventoryMapping()  # stored separately to avoid breaking chances

        self._record: UserRecord = record
        self._task: asyncio.Task = record.db.loop.create_task(self.fetch_items())

    async def wait(self) -> InventoryManager:
        await _wait_until_loaded(self, self.fetch_items)
        return self

    async def fetch_items(self, *, connection: asyncpg.Connection | None = None) -> None:
        query = 'SELECT * FROM items WHERE user_id = $1'
        records = await (connection or self._record.db).fetch(query, self._record.user_id)

        self.cached.clear()
        self.damage.clear()
        for record in records:
            self.cached[item := record['item']] = record['count']

            damage = record['damage']
            if damage is not None:
                self.damage[item] = damage

    async def add_item(self, item: Item | str, amount: int = 1, *, connection: asyncpg.Connection | None = None) -> None:
        """Adds an amount of an item. If the amount is negative, this fails if the user does not have enough of it."""
        await self.wait()

        if amount < 0:
            query = """
                    UPDATE items SET count = count + $3
                    WHERE user_id = $1 AND item = $2 AND count + $3 >= 0
                    RETURNING count
                    """
        else:
            query = """
                    INSERT INTO items (user_id, item, count) VALUES ($1, $2, $3)
                    ON CONFLICT (user_id, item) DO UPDATE SET count = items.count + $3
                    RETURNING items.count
                    """

        row = await (connection or self._record.db).fetchrow(query, self._record.user_id, str(item), amount)
        if row is None:
            raise InsufficientItems(item)
        self.cached[item] = row['count']

    async def _base_update(
        self,
        from_query: str,
        *,
        connection: asyncpg.Connection | None = None,
        transform: Callable[[int, int], int],
        **items: int,
    ) -> None:
        await self.wait()

        await (connection or self._record.db).executemany(
            from_query,
            [(self._record.user_id, k, v) for k, v in items.items()],
        )
        # update is not atomic, so we have to do this
        for k, v in items.items():
            self.cached[k] = transform(self.cached.get(k, 0), v)

    async def update(self, *, connection: asyncpg.Connection | None = None, **items: int) -> None:
        query = """
                INSERT INTO items (user_id, item, count) VALUES ($1, $2, $3)
                ON CONFLICT (user_id, item) DO UPDATE SET count = $3
                """
        await self._base_update(query, connection=connection, transform=lambda _, v: v, **items)

    async def add_bulk(self, *, connection: asyncpg.Connection | None = None, **items: int) -> None:
        query = """
                INSERT INTO items (user_id, item, count) VALUES ($1, $2, $3)
                ON CONFLICT (user_id, item) DO UPDATE SET count = items.count + $3
                """
        for item, amount in items.items():
            if amount < 0:
                await self.add_item(item, amount, connection=connection)

        items = {item: amount for item, amount in items.items() if amount > 0}
        if items:
            await self._base_update(query, connection=connection, transform=lambda p, v: p + v, **items)

    async def deal_damage(self, item: Item | str, damage: int, *, connection: asyncpg.Connection | None = None) -> tuple[int, bool]:
        """Deals damage to the item, removing it and resetting damage if it breaks."""
        await self.wait()
        if isinstance(item, str):
            item = get_by_key(Items, item)

        assert item.durability is not None, f'Item {item!r} has no durability rating'
        damage = self.damage.get(item, item.durability) - damage
        quantity = self.cached.quantity_of(item)

        if broken := damage <= 0:
            damage = item.durability
            quantity = max(quantity - 1, 0)  # it could have been sold while it was being used

        query = "UPDATE items SET damage = $3, count = $4 WHERE user_id = $1 AND item = $2"
        await (connection or self._record.db).execute(query, self._record.user_id, str(item), damage, quantity)
        self.cached[item] = quantity
        self.damage[item] = damage
        return damage, broken

    async def reset_damage(self, item: Item | str, *, to: int | None = None, connection: asyncpg.Connection | None = None) -> None:
        await self.wait()
        if isinstance(item, str):
            item = get_by_key(Items, item)

        assert item.durability is not None, f'Item {item!r} has no durability rating'
        damage = to if to is not None else item.durability

        query = "UPDATE items SET damage = $3 WHERE user_id = $1 AND item = $2"
        await (connection or self._record.db).execute(query, self._record.user_id, str(item), damage)
        self.damage[item] = damage

    async def wipe(self, *, connection: asyncpg.Connection | None = None) -> None:
        await self.wait()  # this is so the cache isn't prone to data races

        query = 'DELETE FROM items WHERE user_id = $1'
        await (connection or self._record.db).execute(query, self._record.user_id)
        self.cached.clear()
        self.damage.clear()


class RobFailReason(IntEnum):
    code_failure = 1
    spotted_by_police = 2
    padlock_active = 3
    bee_sting = 4


class NotificationData:
    class LevelUp(NamedTuple):
        level: int
        rcoins: int = 0
        ritems: dict[str, int] = {}
        rorbs: int = 0

        type = 0
        title = 'You leveled up!'
        color = Colors.success
        emoji = '\u23eb'

        def describe(self, _: Bot) -> str:
            extra = ''
            if self.rcoins or self.ritems or self.rorbs:
                reward = Reward.from_raw(self.rcoins, self.ritems, self.rorbs)
                extra = (
                    f' You received some rewards.\n\n'
                    f'**Milestone reached!** You received the following for leveling up:\n{reward}'
                )

            return f'Congratulations on leveling up to **Level {self.level}**!{extra}'

    class RobInProgress(NamedTuple):
        user_id: int
        guild_name: str

        type = 1
        title = 'You are currently being robbed!'
        color = Colors.warning
        emoji = '\U0001f92b'

        def describe(self, _: Bot) -> str:
            return f'<@{self.user_id}> is trying to rob you in **{self.guild_name}**!'

    class RobSuccess(NamedTuple):
        user_id: int
        guild_name: str
        amount: int
        percent: float

        type = 2
        title = 'Someone stole coins from you!'
        color = Colors.error
        emoji = '\U0001f4b0'

        def describe(self, _: Bot) -> str:
            return (
                f'<@{self.user_id}> stole {Emojis.coin} **{self.amount:,}** coins ({self.percent:.1%}) '
                f'from your wallet in **{self.guild_name}**!'
            )

    class RobFailure(NamedTuple):
        user_id: int
        guild_name: str
        reason: RobFailReason
        received: int = 0

        type = 3
        title = 'Someone tried to rob you, but failed!'
        color = Colors.error
        emoji = '\U0001f913'

        def describe(self, _: Bot) -> str:
            match RobFailReason(self.reason):
                case RobFailReason.code_failure:
                    return f'<@{self.user_id}> tried to rob you in **{self.guild_name}**, but failed to enter in the correct code!'
                case RobFailReason.spotted_by_police:
                    end = (
                        '!' if not self.received
                        else f', who forced them to pay you {Emojis.coin} **{self.received:,}** in fines.'
                    )
                    return (
                        f'<@{self.user_id}> tried to rob you in **{self.guild_name}**, but was spotted by the police{end}'
                    )
                case RobFailReason.padlock_active:
                    return (
                        f'<@{self.user_id}> tried to rob you in **{self.guild_name}**, but you had a padlock active! '
                        f'Your padlock is now deactivated.'
                    )
                case RobFailReason.bee_sting:
                    return (
                        f'<@{self.user_id}> tried to rob you in **{self.guild_name}**, but was stung by your '
                        f'**{Pets.bee.display}** while doing so.'
                    )

    class PadlockOpened(NamedTuple):
        user_id: int
        guild_name: str
        device: str

        type = 4
        title = 'Someone opened your padlock!'
        color = Colors.error
        emoji = Items.padlock.emoji

        def describe(self, _: Bot) -> str:
            return f'<@{self.user_id}> opened your padlock using a **{self.device}** in **{self.guild_name}**!'

    class ReceivedCoins(NamedTuple):
        user_id: int
        coins: int

        type = 5
        title = 'You got coins!'
        color = Colors.success
        emoji = Emojis.coin

        def describe(self, _: Bot) -> str:
            return f'<@{self.user_id}> gave you {Emojis.coin} **{self.coins:,}**.'

    class ReceivedItems(NamedTuple):
        user_id: int
        item: str
        quantity: int

        type = 6
        title = 'You got items!'
        color = Colors.success
        emoji = '\U0001f381'

        def describe(self, _: Bot) -> str:
            item: Item = get_by_key(Items, self.item)
            return f'<@{self.user_id}> gave you {item.get_sentence_chunk(self.quantity)}.'

    class Vote(NamedTuple):
        item: str
        milestone: int | None = None
        rcoins: int = 0
        ritems: dict[str, int] = {}
        rorbs: int = 0

        type = 7
        title = 'Thank you for voting!'
        color = Colors.success
        emoji = '\N{THUMBS UP SIGN}'

        def describe(self, bot: Bot) -> str:
            item: Item = get_by_key(Items, self.item)
            vote_command_mention = bot.tree.get_app_command('vote').mention

            extra = ''
            if self.rcoins or self.ritems:
                reward = Reward.from_raw(self.rcoins, self.ritems, self.rorbs)
                extra = f'\n\n**Voting Milestone reached!** Upon reaching **{self.milestone} votes** you received:\n{reward}'

            return (
                f'Thank you for voting! You received {item.get_sentence_chunk()} for your vote.\n'
                f'To see upcoming voting milestones and their rewards, run {vote_command_mention}.{extra}'
            )

    class Death(NamedTuple):
        reason: str | None
        coins_lost: int
        item_lost: str | None = None
        quantity_lost: int = 0

        type = 8
        title = 'You died!'
        color = Colors.error
        emoji = '\N{SKULL}'

        def describe(self, _: Bot) -> str:
            extra = (
                f' and {get_by_key(Items, self.item_lost).get_sentence_chunk(self.quantity_lost)}'
                if self.item_lost is not None else ''
            )
            return f'{self.reason or "You died!"} You lost {Emojis.coin} **{self.coins_lost:,}**{extra}.'

    class NearDeath(NamedTuple):
        reason: str | None
        remaining: int

        type = 9
        title = 'You almost died!'
        color = Colors.warning
        emoji = '\u26a0\ufe0f'

        def describe(self, _: Bot) -> str:
            s = '' if self.remaining == 1 else 's'
            remaining = (
                f'You have {self.remaining:,} lifesaver{s} remaining.' if self.remaining > 0
                else (
                    '\n\n**You have no more lifesavers remaining!** You will lose coins and items the next time you die '
                    'unless you replenish your lifesavers.'
                )
            )
            return (
                f'{self.reason or "You almost died!"} You had {Items.lifesaver.get_sentence_chunk()} in your inventory, '
                f'which saved your life and is now consumed. {remaining}'
            )

    class RepairFinished(NamedTuple):
        item: str

        type = 10
        title = 'Your item has been repaired!'
        color = Colors.success
        emoji = '\N{HAMMER}'

        def describe(self, _: Bot) -> str:
            return (
                f'Your **{get_by_key(Items, self.item).display_name}** has been repaired! It has been returned to your inventory.'
            )

    class BotUpdate(NamedTuple):
        changelog_path: str
        image_path: str | None = None

        type = 11
        title = 'Coined got an update!'
        color = Colors.success
        emoji = Emojis.coined

        def describe(self, bot: Bot) -> str:
            if not hasattr(bot, '_changelogs'):
                setattr(bot, '_changelogs', {})

            if self.changelog_path not in bot._changelogs:  # type: ignore
                with open(f'assets/changelogs/{self.changelog_path}', 'r') as fp:
                    bot._changelogs[self.changelog_path] = fp.read()  # type: ignore

            return bot._changelogs[self.changelog_path]  # type: ignore

    class WordTrapSprung(NamedTuple):
        user_id: int  # the other player
        guild_name: str
        word: str
        coins: int
        is_setter: bool

        type = 12
        title = 'A word trap was sprung!'
        color = Colors.warning
        emoji = '\U0001faa4'

        def describe(self, _: Bot) -> str:
            if self.is_setter:
                return (
                    f'<@{self.user_id}> said your trap word **{self.word}** in **{self.guild_name}**! '
                    f'You won {Emojis.coin} **{self.coins:,}** and got your stake back.'
                )
            return (
                f'You said <@{self.user_id}>\'s trap word **{self.word}** in **{self.guild_name}** '
                f'and lost {Emojis.coin} **{self.coins:,}**.'
            )

    class WordTrapEnded(NamedTuple):
        user_id: int  # the other player
        guild_name: str
        word: str
        coins: int
        is_setter: bool
        refund_reason: str | None = None

        type = 13
        title = 'A word trap has ended'
        color = Colors.primary
        emoji = '\U0001faa4'

        def describe(self, _: Bot) -> str:
            trap = (
                f'Your word trap on <@{self.user_id}>' if self.is_setter else f'<@{self.user_id}>\'s word trap on you'
            ) + f' in **{self.guild_name}** (**{self.word}**)'

            if self.refund_reason is not None:
                return f'{trap} was called off because {self.refund_reason}. Your stake was returned.'
            if self.is_setter:
                return f'{trap} was never sprung, so you lost your stake of {Emojis.coin} **{self.coins:,}**.'
            return f'{trap} was never sprung! You won their stake of {Emojis.coin} **{self.coins:,}**.'

    @classmethod
    def from_record(cls, record: asyncpg.Record) -> _NotificationData:
        type_ = record['type']
        for klass in cls.__dict__.values():
            if isinstance(klass, type) and getattr(klass, 'type', None) == type_:
                return klass(**json.loads(record['data']))

        raise ValueError(f'Unknown notification type {type_}')


class _NotificationData(Protocol):
    type: int
    title: str
    color: int
    emoji: str

    def describe(self, _: Bot) -> str:
        ...

    def _asdict(self) -> dict[str, Any]:
        ...


class Notification(NamedTuple):
    created_at: datetime.datetime
    data: _NotificationData

    @classmethod
    def from_record(cls, record: asyncpg.Record) -> Notification:
        return cls(created_at=record['created_at'], data=NotificationData.from_record(record))


class NotificationsManager:
    def __init__(self, record: UserRecord) -> None:
        self.cached: list[Notification] | None = None

        self._record: UserRecord = record
        self._task: asyncio.Task = record.db.loop.create_task(self.fetch_notifications())

    async def wait(self) -> NotificationsManager:
        await _wait_until_loaded(self, self.fetch_notifications)
        return self

    async def fetch_notifications(self) -> None:
        query = 'SELECT * FROM notifications WHERE user_id = $1 ORDER BY created_at DESC LIMIT 1000'
        records = await self._record.db.fetch(query, self._record.user_id)

        self.cached = [Notification.from_record(record) for record in records]

    CHANGELOG_IMAGES_BASE_URL = 'https://github.com/jay3332/coined/blob/main/assets/changelogs'

    def get_notification_embed(self, notification: Notification) -> discord.Embed:
        base = discord.Embed(
            color=notification.data.color, description=notification.data.describe(self._record.db.bot),
            timestamp=notification.created_at,
        ).set_author(
            name=notification.data.title, icon_url=image_url_from_emoji(notification.data.emoji),
        )
        if isinstance(notification.data, NotificationData.BotUpdate) and notification.data.image_path:
            url = f'{self.CHANGELOG_IMAGES_BASE_URL}/{notification.data.image_path}?raw=true'
            base.set_image(url=url)
        return base

    async def _dispatch_dm_notification(self, notification: Notification) -> bool:
        bot = self._record.db.bot
        await bot.wait_until_ready()

        try:
            dm_channel = await bot.create_dm(discord.Object(self._record.user_id))
            await dm_channel.send(
                f'\N{BELL} **{notification.data.title}**',
                embed=self.get_notification_embed(notification),
            )
        except discord.DiscordException:
            return False
        else:
            return True

    async def add_notification(self, data: _NotificationData, *, connection: asyncpg.Connection | None = None) -> None:
        await self.wait()

        query = """
                INSERT INTO notifications (user_id, created_at, type, data)
                VALUES ($1, CURRENT_TIMESTAMP, $2, $3::JSONB)
                RETURNING *;
                """

        args = query, self._record.user_id, getattr(data, 'type'), json.dumps(data._asdict())
        try:
            row = await (connection or self._record.db).fetchrow(*args)
        except asyncpg.InterfaceError:
            row = await self._record.db.fetchrow(*args)

        self.cached.insert(0, notif := Notification.from_record(row))

        result = False
        if self._record.dm_notifications:
            result = self._record.db.loop.create_task(self._dispatch_dm_notification(notif))

        if not result:
            await self._record.add(unread_notifications=1, connection=connection)


class SkillInfo(NamedTuple):
    skill: str
    points: int
    cooldown_until: datetime.datetime | None

    def into_skill(self) -> Skill:
        return get_by_key(Skills, self.skill)

    @classmethod
    def from_record(cls, record: asyncpg.Record) -> SkillInfo:
        return cls(skill=record['skill'], points=record['points'], cooldown_until=record['on_cooldown_until'])


class SkillManager:
    def __init__(self, record: UserRecord) -> None:
        self.cached: dict[str, SkillInfo] = {}

        self._record: UserRecord = record
        self._task: asyncio.Task = record.db.loop.create_task(self.fetch_skills())

    async def wait(self) -> SkillManager:
        await _wait_until_loaded(self, self.fetch_skills)
        return self

    async def fetch_skills(self) -> None:
        query = 'SELECT * FROM skills WHERE user_id = $1'
        records = await self._record.db.fetch(query, self._record.user_id)

        self.cached = {record['skill']: SkillInfo.from_record(record) for record in records}

    def get_skill(self, skill: Skill | str) -> SkillInfo | None:
        if not self.has_skill(skill := str(skill)):
            return None

        return self.cached[skill]

    def points_in(self, skill: Skill | str) -> int:
        if skill := self.get_skill(skill):
            return skill.points

        return 0

    def has_skill(self, skill: Skill | str) -> bool:
        return getattr(skill, 'key', skill) in self.cached

    async def add_skill(self, skill: Skill | str, *, connection: asyncpg.Connection | None = None) -> None:
        await self.wait()

        if isinstance(skill, Skill):
            skill = skill.key

        query = """
                INSERT INTO skills (user_id, skill) VALUES ($1, $2)
                ON CONFLICT (user_id, skill) DO UPDATE SET user_id = $1
                RETURNING *;
                """

        row = await (connection or self._record.db).fetchrow(query, self._record.user_id, skill)
        self.cached[skill] = SkillInfo.from_record(row)

    async def add_skill_points(self, skill: Skill | str, points: int, *, connection: asyncpg.Connection | None = None) -> None:
        await self.wait()

        if isinstance(skill, Skill):
            skill = skill.key

        query = """
                INSERT INTO skills (user_id, skill, points) VALUES ($1, $2, $3)
                ON CONFLICT (user_id, skill) DO UPDATE SET points = skills.points + $3
                RETURNING *;
                """

        row = await (connection or self._record.db).fetchrow(query, self._record.user_id, skill, points)
        self.cached[skill] = SkillInfo.from_record(row)

    async def add_skill_cooldown(
        self, skill: Skill | str, cooldown: datetime.timedelta, *, connection: asyncpg.Connection | None = None,
    ) -> None:
        await self.wait()

        if isinstance(skill, Skill):
            skill = skill.key

        query = """
                INSERT INTO skills (user_id, skill, on_cooldown_until) VALUES ($1, $2, CURRENT_TIMESTAMP + $3)
                ON CONFLICT (user_id, skill) DO UPDATE SET on_cooldown_until = CURRENT_TIMESTAMP + $3
                RETURNING *;
                """

        row = await (connection or self._record.db).fetchrow(query, self._record.user_id, skill, cooldown)
        self.cached[skill] = SkillInfo.from_record(row)


class CooldownInfo(NamedTuple):
    command: str
    expires: datetime.datetime
    previous_expiry: datetime.datetime | None

    @classmethod
    def from_record(cls, record: asyncpg.Record) -> CooldownInfo:
        return cls(command=record['command'], expires=record['expires'], previous_expiry=record['previous_expiry'])


class CooldownManager:
    def __init__(self, record: UserRecord) -> None:
        self.cached: dict[str, CooldownInfo] = {}

        self._record: UserRecord = record
        self._task: asyncio.Task = record.db.loop.create_task(self.fetch_cooldowns())

    async def wait(self) -> CooldownManager:
        await _wait_until_loaded(self, self.fetch_cooldowns)
        return self

    def get_cooldown(self, command: Command) -> Literal[False] | float:
        key = command.qualified_name
        if key not in self.cached:
            return False

        difference = (self.cached[key].expires - discord.utils.utcnow()).total_seconds()
        if difference > 0:
            return difference

        return False

    async def fetch_cooldowns(self) -> None:
        # This includes cooldowns which are already over, since streaks depend on when they ended
        query = 'SELECT * FROM cooldowns WHERE user_id = $1'
        records = await self._record.db.fetch(query, self._record.user_id)

        self.cached = {
            record['command']: CooldownInfo.from_record(record) for record in records
        }

    async def set_cooldown(self, command: Command, expires: datetime.datetime) -> bool:
        """Starts a cooldown. Returns ``False`` if it is already active, e.g. if the command was used twice at once."""
        await self.wait()

        query = """
                INSERT INTO cooldowns (user_id, command, expires, previous_expiry) VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id, command) DO UPDATE SET expires = $3, previous_expiry = $4
                WHERE cooldowns.expires <= $5
                RETURNING *
                """

        key = command.qualified_name
        previous = self.cached[key].expires if key in self.cached else None

        db = self._record.db
        new = await db.fetchrow(query, self._record.user_id, key, expires, previous, discord.utils.utcnow())
        if not new:
            query = 'SELECT * FROM cooldowns WHERE user_id = $1 AND command = $2'
            self.cached[key] = CooldownInfo.from_record(await db.fetchrow(query, self._record.user_id, key))
            return False

        self.cached[key] = CooldownInfo.from_record(new)
        return True


class CropInfo(NamedTuple):
    x: int
    y: int
    crop: Item[CropMetadata] | None
    exp: int
    last_harvest: datetime.datetime | None
    created_at: datetime.datetime

    @staticmethod
    def get_letters(x: int) -> str:
        letters = ascii_letters[26:52]

        return (' ' + letters)[x // 26].strip() + letters[x % 26]

    @staticmethod
    def into_coordinates(x: int, y: int) -> str:
        return CropInfo.get_letters(x) + str(y + 1)

    @cached_property
    def coordinates(self) -> str:
        return self.into_coordinates(self.x, self.y)

    @property
    def level_data(self) -> tuple[int, int, int]:
        return CropManager.LEVELING_CURVE.compute_level(self.exp)

    @property
    def level(self) -> int:
        return self.level_data[0]

    @property
    def xp(self) -> int:
        return self.level_data[1]

    @property
    def max_xp(self) -> int:
        return self.level_data[2]

    @classmethod
    def from_record(cls, record: asyncpg.Record) -> CropInfo:
        return cls(
            x=record['x'],
            y=record['y'],
            crop=get_by_key(Items, record['crop']),
            exp=record['exp'],
            last_harvest=record['last_harvest'],
            created_at=record['created_at'],
        )


class CropManager:
    LEVELING_CURVE = ExponentialCurve(50, 1.15, precision=100)

    def __init__(self, record: UserRecord) -> None:
        self.cached: dict[tuple[int, int], CropInfo] = {}

        self._record: UserRecord = record
        self._task: asyncio.Task = record.db.loop.create_task(self.fetch_crops())

    async def wait(self) -> CropManager:
        await _wait_until_loaded(self, self.fetch_crops)
        return self

    async def fetch_crops(self) -> None:
        query = 'SELECT * FROM crops WHERE user_id = $1'

        async with self._record.db.acquire() as conn:
            records = await conn.fetch(query, self._record.user_id)
            self.cached = {
                (record['x'], record['y']): CropInfo.from_record(record) for record in records
            }

            default = [
                (self._record.user_id, x, y) for x in range(4) for y in range(4)
                if (x, y) not in self.cached
            ]
            if not default:
                return

            await conn.executemany('INSERT INTO crops (user_id, x, y) VALUES ($1, $2, $3)', default)

            records = await conn.fetch(query, self._record.user_id)
            self.cached = {
                (record['x'], record['y']): CropInfo.from_record(record) for record in records
            }

    def get_crop_info(self, x: int, y: int) -> CropInfo:
        return self.cached.get((x, y))

    def get_harvest_time(self, crop: Item[CropMetadata]) -> float:
        speed_up = 0
        pets = self._record.pet_manager
        if bee := pets.get_active_pet(Pets.bee):
            speed_up += 0.01 + bee.level * 0.004

        return crop.metadata.time * (1 - speed_up)

    async def harvest(self, coordinates: list[tuple[int, int]]) -> tuple[dict[tuple[int, int], tuple[Item, int]], dict[Item, int]]:
        level_ups = {}
        harvested = defaultdict(int)

        await self.wait()
        await self._record.preload()

        async with self._record.db.acquire() as conn:
            valid = 0
            for x, y in coordinates:
                info = self.get_crop_info(x, y)
                if info is None or info.crop is None or (
                    info.last_harvest + datetime.timedelta(seconds=self.get_harvest_time(info.crop)) > discord.utils.utcnow()
                ):
                    continue

                old_level = info.level
                query = """
                        UPDATE crops SET last_harvest = CURRENT_TIMESTAMP, exp = exp + $4
                        WHERE user_id = $1 AND x = $2 AND y = $3
                        RETURNING *;
                        """
                new = await conn.fetchrow(query, self._record.user_id, x, y, random.randint(5, 10))
                self.cached[x, y] = new = CropInfo.from_record(new)

                if new.level > old_level:
                    level_ups[x, y] = info.crop, new.level

                harvested[info.crop.metadata.item] += random.randint(*info.crop.metadata.count)
                valid += 1

            for item, quantity in harvested.items():
                await self._record.inventory_manager.add_item(item, quantity, connection=conn)

            quests = await self._record.quest_manager.wait()
            if quest := quests.get_active_quest(QuestTemplates.harvest_crops):
                await quest.add_progress(valid, connection=conn)

        return level_ups, harvested

    async def add_crop_exp(self, x: int, y: int, exp: int) -> bool:
        await self.wait()

        query = """
                UPDATE crops SET exp = exp + $4
                WHERE user_id = $1 AND x = $2 AND y = $3
                RETURNING *;
                """

        old = self.cached[x, y].level

        new = await self._record.db.fetchrow(query, self._record.user_id, x, y, exp)
        self.cached[x, y] = new = CropInfo.from_record(new)

        return new.level > old

    async def update_last_harvest(self, x: int, y: int) -> None:
        await self.wait()

        query = """
                UPDATE crops SET last_harvest = CURRENT_TIMESTAMP
                WHERE user_id = $1 AND x = $2 AND y = $3
                RETURNING *;
                """

        new = await self._record.db.fetchrow(query, self._record.user_id, x, y)
        self.cached[x, y] = CropInfo.from_record(new)

    async def plant_crop(self, coordinates: list[tuple[int, int]], crop: Item | str) -> None:
        if isinstance(crop, Item):
            crop = crop.key

        await self.wait()

        query = """
                UPDATE crops SET crop = $2, last_harvest = CURRENT_TIMESTAMP, exp = 0
                WHERE user_id = $1 AND x = $3 AND y = $4
                RETURNING *;
                """
        for x, y in coordinates:
            new = await self._record.db.fetchrow(query, self._record.user_id, crop, x, y)
            self.cached[x, y] = CropInfo.from_record(new)

        quests = await self._record.quest_manager.wait()
        if quest := quests.get_active_quest(QuestTemplates.plant_crops):
            await quest.add_progress(len(coordinates))

    async def add_land(self, x: int, y: int) -> None:
        await self.wait()

        query = """
                INSERT INTO crops (user_id, x, y) VALUES ($1, $2, $3)
                ON CONFLICT (user_id, x, y) DO UPDATE SET user_id = $1
                RETURNING *;
                """

        new = await self._record.db.fetchrow(query, self._record.user_id, x, y)
        self.cached[x, y] = CropInfo.from_record(new)

    async def remove_land(self, x: int, y: int) -> None:
        await self.wait()

        query = """
                DELETE FROM crops
                WHERE user_id = $1 AND x = $2 AND y = $3;
                """

        await self._record.db.execute(query, self._record.user_id, x, y)
        self.cached.pop((x, y), None)

    async def wipe_keeping_land(self, connection: asyncpg.Connection | None = None) -> None:
        await self.wait()

        query = """
                UPDATE crops SET crop = NULL, exp = 0, last_harvest = NULL
                WHERE user_id = $1;
                """

        await (connection or self._record.db).execute(query, self._record.user_id)
        for k in self.cached:
            self.cached[k] = self.cached[k]._replace(crop=None, exp=0, last_harvest=None)


@dataclass
class PetRecord:
    manager: PetManager
    pet: Pet
    total_exp: int
    duplicates: int
    evolution: int
    last_recorded_energy: int
    last_feed: datetime.datetime
    max_energy: int
    equipped: bool

    @property
    def level_data(self) -> tuple[int, int, int]:
        return self.pet.leveling_curve.compute_level(self.total_exp)

    @property
    def level(self) -> int:
        return self.level_data[0]

    @property
    def exp(self) -> int:
        return self.level_data[1]

    @property
    def exp_requirement(self) -> int:
        return self.level_data[2]

    @property
    def is_max_level(self) -> int:
        return self.level >= self.pet.max_level

    @property
    def energy(self) -> int:
        if self.last_recorded_energy <= 0:
            return 0
        elapsed = discord.utils.utcnow() - self.last_feed
        return max(0, round(self.last_recorded_energy - elapsed.total_seconds() / 60 * self.pet.energy_per_minute))

    @property
    def exhausts_at(self) -> datetime.datetime:
        return self.last_feed + datetime.timedelta(minutes=self.last_recorded_energy / self.pet.energy_per_minute)

    @staticmethod
    def _transform_record(record: asyncpg.Record) -> dict[str, Any]:
        return pick(
            record,
            'duplicates', 'evolution', 'last_recorded_energy', 'last_feed', 'max_energy', 'equipped',
            exp='total_exp',
        )

    @classmethod
    def from_record(cls, manager: PetManager, record: asyncpg.Record) -> Self:
        return cls(manager=manager, pet=get_by_key(Pets, record['pet']), **cls._transform_record(record))

    @property
    def user_id(self) -> int:
        return self.manager._record.user_id

    @property
    def db(self) -> Database:
        return self.manager._record.db

    async def update_with(self, query: str, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        record = await (connection or self.db).fetchrow(query, self.user_id, self.pet.key, *kwargs.values())
        self.__dict__.update(**self._transform_record(record))

    async def update(self, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        query = 'UPDATE pets SET {0} WHERE user_id = $1 AND pet = $2 RETURNING *'.format(
            ', '.join(f'{k} = ${i}' for i, k in enumerate(kwargs, start=3))
        )
        await self.update_with(query, connection=connection, **kwargs)

    async def add(self, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        query = 'UPDATE pets SET {0} WHERE user_id = $1 AND pet = $2 RETURNING *'.format(
            ', '.join(f'{k} = {k} + ${i}' for i, k in enumerate(kwargs, start=3))
        )
        await self.update_with(query, connection=connection, **kwargs)

    async def set_energy(self, energy: int, *, connection: asyncpg.Connection | None = None) -> None:
        query = """
                UPDATE pets SET last_recorded_energy = $3, last_feed = CURRENT_TIMESTAMP
                WHERE user_id = $1 AND pet = $2
                RETURNING last_feed;
                """

        self.last_feed = await (connection or self.db).fetchval(query, self.user_id, self.pet.key, energy)
        self.last_recorded_energy = energy

    async def add_energy(self, energy: int, *, connection: asyncpg.Connection | None = None) -> None:
        energy = max(0, min(self.max_energy, self.energy + energy))
        await self.set_energy(energy, connection=connection)

    async def evolve(self) -> None:
        async with self.db.acquire() as conn:
            await self.add(evolution=1, connection=conn)
            await self.update(exp=0, connection=conn)
            await self.set_energy(0, connection=conn)


class PetManager:
    def __init__(self, record: UserRecord) -> None:
        self._record = record
        self.cached: dict[Pet, PetRecord] = {}
        self.equip_lock: asyncio.Lock = asyncio.Lock()
        self._task = asyncio.create_task(self.fetch())

    async def wait(self) -> Self:
        await _wait_until_loaded(self, self.fetch)
        return self

    async def fetch(self) -> None:
        await self._record.db.wait()
        query = 'SELECT * FROM pets WHERE user_id = $1;'
        records = await self._record.db.fetch(query, self._record.user_id)
        records = (PetRecord.from_record(manager=self, record=r) for r in records)
        self.cached = {r.pet: r for r in records}

    def get_active_pet(self, pet: Pet) -> PetRecord | None:
        if record := self.cached.get(pet):
            return record if record.equipped and record.energy > 0 else None

    @property
    def equipped_count(self) -> int:
        return sum(r.equipped for r in self.cached.values())

    async def add_pet(self, pet: Pet, *, connection: asyncpg.Connection | None = None) -> None:
        query = 'INSERT INTO pets (user_id, pet, max_energy) VALUES ($1, $2, $3) RETURNING *'
        record = await (connection or self._record.db).fetchrow(
            query, self._record.user_id, pet.key, pet.max_energy,
        )
        self.cached[pet] = PetRecord.from_record(manager=self, record=record)


@dataclass
class AbilityRecord:
    manager: AbilityManager
    ability: Ability
    total_exp: int
    equipped: bool

    @property
    def level_data(self) -> tuple[int, int, int]:
        return self.ability.curve.compute_level(self.total_exp)

    @property
    def level(self) -> int:
        return self.level_data[0]

    @property
    def exp(self) -> int:
        return self.level_data[1]

    @property
    def exp_requirement(self) -> int:
        return self.level_data[2]

    @property
    def user_id(self) -> int:
        return self.manager._record.user_id

    @property
    def db(self) -> Database:
        return self.manager._record.db

    @staticmethod
    def _transform_record(record: asyncpg.Record) -> dict[str, Any]:
        return pick(record, 'equipped', exp='total_exp')

    @classmethod
    def from_record(cls, manager: AbilityManager, record: asyncpg.Record) -> Self:
        return cls(manager=manager, ability=get_by_key(Abilities, record['ability']), **cls._transform_record(record))

    async def update_with(self, query: str, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        record = await (connection or self.db).fetchrow(query, self.user_id, self.ability.key, *kwargs.values())
        self.__dict__.update(**self._transform_record(record))

    async def update(self, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        query = 'UPDATE abilities SET {0} WHERE user_id = $1 AND ability = $2 RETURNING *'.format(
            ', '.join(f'{k} = ${i}' for i, k in enumerate(kwargs, start=3))
        )
        await self.update_with(query, connection=connection, **kwargs)

    async def add(self, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        query = 'UPDATE abilities SET {0} WHERE user_id = $1 AND ability = $2 RETURNING *'.format(
            ', '.join(f'{k} = {k} + ${i}' for i, k in enumerate(kwargs, start=3))
        )
        await self.update_with(query, connection=connection, **kwargs)


class AbilityManager:
    def __init__(self, record: UserRecord) -> None:
        self._record = record
        self.cached: dict[Ability, AbilityRecord] = {}
        self._task = asyncio.create_task(self.fetch())

    async def wait(self) -> Self:
        await _wait_until_loaded(self, self.fetch)
        return self

    async def fetch(self) -> None:
        await self._record.db.wait()

        async with self._record.db.acquire() as conn:
            query = """
                INSERT INTO abilities (user_id, ability, equipped)
                VALUES 
                    ($1, 'punch', true),
                    ($1, 'kick', true),
                    ($1, 'block', true) -- default abilities
                ON CONFLICT (user_id, ability) DO NOTHING
            """
            await conn.execute(query, self._record.user_id)

            query = 'SELECT * FROM abilities WHERE user_id = $1'
            records = await conn.fetch(query, self._record.user_id)

        records = (AbilityRecord.from_record(manager=self, record=r) for r in records)
        self.cached = {r.ability: r for r in records}

    @property
    def equipped_count(self) -> int:
        return sum(r.equipped for r in self.cached.values())

    async def add_ability(self, ability: Ability, *, connection: asyncpg.Connection | None = None) -> None:
        query = 'INSERT INTO abilities (user_id, ability) VALUES ($1, $2) RETURNING *'
        record = await (connection or self._record.db).fetchrow(query, self._record.user_id, ability.key)
        self.cached[ability] = AbilityRecord.from_record(manager=self, record=record)


class UserHistoryEntry(NamedTuple):
    wallet: int
    total: int

    @property
    def bank(self) -> int:
        return self.total - self.wallet

    @classmethod
    def from_record(cls, record: asyncpg.Record) -> Self:
        return cls(record['wallet'], record['total'])


class StackType(IntEnum):
    additive = 0
    multiplicative = 1


class Multiplier(NamedTuple):
    multiplier: float
    title: str
    description: str | None = None
    expires_at: datetime.datetime | None = None
    is_global: bool = True
    stack_type: StackType = StackType.additive

    @property
    def display(self) -> str:
        inner = f'+**{self.multiplier:.1%}**' if self.stack_type is StackType.additive else f'x**{self.multiplier:g}**'
        base = f'- {self.title}: {inner} {"(global)" if self.is_global else ""}'

        if description := self.description:
            base += f'\n  - *{description}*'

        if expires_at := self.expires_at:
            base += f'\n  - Expires {format_dt(expires_at, "R")}'

        return base


HOLIDAY_EXP_MULTIPLIER = 2
HOLIDAY_ENDS_AT = datetime.datetime(2027, 1, 7, tzinfo=datetime.timezone.utc)


def aggregate_multipliers(multipliers: Iterable[Multiplier]) -> float:
    multiplier = 1.0

    for m in multipliers:
        if m.stack_type is StackType.additive:
            multiplier += m.multiplier
        else:
            multiplier *= m.multiplier

    return multiplier


class BaseRecord(ABC):
    data: dict[str, Any]

    @abstractmethod
    async def fetch(self) -> Self:
        raise NotImplementedError

    async def fetch_if_necessary(self) -> Self:
        """Fetches the record if it is not already cached."""
        if not self.data:
            await self.fetch()

        return self

    @abstractmethod
    async def _update(
        self,
        key: Callable[[tuple[int, str]], str],
        values: dict[str, Any],
        *,
        connection: asyncpg.Connection | None = None,
    ) -> Self:
        raise NotImplementedError

    def update(self, *, connection: asyncpg.Connection | None = None, **values: Any) -> Awaitable[Self]:
        return self._update(lambda o: f'"{o[1]}" = ${o[0]}', values, connection=connection)

    def add(self, *, connection: asyncpg.Connection | None = None, **values: Any) -> Awaitable[Self]:
        return self._update(lambda o: f'"{o[1]}" = "{o[1]}" + ${o[0]}', values, connection=connection)

    def append(self, *, connection: asyncpg.Connection | None = None, **values: Any) -> Awaitable[Self]:
        return self._update(lambda o: f'"{o[1]}" = ARRAY_APPEND("{o[1]}", ${o[0]})', values, connection=connection)


class JobProvider(NamedTuple):
    record: UserRecord

    @property
    def key(self) -> str:
        return self.record.data['job']

    @property
    def job(self) -> Job:
        return get_by_key(Jobs, self.key)

    @property
    def salary(self) -> int:
        return self.record.data['job_salary']

    @property
    def cooldown_expires_at(self) -> datetime.datetime:
        return self.record.data['job_cooldown_expires_at']

    @property
    def hours(self) -> int:
        return self.record.data['job_hours']

    @property
    def fails(self) -> int:
        return self.record.data['job_fails']

    def __repr__(self) -> str:
        return f'<JobProvider job={self.job!r} salary={self.salary} hours={self.hours}>'


@dataclass
class QuestRecord:
    manager: QuestManager
    quest: Quest
    id: int
    progress: int
    completed_at: datetime.datetime | None = None
    expires_at: datetime.datetime | None = None
    reroll_number: int = 0

    @property
    def is_completed(self) -> bool:
        return self.completed_at is not None

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        return discord.utils.utcnow() > self.expires_at

    @property
    def is_active(self) -> bool:
        """Returns whether the quest is currently active."""
        return not self.is_completed and not self.is_expired

    @property
    def reroll_price(self) -> Price:
        slot = self.quest.slot
        assert slot is not QuestSlot.vote
        match slot:
            case QuestSlot.recurring_easy:
                coins = 4_000 * 2 ** self.reroll_number
            case QuestSlot.recurring_mid:
                coins = 10_000 * 2 ** self.reroll_number
            case QuestSlot.recurring_hard:
                coins = 30_000 * 2 ** self.reroll_number
            case QuestSlot.daily_1 | QuestSlot.daily_2:
                coins = 8_000 * 2 ** self.reroll_number
            case _:
                raise NotImplementedError

        if coins > 50_000:
            return Price(orbs=coins // 2_500)
        return Price(coins=coins)

    async def add_progress(
        self,
        progress: int,
        *,
        connection: asyncpg.Connection | None = None,
    ) -> None:
        if not progress:
            return
        await self.set_progress(
            min(self.progress + progress, self.quest.max_progress),
            connection=connection,
        )

    async def set_progress(
        self,
        progress: int,
        *,
        connection: asyncpg.Connection | None = None,
    ) -> None:
        record = self.manager.record
        if progress >= self.quest.max_progress:
            self.completed_at = discord.utils.utcnow()

            reward = self.quest.tickets
            old_tier, old_n, old_d = record.quest_pass_tier_data
            await record.add(tickets=reward, connection=connection)

            new_tier, new_n, new_d = record.quest_pass_tier_data
            pbar = progress_bar(new_n / new_d)

            expansion = [
                f'{Emojis.ticket} **+{reward} Tickets** (you now have {record.tickets:,})',
                f'{Emojis.quest_pass} **Tier {new_tier}** {pbar} {Emojis.ticket} {new_n:,}/{new_d:,}',
            ]
            embed = None
            if new_tier > old_tier:
                rewards = sum(QUEST_PASS_REWARDS[old_tier:new_tier], start=Reward())
                await rewards.apply(record, connection=connection)

                embed = discord.Embed(
                    description=str(rewards), color=Colors.success
                ).set_author(
                    name=f'Tier {new_tier} Quest Pass Rewards',
                )
                expansion.append(f'\u23eb **TIER UP!** You have advanced to **Quest Pass Tier {new_tier}**.')

            content = (
                f'### Quest Complete!\n**{self.quest.title}**\n{expansion_list(expansion)}'
            )
            kwargs = dict(content=content, embed=embed, view=discord.ui.View().add_item(
                StaticCommandButton(
                    command=record.db.bot.get_command('quests'),
                    label='View Quests',
                    style=discord.ButtonStyle.primary,
                )
            ))
            record.db.bot.add_alert(record.user_id, kwargs)

        query = """
                UPDATE quests SET progress = $3, completed_at = $4
                WHERE id = $1 AND user_id = $2
                RETURNING *;
                """
        record = await (connection or self.manager.record.db).fetchrow(
            query, self.id, record.user_id,
            progress, self.completed_at,
        )
        self._update(record)

    def _update(self, record: asyncpg.Record) -> None:
        self.progress = record['progress']
        self.completed_at = record['completed_at']
        self.expires_at = record['expires_at']

    @classmethod
    def from_record(cls, manager: QuestManager, record: asyncpg.Record) -> Self:
        return cls(
            manager=manager,
            quest=Quest(
                record=manager.record,
                template=get_by_key(QuestTemplates, record['template_key']),
                slot=QuestSlot(record['type']),
                arg=record['arg'],
                extra=record.get('extra', None),
            ),
            id=record['id'],
            progress=record['progress'],
            completed_at=record['completed_at'],
            expires_at=record['expires_at'],
            reroll_number=record.get('reroll_number', 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'key': self.quest.template.key,
            'slot': self.quest.slot.name,
            'arg': self.quest.arg,
            'extra': self.quest.extra,
            'progress': self.progress,
            'completed_at': self.completed_at,
            'expires_at': self.expires_at,
            'reroll_number': self.reroll_number,
        }

    async def delete(self, *, connection: asyncpg.Connection | None = None) -> None:
        """Deletes the quest from the database."""
        query = 'DELETE FROM quests WHERE id = $1 AND user_id = $2'
        result = await (connection or self.manager.record.db).execute(query, self.id, self.manager.record.user_id)
        if result == 'DELETE 0':
            raise BadArgument('This quest does not exist anymore.')
        self.manager.cached.remove(self)


class CompletedQuest(NamedTuple):
    slot: QuestSlot
    refreshes_at: datetime.datetime


class ExpiredQuest(NamedTuple):
    slot: QuestSlot
    expired_at: datetime.datetime
    refreshes_at: datetime.datetime


class QuestSlots(NamedTuple):
    vote: QuestRecord | CompletedQuest
    recurring_easy: QuestRecord
    recurring_mid: QuestRecord
    recurring_hard: QuestRecord
    daily_1: QuestRecord | CompletedQuest | ExpiredQuest
    daily_2: QuestRecord | CompletedQuest | ExpiredQuest


class QuestManager:
    def __init__(self, record: UserRecord) -> None:
        self.record = record
        self.cached: deque[QuestRecord] = deque()
        self._pending_rerolls: dict[QuestSlot, int] = {}
        self._task = record.db.bot.loop.create_task(self.fetch())

    @property
    def all_active_quests(self) -> list[QuestRecord]:
        """Returns all active quests."""
        return [record for record in self.cached if record.is_active]

    def get_active_quest(self, template: QuestTemplate) -> QuestRecord | None:
        for record in self.cached:
            if record.quest.template is template and record.is_active:
                return record
        return None

    def get_active_quest_for_slot(self, slot: QuestSlot, /) -> QuestRecord | None:
        """Returns the first active quest of the specified type."""
        for record in self.cached:
            if record.quest.slot is slot and record.is_active:
                return record
        return None

    def get_most_recent_quest_for_slot(self, slot: QuestSlot, /) -> QuestRecord | None:
        """Returns the most recent quest of the specified type."""
        if active := self.get_active_quest_for_slot(slot):
            return active
        for record in self.cached:
            if record.quest.slot is slot:
                return record
        return None

    async def get_or_create_active_quest_for_slot(self, slot: QuestSlot, /) -> QuestRecord:
        """Returns an active quest of the specified type, creating it if necessary."""
        record = self.get_active_quest_for_slot(slot)
        if record is None:
            record = await self.generate_quest(slot)
        return record

    async def _register_quest(
        self,
        quest: Quest,
        *,
        expires_at: datetime.datetime | None = None,
        reroll_number: int = 0,
    ) -> QuestRecord:
        """Registers a new quest in the database."""
        query = """
                INSERT INTO quests (user_id, template_key, type, arg, extra, expires_at, reroll_number)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                RETURNING *;
                """
        record = await self.record.db.fetchrow(
            query,
            self.record.user_id,
            quest.template.key,
            quest.slot.value,
            quest.arg,
            quest.extra,
            expires_at,
            reroll_number,
        )
        record = QuestRecord.from_record(self, record)
        self.cached.appendleft(record)
        return record

    def get_quest_for_slot(self, slot: QuestSlot, /) -> QuestRecord | CompletedQuest | ExpiredQuest | None:
        """Returns the quest for the specified slot, or a datetime specifying when this quest should regenerate.

        Returns ``None`` if this slot has no quest at all, in which case one should be generated.
        """
        if record := self.get_active_quest_for_slot(slot):
            return record
        if slot is QuestSlot.vote:
            if self.record.last_dbl_vote is None:
                return None
            return CompletedQuest(slot, self.record.last_dbl_vote + datetime.timedelta(hours=12))
        if slot in (QuestSlot.daily_1, QuestSlot.daily_2):
            if record := self.get_most_recent_quest_for_slot(slot):
                if record.is_expired:
                    return ExpiredQuest(slot, record.expires_at, next_utc_midnight())
                if record.is_completed:
                    return CompletedQuest(slot, next_utc_midnight())
        return None

    async def refresh_daily_quest(self, slot: QuestSlot) -> QuestRecord | CompletedQuest | ExpiredQuest:
        """Similar to ``get_quest_for_slot`` but refreshes the quest if past expiry."""
        record = self.get_quest_for_slot(slot)
        if record is None or isinstance(record, QuestRecord) and record.is_expired:
            return await self.generate_quest(slot)

        if isinstance(record, CompletedQuest) and discord.utils.utcnow() > record.refreshes_at:
            return await self.generate_quest(slot)
        if isinstance(record, ExpiredQuest) and discord.utils.utcnow() > record.expired_at:
            return await self.generate_quest(slot)

        return record

    async def refresh_slots(self) -> QuestSlots:
        if not self.all_active_quests:
            await self.load_quests()

        vote = self.get_quest_for_slot(QuestSlot.vote)
        if vote is None or (
            isinstance(vote, CompletedQuest)
            and discord.utils.utcnow() > self.record.last_dbl_vote + datetime.timedelta(hours=12)
        ):
            vote = await self.generate_quest(QuestSlot.vote)

        return QuestSlots(
            vote=vote,
            recurring_easy=await self.get_or_create_active_quest_for_slot(QuestSlot.recurring_easy),
            recurring_mid=await self.get_or_create_active_quest_for_slot(QuestSlot.recurring_mid),
            recurring_hard=await self.get_or_create_active_quest_for_slot(QuestSlot.recurring_hard),
            daily_1=await self.refresh_daily_quest(QuestSlot.daily_1),
            daily_2=await self.refresh_daily_quest(QuestSlot.daily_2),
        )

    async def generate_quest(self, slot: QuestSlot) -> QuestRecord:
        """Creates and registers a new quest of the specified type."""
        # deduce a good template
        previous = self.get_most_recent_quest_for_slot(slot)
        if previous:
            base = previous.completed_at or previous.expires_at
        else:
            base = discord.utils.utcnow()

        if slot is QuestSlot.vote:
            template = QuestTemplates.vote
        else:
            exclude = set(q.quest.template.category for q in self.cached)
            if len(exclude) == len(QuestCategory):
                exclude = set(q.quest.template.category for q in self.all_active_quests)
            category = slot.get_random_category(exclude=exclude)
            available_templates = list(QuestTemplates.walk_templates(category))
            template = random.choice(available_templates)

        quest = await template.generate(slot, self.record)

        expiry = base
        now = discord.utils.utcnow()
        while expiry <= now:
            match slot:
                case QuestSlot.daily_1 | QuestSlot.daily_2:
                    expiry = next_utc_midnight(expiry)
                case QuestSlot.recurring_easy:
                    expiry += datetime.timedelta(hours=12)
                case QuestSlot.recurring_mid:
                    expiry += datetime.timedelta(days=2)
                case QuestSlot.recurring_hard:
                    expiry += datetime.timedelta(days=7)
                case _:
                    expiry = None
                    break

        rerolls = self._pending_rerolls.pop(slot, 0)
        record = await self._register_quest(quest, expires_at=expiry, reroll_number=rerolls)
        await template.setup(quest)
        return record

    async def load_quests(self) -> None:
        # If no recurring quests are found, create default ones
        for type in QuestSlot:
            await self.get_or_create_active_quest_for_slot(type)

    async def wait(self) -> Self:
        await _wait_until_loaded(self, self.fetch)
        return self

    async def fetch(self) -> None:
        await self.record.db.wait()
        query = 'SELECT * FROM quests WHERE user_id = $1 ORDER BY id DESC'
        records = await self.record.db.fetch(query, self.record.user_id)
        self.cached = deque(QuestRecord.from_record(self, record) for record in records)
        await self.refresh_slots()

    async def reset_rerolls(self) -> None:
        await self.wait()
        query = 'UPDATE quests SET reroll_number = 0 WHERE user_id = $1 AND reroll_number > 0'
        await self.record.db.execute(query, self.record.user_id)
        for quest in self.cached:
            quest.reroll_number = 0


class DiggingDrillState(IntEnum):
    idle = 0
    drilling = 1
    recharging = 2

    @property
    def is_idle(self) -> bool:
        return self is DiggingDrillState.idle

    @property
    def is_drilling(self) -> bool:
        return self is DiggingDrillState.drilling

    @property
    def is_recharging(self) -> bool:
        return self is DiggingDrillState.recharging


@dataclass
class DiggingDrillRecord:
    manager: DiggingDrillsManager
    drill_id: int
    total_exp: int
    skin: DrillSkin
    biome: Biome | None
    state: DiggingDrillState
    state_changed_at: datetime.datetime
    last_updated_hp_dealt_since_state_changed: int
    last_updated_battery_remaining: float  # minutes
    last_updated_at: datetime.datetime
    extra_hp_per_minute: int
    extra_battery_capacity: int  # minutes
    unlocked_skins: list[str]

    @classmethod
    def from_record(cls, manager: DiggingDrillsManager, record: asyncpg.Record) -> Self:
        return cls(
            manager=manager,
            drill_id=record['drill_id'],
            total_exp=record['exp'],
            skin=get_by_key(DrillSkins, record['skin']),
            biome=get_by_key(Biomes, record['biome']),
            state=DiggingDrillState(record['state']),
            state_changed_at=record['state_changed_at'],
            last_updated_hp_dealt_since_state_changed=record['last_updated_hp_dealt_since_state_changed'],
            last_updated_battery_remaining=record['last_updated_battery_remaining'],
            last_updated_at=record['last_updated_at'],
            extra_hp_per_minute=record['extra_hp_per_minute'],
            extra_battery_capacity=record['extra_battery_capacity'],
            unlocked_skins=record['unlocked_skins'],
        )

    @property
    def record(self) -> UserRecord:
        return self.manager.record

    @property
    def level_data(self) -> tuple[int, int, int]:
        return self.manager.DRILL_LEVELING_CURVE.compute_level(self.total_exp)

    @property
    def level(self) -> int:
        return self.level_data[0]

    @property
    def hp_per_minute(self) -> float:
        level = self.level
        base = (
            self.manager.BASE_HP_PER_MINUTE
            + 1.5 * level + 0.8 * level ** 1.5 + 0.03 * level * level
        )
        return self.skin.hp_multiplier * (
            base * (1 + self.record.prestige * 0.5) + self.extra_hp_per_minute
        )

    @property
    def battery_capacity(self) -> float:  # in minutes
        level = self.level
        base = (
            self.manager.BASE_BATTERY_CAPACITY
            + 4 * level + 0.75 * level ** 1.5 + 0.12 * level * level
        )
        return self.skin.battery_capacity_multiplier * (
            base * (1 + self.record.prestige * 0.5) + self.extra_battery_capacity
        )

    @property
    def current_biome(self) -> DiggingBiome | None:
        """Returns the current biome record this drill is active in, if any."""
        return self.manager.parent.biomes.get(self.biome)

    @staticmethod
    def _transform_record(record: asyncpg.Record) -> dict[str, Any]:
        base = pick(
            record, 'state_changed_at', 'last_updated_hp_dealt_since_state_changed',
            'last_updated_battery_remaining', 'last_updated_at',
            'extra_hp_per_minute', 'extra_battery_capacity', 'unlocked_skins', exp='total_exp',
        )
        base['skin'] = get_by_key(DrillSkins, record['skin'])
        base['biome'] = get_by_key(Biomes, record['biome']) if record['biome'] else None
        base['state'] = DiggingDrillState(record['state'])
        return base

    async def update(self, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        if 'skin' in kwargs and isinstance(kwargs['skin'], DrillSkin):
            kwargs['skin'] = kwargs['skin'].key
        if 'state' in kwargs and isinstance(kwargs['state'], DiggingDrillState):
            kwargs['state'] = kwargs['state'].value
        if 'biome' in kwargs and isinstance(kwargs['biome'], Biome):
            kwargs['biome'] = kwargs['biome'].key

        query = 'UPDATE dig_drills SET {0} WHERE user_id = $1 AND drill_id = $2 RETURNING *'.format(
            ', '.join(f'{k} = ${i}' for i, k in enumerate(kwargs, start=3))
        )
        record = await (connection or self.manager.record.db).fetchrow(
            query, self.record.user_id, self.drill_id, *kwargs.values()
        )
        self.__dict__.update(self._transform_record(record))

    async def place(self, biome: Biome, *, connection: asyncpg.Connection | None = None) -> None:
        if self.state is not DiggingDrillState.drilling:
            await self.set_state(DiggingDrillState.drilling, connection=connection)
        if self.biome is not biome:
            await self.update(biome=biome, connection=connection)

    async def set_state(self, state: DiggingDrillState, *, connection: asyncpg.Connection | None = None) -> None:
        if state is self.state:
            return

        await self.settle(connection=connection)
        if state.is_recharging:
            await self.manager.settle_charging(connection=connection)  # The others are about to charge slower

        previous_biome = self.current_biome
        if previous_biome and previous_biome.state:
            previous_biome.state.drills = [m for m in previous_biome.state.drills if m.drill is not self]

        await self.update(
            biome=self.biome if state is DiggingDrillState.drilling else None,
            state=state,
            state_changed_at=(now := discord.utils.utcnow()),
            last_updated_hp_dealt_since_state_changed=0,
            last_updated_battery_remaining=self.battery_minutes_remaining,
            last_updated_at=now,
            connection=connection,
        )
        if previous_biome:
            await previous_biome.save(connection=connection)

    async def settle(self, *, connection: asyncpg.Connection | None = None) -> None:
        """Locks in everything this drill has earned so far. This must be called before changing any of its stats."""
        if self.state.is_recharging:
            await self.manager.settle_charging(connection=connection)
        elif self.state.is_drilling and self.current_biome and self.current_biome.state:
            await self.current_biome.state.apply_drills(connection)
            await self.current_biome.save(connection=connection)

    def is_drilling_in(self, biome: Biome) -> bool:
        return self.state is DiggingDrillState.drilling and self.biome == biome

    async def recharge(self, *, connection: asyncpg.Connection | None = None) -> None:
        await self.set_state(DiggingDrillState.recharging, connection=connection)

    async def set_idle(self, *, connection: asyncpg.Connection | None = None) -> None:
        await self.set_state(DiggingDrillState.idle, connection=connection)

    async def save_progress(self, *, connection: asyncpg.Connection | None = None) -> None:
        # Unlike update(), this doesn't read the row back, as progress could have been made in the meantime
        await (connection or self.record.db).execute(
            """
            UPDATE dig_drills SET
                exp = $2,
                last_updated_hp_dealt_since_state_changed = $3,
                last_updated_battery_remaining = $4,
                last_updated_at = $5
            WHERE drill_id = $1
            """,
            self.drill_id,
            self.total_exp,
            self.last_updated_hp_dealt_since_state_changed,
            self.last_updated_battery_remaining,
            self.last_updated_at,
        )

    @property
    def _undealt_minutes(self) -> float:
        if self.state is not DiggingDrillState.drilling:
            return 0.0
        elapsed = (discord.utils.utcnow() - self.last_updated_at).total_seconds() / 60
        return max(0.0, min(elapsed, self.last_updated_battery_remaining))

    @property
    def missed_hp(self) -> int:
        """Returns the amount of HP that has been missed since the last update."""
        return int(self.hp_per_minute * self._undealt_minutes)

    def take_missed_hp(self) -> int:
        """Returns the HP missed since the last update and marks it as dealt.

        This is synchronous so that the same HP can never be dealt twice. Call `save_progress` afterwards.
        """
        if self.state is not DiggingDrillState.drilling:
            return 0

        minutes, hp = self._undealt_minutes, self.missed_hp
        if minutes >= self.last_updated_battery_remaining:
            self.last_updated_battery_remaining = 0.0
            self.last_updated_at = discord.utils.utcnow()
        else:
            minutes = hp / self.hp_per_minute  # The leftover fraction of 1 HP is carried over
            self.last_updated_battery_remaining -= minutes
            self.last_updated_at += datetime.timedelta(minutes=minutes)

        self.last_updated_hp_dealt_since_state_changed += hp
        return hp

    @property
    def battery_minutes_remaining(self) -> float:
        if self.state is DiggingDrillState.idle:
            return self.last_updated_battery_remaining

        elapsed_minutes = (discord.utils.utcnow() - self.last_updated_at).total_seconds() / 60
        if self.state is DiggingDrillState.recharging:
            return min(
                self.last_updated_battery_remaining + elapsed_minutes * self.manager.recharge_efficiency_per_drill,
                self.battery_capacity,
            )

        return max(0.0, self.last_updated_battery_remaining - elapsed_minutes)

    @property
    def battery_expires_at(self) -> datetime.datetime | None:
        """Returns the datetime when the battery will:

        - be empty, if active,
        - be fully charged, if recharging,
        - or None if idle.
        """
        if self.state is DiggingDrillState.idle:
            return None

        if self.state is DiggingDrillState.drilling:
            return discord.utils.utcnow() + datetime.timedelta(minutes=self.battery_minutes_remaining)

        remaining_minutes = self.battery_capacity - self.last_updated_battery_remaining
        return self.last_updated_at + datetime.timedelta(
            minutes=remaining_minutes / self.manager.recharge_efficiency_per_drill
        )

    @property
    def hp_dealt_since_state_changed(self) -> int:
        """Returns the amount of HP dealt since the last state change."""
        if self.state is DiggingDrillState.drilling:
            return self.last_updated_hp_dealt_since_state_changed + self.missed_hp
        return 0

    # Upgrades

    HP_UPGRADE_STEP: ClassVar[int] = 2  # HP per minute
    BATTERY_UPGRADE_STEP: ClassVar[int] = 10  # minutes
    MAX_UPGRADES: ClassVar[int] = 25  # per stat

    @staticmethod
    def _upgrade_price(count: int) -> Price:
        return Price(orbs=5 + 3 * count)

    @property
    def hp_upgrades(self) -> int:
        return self.extra_hp_per_minute // self.HP_UPGRADE_STEP

    @property
    def battery_upgrades(self) -> int:
        return self.extra_battery_capacity // self.BATTERY_UPGRADE_STEP

    @property
    def hp_upgrade_price(self) -> Price | None:
        """The price of the next upgrade, or None if this is maxed out."""
        return self._upgrade_price(self.hp_upgrades) if self.hp_upgrades < self.MAX_UPGRADES else None

    @property
    def battery_upgrade_price(self) -> Price | None:
        """The price of the next upgrade, or None if this is maxed out."""
        return self._upgrade_price(self.battery_upgrades) if self.battery_upgrades < self.MAX_UPGRADES else None

    async def upgrade_hp(self, *, connection: asyncpg.Connection | None = None) -> None:
        await self.settle(connection=connection)
        await self.update(extra_hp_per_minute=self.extra_hp_per_minute + self.HP_UPGRADE_STEP, connection=connection)

    async def upgrade_battery(self, *, connection: asyncpg.Connection | None = None) -> None:
        await self.settle(connection=connection)
        await self.update(
            extra_battery_capacity=self.extra_battery_capacity + self.BATTERY_UPGRADE_STEP, connection=connection,
        )

    def has_skin(self, skin: DrillSkin) -> bool:
        return skin is DrillSkins.standard or skin.key in self.unlocked_skins

    async def equip_skin(self, skin: DrillSkin, *, connection: asyncpg.Connection | None = None) -> None:
        """Equips a skin, unlocking it for this drill if necessary."""
        await self.settle(connection=connection)
        unlocked = self.unlocked_skins if self.has_skin(skin) else [*self.unlocked_skins, skin.key]
        await self.update(skin=skin, unlocked_skins=unlocked, connection=connection)
        if self.last_updated_battery_remaining > self.battery_capacity:
            await self.update(last_updated_battery_remaining=self.battery_capacity, connection=connection)


class DiggingDrillsManager:
    DRILL_LEVELING_CURVE = CubicCurve(0.25, 7.75, 42, 100, precision=20)
    BASE_HP_PER_MINUTE = 10
    BASE_BATTERY_CAPACITY = 60  # minutes

    def __init__(self, parent: DiggingManager) -> None:
        self.record = parent._record
        self.parent = parent
        self.cached: dict[int, DiggingDrillRecord] = {}
        self._task = asyncio.create_task(self.fetch())

    @property
    def recharge_efficiency(self) -> float:
        return self.record.data.get('drill_recharge_efficiency', 0.25)

    @property
    def recharging_drills(self) -> list[DiggingDrillRecord]:
        """Returns a list of drills that are currently recharging."""
        return [drill for drill in self.cached.values() if drill.state is DiggingDrillState.recharging]

    @property
    def recharging_count(self) -> int:
        return sum(drill.state is DiggingDrillState.recharging for drill in self.cached.values())

    @property
    def recharge_efficiency_per_drill(self) -> float:
        return self.recharge_efficiency / max(1, self.recharging_count)

    MAX_RECHARGE_EFFICIENCY = 1.0
    RECHARGE_EFFICIENCY_STEP = 0.05

    @property
    def recharge_upgrade_price(self) -> Price | None:
        """The price to upgrade the recharge efficiency, or None if this is maxed out."""
        if self.recharge_efficiency >= self.MAX_RECHARGE_EFFICIENCY - 0.001:
            return None
        return Price(orbs=25 + 15 * round((self.recharge_efficiency - 0.25) / self.RECHARGE_EFFICIENCY_STEP))

    async def upgrade_recharge_efficiency(self, *, connection: asyncpg.Connection | None = None) -> None:
        await self.settle_charging(connection=connection)
        await self.record.add(drill_recharge_efficiency=self.RECHARGE_EFFICIENCY_STEP, connection=connection)

    async def settle_charging(self, *, connection: asyncpg.Connection | None = None) -> None:
        """Locks in the battery and XP gained by every charging drill.

        The charging rate is shared between them, so this must be called before anything affects that rate.
        """
        now = discord.utils.utcnow()
        drills = self.recharging_drills
        for drill in drills:
            battery = drill.battery_minutes_remaining
            # Drills gain 1 XP for every 2 minutes spent charging
            minutes = (battery - drill.last_updated_battery_remaining) / self.recharge_efficiency_per_drill
            drill.total_exp += max(0, int(minutes / 2))
            drill.last_updated_battery_remaining = battery
            drill.last_updated_at = now

        for drill in drills:
            await drill.save_progress(connection=connection)

    @property
    def max_drills(self) -> int:
        return 2 + self.record.prestige

    @property
    def drill_price(self) -> Price:
        if not self.cached:
            return Price(coins=60_000)
        return Price(orbs=200 * len(self.cached))

    async def wait(self) -> Self:
        await _wait_until_loaded(self, self.fetch)
        return self

    async def refresh_drill_states(self) -> None:
        for drill in self.recharging_drills:
            if drill.battery_expires_at is None or drill.battery_expires_at > discord.utils.utcnow():
                continue

            await drill.set_idle()

    async def add_drill(self, *, connection: asyncpg.Connection | None = None) -> DiggingDrillRecord:
        await self.record.db.wait()
        query = 'INSERT INTO dig_drills (user_id, last_updated_battery_remaining) VALUES ($1, $2) RETURNING *'
        record = await (connection or self.record.db).fetchrow(
            query, self.record.user_id, self.BASE_BATTERY_CAPACITY,
        )
        drill = DiggingDrillRecord.from_record(self, record)
        self.cached[drill.drill_id] = drill
        return drill

    async def fetch(self) -> None:
        await self.record.db.wait()
        query = 'SELECT * FROM dig_drills WHERE user_id = $1'
        records = await self.record.db.fetch(query, self.record.user_id)
        self.cached = {r['drill_id']: DiggingDrillRecord.from_record(self, r) for r in records}
        await self.refresh_drill_states()


@dataclass
class DiggingBiome:
    manager: DiggingManager
    biome: Biome
    session_count: int
    deepest_dig: int
    last_session_start: datetime.datetime | None
    last_session_update: datetime.datetime
    _raw_state: RawDiggingState | None
    _state: DiggingState | None = None

    LOSSY_THRESHOLD: ClassVar[int] = 150  # Sessions with more rows than this are saved without out-of-view rows

    @property
    def state(self) -> DiggingState | None:
        if self._state is None and self.raw_state is not None:
            self._state = self.raw_state.upgrade(self.manager._record, biome=self.biome)
        return self._state

    @property
    def raw_state(self) -> RawDiggingState | None:
        return self._raw_state

    @raw_state.setter
    def raw_state(self, value: RawDiggingState | None) -> None:
        self._raw_state = value
        self._state = None

    @property
    def is_active(self) -> bool:
        return self.raw_state is not None

    @classmethod
    def from_record(cls, manager: DiggingManager, record: asyncpg.Record) -> Self:
        return cls(
            manager=manager,
            biome=get_by_key(Biomes, record['biome']),
            session_count=record['session_count'],
            deepest_dig=record['deepest_dig'],
            last_session_start=record.get('last_session_start'),
            last_session_update=record['last_session_update'],
            _raw_state=(
                RawDiggingState.from_bytes(record['last_session_state'])
                if record.get('last_session_state') else None
            ),
        )

    @property
    def active_drills(self) -> list[DiggingDrillRecord]:
        """Returns a list of active drills in this biome."""
        return [
            drill for drill in self.manager.drills.cached.values()
            if drill.biome == self.biome and drill.state is DiggingDrillState.drilling
        ]

    async def update(self, *, connection: asyncpg.Connection | None = None, **kwargs: Any) -> None:
        query = 'UPDATE dig_biomes SET {0} WHERE user_id = $1 AND biome = $2 RETURNING *'.format(
            ', '.join(f'{k} = ${i}' for i, k in enumerate(kwargs, start=3))
        )
        connection = connection or self.manager._record.db
        record = await connection.fetchrow(query, self.manager._record.user_id, self.biome.key, *kwargs.values())
        base = pick(
            record,
            'deepest_dig', 'session_count', 'last_session_start', 'last_session_update', 'last_session_state'
        )

        if 'last_session_state' in base:
            raw = base.pop('last_session_state')
            base['_raw_state'] = raw and RawDiggingState.from_bytes(raw)
            if raw is None:
                self._state = None

        self.__dict__.update(base)

    async def start(self) -> DiggingState:
        """Charges the biome's entry price, then starts a new digging session and returns the respective state."""
        record = self.manager._record
        state = DiggingState(record, biome=self.biome)
        await state.prepare()
        async with record.db.transaction(record) as conn:
            if self.biome.entry_price:
                await record.add(wallet=-self.biome.entry_price, connection=conn)
            await self.update(
                last_session_start=discord.utils.utcnow(),
                last_session_update=discord.utils.utcnow(),
                last_session_state=state.serialize().to_bytes(),
                connection=conn,
            )
        self._state = state
        return state

    async def save(self, *, connection: asyncpg.Connection | None = None) -> None:
        if not self.state:
            return

        # Copied first, as self.state could change during the update
        raw = self.state.serialize(lossy_grid=len(self.state.grid) > self.LOSSY_THRESHOLD).to_bytes()
        # The session could end while we are waiting for a connection. If that happens, it must not be saved again,
        # or else the user could continue a session which they have already received the rewards of.
        query = """
                UPDATE dig_biomes SET last_session_update = $3, last_session_state = $4
                WHERE user_id = $1 AND biome = $2 AND session_count = $5 AND last_session_state IS NOT NULL
                """
        record = self.manager._record
        await (connection or record.db).execute(
            query, record.user_id, self.biome.key, discord.utils.utcnow(), raw, self.session_count,
        )
        await self.manager.save_stamina(connection=connection)

    async def finish_session(self, *, connection: asyncpg.Connection | None = None) -> None:
        """Finishes the current digging session."""
        if not self.state:
            return

        deepest_dig = max(self.deepest_dig, self.state.depth)
        await self.update(
            connection=connection,
            session_count=self.session_count + 1,
            deepest_dig=deepest_dig,
            last_session_update=discord.utils.utcnow(),
            last_session_state=None,
        )
        await self.manager.save_stamina(connection=connection)


class DiggingManager:
    RAILGUN_CURVE = PolynomialCurve(coefficients=[2.3, 2.2, 0.5], powers=[0, 1, 1.4], precision=1)

    def __init__(self, record: UserRecord) -> None:
        self._record = record
        self.drills: DiggingDrillsManager = DiggingDrillsManager(self)
        self.biomes: dict[Biome, DiggingBiome] = {}
        self._stamina: float | None = record.data.get('dig_stamina')  # None = full
        self._stamina_updated_at: datetime.datetime | None = record.data.get('dig_stamina_updated_at')
        self._task = asyncio.create_task(self.fetch())

    # Stamina is shared between all biomes. This takes as long to refill as the cooldown of /dig used to be.
    STAMINA_REFILL_TIME = datetime.timedelta(minutes=4)

    @property
    def max_stamina(self) -> int:
        base = 100 + 20 * self._record.prestige
        pets = self._record.pet_manager
        if armadillo := pets.get_active_pet(Pets.armadillo):
            base += armadillo.level + 1
        if tiger := pets.get_active_pet(Pets.tiger):
            base += tiger.level * 2 + 2
        return base

    @property
    def _exact_stamina(self) -> float:
        maximum = self.max_stamina
        if self._stamina is None or self._stamina_updated_at is None:
            return maximum
        elapsed = discord.utils.utcnow() - self._stamina_updated_at
        return min(maximum, self._stamina + maximum * (elapsed / self.STAMINA_REFILL_TIME))

    @property
    def stamina(self) -> int:
        return int(self._exact_stamina)

    @property
    def stamina_full_at(self) -> datetime.datetime:
        missing = 1 - self._exact_stamina / self.max_stamina
        return discord.utils.utcnow() + self.STAMINA_REFILL_TIME * missing

    def use_stamina(self, amount: int = 1) -> None:
        """Uses stamina without saving it, which is done along with the digging session."""
        self._stamina = max(0.0, self._exact_stamina - amount)
        self._stamina_updated_at = discord.utils.utcnow()

    async def save_stamina(self, *, connection: asyncpg.Connection | None = None) -> None:
        if self._stamina is not None:
            await self._record.update(
                dig_stamina=self._stamina, dig_stamina_updated_at=self._stamina_updated_at, connection=connection,
            )

    @property
    def dynamite_power(self) -> int:
        """Returns the HP dealt by dynamite to directly neighboring cells"""
        return round((10 + 0.25 * self._record.level) * (1 + 0.5 * self._record.prestige))

    @property
    def railgun_power_orbs(self) -> int | None:
        """Returns the number of orbs consumed for progressing the railgun power stat"""
        return self._record.data.get('dig_railgun_power_orbs')

    @property
    def railgun_power_level_data(self) -> tuple[int, int, int]:
        return self.RAILGUN_CURVE.compute_level(self.railgun_power_orbs)

    def compute_railgun_power(self, level: int | None = None) -> int:
        if level is None:
            level, _, _ = self.railgun_power_level_data
        return round(30 + 2 * level ** 1.5 + 0.25 * level * level)  # 30 + 2x^1.5 + 0.25x^2

    @property
    def railgun_power(self) -> int:
        """Returns the power (HP per use) of the railgun based on `railgun_power_orbs`"""
        return self.compute_railgun_power()

    @property
    def railgun_cooldown_orbs(self) -> int | None:
        """Returns the number of orbs consumed for progressing the cooldown stat"""
        return self._record.data.get('dig_railgun_cooldown_orbs')

    @property
    def railgun_cooldown_level_data(self) -> tuple[int, int, int]:
        return self.RAILGUN_CURVE.compute_level(self.railgun_cooldown_orbs)

    def compute_railgun_cooldown(self, level: int | None = None) -> datetime.timedelta:
        if level is None:
            level, _, _ = self.railgun_cooldown_level_data
        seconds = 3600 / (level + 1) ** 0.6  # 3600 / (x+1)^0.6
        return datetime.timedelta(seconds=seconds)

    @property
    def railgun_cooldown(self) -> datetime.timedelta:
        """Returns the cooldown of the railgun based on `railgun_cooldown_orbs`"""
        return self.compute_railgun_cooldown()

    @property
    def railgun_cooldown_expires_at(self) -> datetime.datetime | None:
        return self._record.railgun_expiry

    @property
    def railgun_unlocked(self) -> bool:
        return self.railgun_power_orbs is not None and self.railgun_cooldown_orbs is not None

    @property
    def railgun_available(self) -> bool:
        """Returns whether the railgun is available to use."""
        if not self.railgun_unlocked:
            return False
        return self.railgun_cooldown_expires_at is None or discord.utils.utcnow() > self.railgun_cooldown_expires_at

    @property
    def default_biome(self) -> Biome:
        biome = get_by_key(Biomes, self._record.data['dig_default_biome'])
        return biome if biome in self.biomes else Biomes.backyard  # only unlocked biomes can be dug in

    async def wait(self) -> Self:
        await _wait_until_loaded(self, self.fetch)
        return self

    async def wait_for_dependencies(self) -> Self:
        await self._record.inventory_manager.wait()
        await self._record.pet_manager.wait()
        await self._record.quest_manager.wait()
        return await self.wait()

    async def apply_drills(self) -> None:
        """Applies and saves the work drills have done, as this is otherwise only done while a session is open."""
        for biome in list(self.biomes.values()):
            if not biome.active_drills or biome.state is None or biome.state.surfaced:
                continue
            async with self._record.db.acquire() as conn:
                await biome.state.apply_drills(conn)
                await biome.save(connection=conn)

    async def add_biome(self, biome: Biome, *, connection: asyncpg.Connection | None = None) -> DiggingBiome:
        """Adds a new biome to the user's digging biomes, or returns the existing record if it exists."""
        if biome in self.biomes:
            return self.biomes[biome]

        query = 'INSERT INTO dig_biomes (user_id, biome) VALUES ($1, $2) RETURNING *;'
        record = await (connection or self._record.db).fetchrow(query, self._record.user_id, biome.key)
        self.biomes[biome] = biome_record = DiggingBiome.from_record(self, record)
        return biome_record

    async def fetch(self) -> None:
        await self.drills.wait()
        query = "SELECT * FROM dig_biomes WHERE user_id = $1"
        records = await self._record.db.fetch(query, self._record.user_id)
        self.biomes = {
            get_by_key(Biomes, record['biome']): DiggingBiome.from_record(self, record)
            for record in records
        }
        await self.add_biome(Biomes.backyard)

        # Drills could previously be placed right after a session ended, which nothing would ever recall
        for drill in list(self.drills.cached.values()):
            if drill.state.is_drilling and not (drill.current_biome and drill.current_biome.is_active):
                await drill.recharge()


class OpenBet:
    """Coins which were taken from a user for a game that hasn't ended yet.

    These are stored until the bet is settled, so that they can be given back if the bot stops in the meantime.
    """

    def __init__(self, record: UserRecord, bet_id: int, amount: int) -> None:
        self.record: UserRecord = record
        self.id: int = bet_id
        self.amount: int = amount
        self.settled: bool = False

    async def settle(self, payout: int = 0, *, next_bet: int = 0) -> OpenBet | None:
        """Ends the bet and pays out the given amount of coins. This can only be done once.

        If ``next_bet`` is set, then that amount is taken for another bet at the same time, which is returned.
        """
        if self.settled:
            raise RuntimeError(f'bet {self.id} was already settled')
        self.settled = True

        reopened = None
        try:
            async with self.record.db.transaction(self.record) as conn:
                if not await conn.fetchval('DELETE FROM open_bets WHERE id = $1 RETURNING TRUE', self.id):
                    raise RuntimeError(f'bet {self.id} was already settled or refunded')
                if payout != next_bet:
                    await self.record.add(wallet=payout - next_bet, connection=conn)
                if next_bet:
                    query = 'INSERT INTO open_bets (user_id, amount) VALUES ($1, $2) RETURNING id'
                    reopened = await conn.fetchval(query, self.record.user_id, next_bet)
        except BaseException:
            self.settled = False
            raise
        return OpenBet(self.record, reopened, next_bet) if next_bet else None

    async def raise_by(self, amount: int) -> bool:
        """Takes more coins for the same bet. Returns ``False`` without taking them if it was already settled."""
        async with self.record.db.transaction(self.record) as conn:
            query = 'UPDATE open_bets SET amount = amount + $2 WHERE id = $1 RETURNING TRUE'
            if not await conn.fetchval(query, self.id, amount):
                return False
            await self.record.add(wallet=-amount, connection=conn)
        self.amount += amount
        return True

    async def set_refund(self, amount: int) -> None:
        """Changes how much is given back if the bot stops, e.g. because some of it was already lost."""
        await self.record.db.execute('UPDATE open_bets SET amount = $2 WHERE id = $1', self.id, amount)


class UserPremiumType(IntEnum):
    none = 0
    silver = 1
    gold = 2

    @property
    def is_premium(self) -> bool:
        return self is not self.none

    @property
    def emoji(self) -> str:
        match self:
            case UserPremiumType.silver:
                return Emojis.Subscriptions.coined_silver
            case UserPremiumType.gold:
                return Emojis.Subscriptions.coined_gold
            case _:
                return ''

    def __bool__(self) -> bool:
        return self.is_premium


class GuildPremiumType(IntEnum):
    none = 0
    premium = 1

    @property
    def is_premium(self) -> bool:
        return self is not self.none

    @property
    def emoji(self) -> str:
        if not self:
            return ''
        return Emojis.Subscriptions.coined_premium

    def __bool__(self) -> bool:
        return self.is_premium


class WordTrapMode(StrEnum):
    agreement = 'agreement'
    surprise = 'surprise'
    off = 'off'


class UserRecord(BaseRecord):
    """Stores data about a user."""

    ALCOHOL_ACTIVE_DURATION = datetime.timedelta(hours=2)
    LEVELING_CURVE = CubicCurve.default()

    ORB_BUY_PRICE = 5_000  # coins per orb
    ORB_SELL_PRICE = 2_000

    def __init__(self, user_id: int, *, db: Database) -> None:
        self.db: Database = db
        self.user_id: int = user_id
        self.data: dict[str, Any] = {}

        self.history: list[tuple[datetime.datetime, UserHistoryEntry]] = []  # Experimental
        self.__history_fetched: bool = False

        self.__inventory_manager: InventoryManager | None = None
        self.__notifications_manager: NotificationsManager | None = None
        self.__cooldown_manager: CooldownManager | None = None
        self.__skill_manager: SkillManager | None = None
        self.__crop_manager: CropManager | None = None
        self.__pet_manager: PetManager | None = None
        self.__quest_manager: QuestManager | None = None
        self.__digging_manager: DiggingManager | None = None

    def __repr__(self) -> str:
        return f'<UserRecord user_id={self.user_id}>'

    async def update_history(self, connection: asyncpg.Connection) -> None:
        if self.history:
            _, previous = self.history[-1]
            # Prevent a useless duplicate entry
            if previous.wallet == self.wallet and previous.total == self.total_coins:
                return

        query = 'INSERT INTO user_coins_graph_data (user_id, wallet, total) VALUES ($1, $2, $3) RETURNING *;'
        record = await connection.fetchrow(query, self.user_id, self.wallet, self.total_coins)
        self.history.append((record['timestamp'], UserHistoryEntry.from_record(record)))

    async def fetch(self) -> UserRecord:
        await self.db.wait()
        query = """
                INSERT INTO users (user_id) VALUES ($1) 
                ON CONFLICT (user_id) DO UPDATE SET user_id = $1 -- useless upsert
                RETURNING *;
                """

        async with self.db.acquire() as conn:
            self.data.update(await conn.fetchrow(query, self.user_id))  # TODO: Welcome user if new
            await self.fetch_history(connection=conn)

        await self.pet_manager.wait()  # required for multipliers
        return self

    async def preload(self) -> Self:
        """Loads everything which could be needed for giving or taking something.

        Do this before acquiring a connection. Loading requires a connection as well, so if enough users did that while
        already holding one, then all of them would wait for each other.
        """
        await self.inventory_manager.wait()
        await self.notifications_manager.wait()
        await self.pet_manager.wait()
        try:
            await self.quest_manager.wait()
        except Exception:  # most things work without quests
            log.exception('Failed to load quests of user %s', self.user_id)
        return self

    async def place_bet(self, amount: int) -> OpenBet:
        """Takes a bet for a game which will end later. It is given back if the bot stops before that."""
        async with self.db.transaction(self) as conn:
            await self.add(wallet=-amount, connection=conn)
            query = 'INSERT INTO open_bets (user_id, amount) VALUES ($1, $2) RETURNING id'
            bet_id = await conn.fetchval(query, self.user_id, amount)
        return OpenBet(self, bet_id, amount)

    async def reload(self, *, connection: asyncpg.Connection) -> None:
        """Replaces cached coins and items with what is actually stored in the database."""
        self.data.update(await connection.fetchrow('SELECT * FROM users WHERE user_id = $1', self.user_id))
        if self.__inventory_manager is not None:
            await self.__inventory_manager.wait()
            await self.__inventory_manager.fetch_items(connection=connection)

    async def fetch_history(self, connection: asyncpg.Connection) -> None:
        self.__history_fetched = True
        self.history = [
            (record['timestamp'], UserHistoryEntry.from_record(record))
            for record in await connection.fetch(
                'SELECT * FROM user_coins_graph_data WHERE user_id = $1 ORDER BY timestamp',
                self.user_id,
            )
        ]
        if not self.history:
            await self.update_history(connection=connection)

    async def fetch_if_necessary(self) -> UserRecord:
        if not len(self.data):
            await self.fetch()

        if not self.__history_fetched:
            async with self.db.acquire() as conn:
                await self.fetch_history(connection=conn)

        return self

    async def _update(
        self,
        key: Callable[[tuple[int, str]], str],
        values: dict[str, Any],
        *,
        connection: asyncpg.Connection | None = None,
    ) -> UserRecord:
        query = "/**/ UPDATE users SET {} WHERE user_id = $1 RETURNING *;"  # prevent language injection with /**/
        actual_conn = await self.db.acquire() if connection is None else connection

        # noinspection PyTypeChecker
        try:
            self.data.update(
                await actual_conn.fetchrow(
                    query.format(', '.join(map(key, enumerate(values.keys(), start=2)))),
                    self.user_id,
                    *values.values(),
                ),
            )
            await self.update_history(connection=actual_conn)
        except asyncpg.CheckViolationError as exc:
            raise InsufficientFunds from exc
        finally:
            if connection is None:
                await self.db.release(actual_conn)
        return self

    async def add_coins(
        self,
        coins: int,
        /,
        *,
        ctx: Context | None = None,
        multiplier: float | None = None,
        is_profit: bool = True,
        connection: asyncpg.Connection | None = None,
    ) -> int:
        """Adds coins including applying multipliers. Returns the amount of coins added."""
        multiplier = multiplier or self.coin_multiplier_in_ctx(ctx)
        coins = round(coins * multiplier) if coins > 0 else coins
        await self.add(wallet=coins, connection=connection)

        quests = await self.quest_manager.wait()
        if is_profit:
            if entry := quests.get_active_quest(QuestTemplates.earn_coins):
                await entry.add_progress(coins, connection=connection)

        return coins

    async def add_exp(
        self, exp: int, /, *, ctx: Context | None = None, connection: asyncpg.Connection | None = None,
    ) -> bool:
        """Return whether the user has leveled up."""
        old = self.level
        multiplier = self.exp_multiplier_in_ctx(ctx)
        exp = round(exp * multiplier)
        await self.add(exp=exp, connection=connection)

        if self.level > old:
            rewards = Reward(
                orbs=sum(max(5, level) for level in range(old + 1, self.level + 1))
            )
            for milestone, reward in LEVEL_REWARDS.items():
                if self.last_level_reward < milestone <= self.level:
                    rewards += reward

            await rewards.apply(self, connection=connection)
            await self.update(last_level_reward=self.level, connection=connection)

            await self.notifications_manager.add_notification(
                NotificationData.LevelUp(level=self.level, **rewards.to_notification_data_kwargs()),
                connection=connection,
            )
            return True

        return False

    async def add_bank_space(
        self, space: int, *, connection: asyncpg.Connection | None = None,
    ) -> int:
        """Adds bank space to the user, considering multipliers."""
        added = round(space * self.bank_space_growth_multiplier)
        await self.add(max_bank=added, connection=connection)
        return added

    async def add_random_bank_space(
        self,
        minimum: int,
        maximum: int,
        *,
        chance: float = 1,
        connection: asyncpg.Connection | None = None,
    ) -> int:
        if random.random() > chance:
            return 0

        return await self.add_bank_space(
            space=random.randint(minimum, maximum),
            connection=connection,
        )

    async def add_random_exp(
        self, minimum: int, maximum: int, *, chance: float = 1,
        ctx: Context | None = None, connection: asyncpg.Connection | None = None,
    ) -> int:
        if random.random() > chance:
            return 0

        amount = random.randint(minimum, maximum)
        await self.add_exp(amount, ctx=ctx, connection=connection)
        return amount

    async def make_dead(self, *, reason: str | None = None, connection: asyncpg.Connection | None = None) -> None:
        inventory = await self.inventory_manager.wait()
        quantity = inventory.cached.quantity_of('lifesaver')
        if quantity > 0:
            await inventory.add_item('lifesaver', -1, connection=connection)

            await self.notifications_manager.add_notification(
                NotificationData.NearDeath(reason=reason, remaining=quantity - 1),
                connection=connection,
            )
            return

        old = self.wallet
        await self.update(wallet=0, connection=connection)

        available = [(key, value) for key, value in inventory.cached.items() if value]
        if not len(available):
            item, quantity = None, 0
        else:
            item, quantity = random.choice(available)
            await inventory.add_item(item, -quantity, connection=connection)

        await self.notifications_manager.add_notification(
            NotificationData.Death(reason=reason, coins_lost=old, item_lost=item and item.key, quantity_lost=quantity),
            connection=connection,
        )

    async def regenerate_token(self) -> str:
        token = secrets.token_urlsafe(32)
        await self.update(token=token)
        return token

    async def get_or_generate_token(self) -> str:
        if not self.data.get('token'):
            return await self.regenerate_token()
        return self.data['token']

    @property
    def sanitized_data(self) -> dict[str, Any]:
        """Returns a sanitized copy of the data"""
        blacklisted = {'token', 'email'}
        return {k: v for k, v in self.data.items() if k not in blacklisted}

    @property
    def wallet(self) -> int:
        return self.data['wallet']

    @property
    def bank(self) -> int:
        return self.data['bank']

    @property
    def max_bank(self) -> int:
        return self.data['max_bank']

    @property
    def bank_ratio(self) -> float:
        return self.max_bank and self.bank / self.max_bank

    @property
    def total_coins(self) -> int:
        return self.wallet + self.bank

    @property
    def total_exp(self) -> int:
        return self.data['exp']

    @property
    def level_data(self) -> tuple[int, int, int]:
        return self.LEVELING_CURVE.compute_level(self.total_exp)

    @property
    def level(self) -> int:
        return self.level_data[0]

    @property
    def exp(self) -> int:
        return self.level_data[1]

    @property
    def exp_requirement(self) -> int:
        return self.level_data[2]

    @property
    def orbs(self) -> int:
        return self.data['orbs']

    @property
    def orb_exchange_limit(self) -> int:
        """How many orbs can be bought per day. Just as many can be sold."""
        return 100 + 50 * self.prestige

    @property
    def _exchanged_orbs_today(self) -> bool:
        return self.data['orb_exchange_date'] == discord.utils.utcnow().date()

    @property
    def orbs_buyable_today(self) -> int:
        return max(0, self.orb_exchange_limit - (self.data['orbs_bought'] if self._exchanged_orbs_today else 0))

    @property
    def orbs_sellable_today(self) -> int:
        return max(0, self.orb_exchange_limit - (self.data['orbs_sold'] if self._exchanged_orbs_today else 0))

    async def exchange_orbs(self, *, bought: int = 0, sold: int = 0) -> int:
        """Buys orbs with coins, or sells orbs for coins. Returns the change in coins.

        The limits are checked by the same query which moves the orbs, so they can't be bypassed by being quick.
        """
        coins = sold * self.ORB_SELL_PRICE - bought * self.ORB_BUY_PRICE
        query = """
                UPDATE users
                SET wallet = wallet + $2,
                    orbs = orbs + $3 - $4,
                    orbs_bought = $3 + CASE WHEN orb_exchange_date = $5 THEN orbs_bought ELSE 0 END,
                    orbs_sold = $4 + CASE WHEN orb_exchange_date = $5 THEN orbs_sold ELSE 0 END,
                    orb_exchange_date = $5
                WHERE user_id = $1
                    AND $3 + CASE WHEN orb_exchange_date = $5 THEN orbs_bought ELSE 0 END <= $6
                    AND $4 + CASE WHEN orb_exchange_date = $5 THEN orbs_sold ELSE 0 END <= $6
                RETURNING *;
                """
        async with self.db.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    query, self.user_id, coins, bought, sold, discord.utils.utcnow().date(), self.orb_exchange_limit,
                )
            except asyncpg.CheckViolationError as exc:
                raise InsufficientFunds from exc
            if row is None:
                raise BadArgument('That is more orbs than you can exchange today.')

            self.data.update(row)
            await self.update_history(connection=conn)
        return coins

    @property
    def tickets(self) -> int:
        return self.data['tickets']

    @property
    def quest_pass_tier_data(self) -> tuple[int, int, int]:
        return QUEST_PASS_CURVE.compute_level(self.tickets)

    @property
    def base_exp_multiplier(self) -> float:
        return self.data['exp_multiplier']

    @property
    def _cigarette_active(self) -> bool:
        return self.cigarette_expiry and self.cigarette_expiry > discord.utils.utcnow()

    def walk_exp_multipliers(self, ctx: Context | None = None) -> Generator[Multiplier, Any, Any]:
        yield from self._walk_exp_multipliers(ctx)

        if discord.utils.utcnow() < HOLIDAY_ENDS_AT:  # last, so that it doubles everything above
            yield Multiplier(
                HOLIDAY_EXP_MULTIPLIER, '\U0001f384 Happy Holidays!',
                expires_at=HOLIDAY_ENDS_AT, stack_type=StackType.multiplicative,
            )

    def _walk_exp_multipliers(self, ctx: Context | None = None) -> Generator[Multiplier, Any, Any]:
        yield Multiplier(
            self.base_exp_multiplier,
            'Base Multiplier',
            description='accumulated from using items like cheese',
        )
        yield Multiplier(self.prestige * 0.25, f'{Emojis.get_prestige_emoji(self.prestige)} Prestige {self.prestige}')

        if self._cigarette_active:
            yield Multiplier(2, f'{Items.cigarette.emoji} Cigarette', expires_at=self.cigarette_expiry)

        if quantity := self.inventory_manager.cached.quantity_of(trophy := Items.voting_trophy):
            yield Multiplier(0.15 * quantity, f'{trophy.get_sentence_chunk(quantity, bold=False)} in inventory')

        pets = self.pet_manager
        if cat := pets.get_active_pet(Pets.cat):
            level = cat.level  # Somewhat expensive to calculate, store it first
            yield Multiplier(0.008 + level * 0.004, f'{Pets.cat.display} (Level {level})')

        if bunny := pets.get_active_pet(Pets.bunny):
            level = bunny.level
            yield Multiplier(0.01 + level * 0.005, f'{Pets.bunny.display} (Level {level})')

        if duck := pets.get_active_pet(Pets.duck):
            level = duck.level
            yield Multiplier(0.01 + level * 0.003, f'{Pets.duck.display} (Level {level})')

        if cow := pets.get_active_pet(Pets.cow):
            level = cow.level
            yield Multiplier(0.02 + level * 0.006, f'{Pets.cow.display} (Level {level})')

        if tortoise := pets.get_active_pet(Pets.tortoise):
            level = tortoise.level
            yield Multiplier(0.02 + level * 0.005, f'{Pets.tortoise.display} (Level {level})')

        if armadillo := pets.get_active_pet(Pets.armadillo):
            level = armadillo.level
            yield Multiplier(0.02 + level * 0.006, f'{Pets.armadillo.display} (Level {level})')

        subs = Emojis.Subscriptions
        if ctx is not None and ctx.guild is not None:
            if ctx.interaction and not ctx.interaction.is_guild_integration():
                return

            if sum(not m.bot for m in ctx.guild.members) > 50:
                yield Multiplier(0.25, 'Large Server', is_global=False)

            if ctx.guild.id in multiplier_guilds:
                yield Multiplier(0.5, ctx.guild.name, is_global=False)

            if self.db.get_guild_record(ctx.guild.id, fetch=False).premium_type is GuildPremiumType.premium:
                yield Multiplier(
                    2, f'{subs.coined_premium} Premium Server',
                    stack_type=StackType.multiplicative, is_global=False,
                )

        if self.premium_type is UserPremiumType.gold:
            yield Multiplier(3, f'{subs.coined_gold} Coined Gold', stack_type=StackType.multiplicative)
        elif self.premium_type is UserPremiumType.silver:
            yield Multiplier(2, f'{subs.coined_silver} Coined Silver', stack_type=StackType.multiplicative)


    @property
    def global_exp_multiplier(self) -> float:
        return self.exp_multiplier_in_ctx(None)

    def exp_multiplier_in_ctx(self, ctx: Context | None = None) -> float:
        return aggregate_multipliers(self.walk_exp_multipliers(ctx))

    def walk_coin_multipliers(self, ctx: Context | None = None) -> Generator[Multiplier, Any, Any]:
        yield Multiplier(self.prestige * 0.25, f'{Emojis.get_prestige_emoji(self.prestige)} Prestige {self.prestige}')

        if self.alcohol_expiry is not None:
            yield Multiplier(0.25, f'{Items.alcohol.emoji} Alcohol', expires_at=self.alcohol_expiry)
        if self._cigarette_active:
            yield Multiplier(0.25, f'{Items.cigarette.emoji} Cigarette', expires_at=self.cigarette_expiry)

        pets = self.pet_manager
        if bird := pets.get_active_pet(Pets.bird):
            level = bird.level
            yield Multiplier(0.01 + level * 0.004, f'{Pets.bird.display} (Level {level})')

        if panda := pets.get_active_pet(Pets.panda):
            level = panda.level
            yield Multiplier(0.02 + level * 0.01, f'{Pets.panda.display} (Level {level})')

        if fox := pets.get_active_pet(Pets.fox):
            level = fox.level
            yield Multiplier(0.05 + level * 0.01, f'{Pets.fox.display} (Level {level})')

        if weasel := pets.get_active_pet(Pets.weasel):
            level = weasel.level
            yield Multiplier(0.01 + level * 0.005, f'{Pets.weasel.display} (Level {level})')

        if jaguar := pets.get_active_pet(Pets.jaguar):
            level = jaguar.level
            yield Multiplier(0.05 + level * 0.01, f'{Pets.jaguar.display} (Level {level})')

        if tiger := pets.get_active_pet(Pets.tiger):
            level = tiger.level
            yield Multiplier(0.08 + level * 0.015, f'{Pets.tiger.display} (Level {level})')

        subs = Emojis.Subscriptions
        if ctx is not None and ctx.guild is not None:
            if ctx.interaction and not ctx.interaction.is_guild_integration():
                return

            if self.db.get_guild_record(ctx.guild.id, fetch=False).premium_type is GuildPremiumType.premium:
                yield Multiplier(
                    1.25, f'{subs.coined_premium} Premium Server',
                    stack_type=StackType.multiplicative, is_global=False,
                )

        if self.premium_type is UserPremiumType.gold:
            yield Multiplier(2, f'{subs.coined_gold} Coined Gold', stack_type=StackType.multiplicative)
        elif self.premium_type is UserPremiumType.silver:
            yield Multiplier(1.5, f'{subs.coined_silver} Coined Silver', stack_type=StackType.multiplicative)

    @property
    def global_coin_multiplier(self) -> float:
        return self.coin_multiplier_in_ctx(None)

    def coin_multiplier_in_ctx(self, ctx: Context | None = None) -> float:
        return aggregate_multipliers(self.walk_coin_multipliers(ctx))

    def walk_bank_space_growth_multipliers(self) -> Generator[Multiplier, Any, Any]:
        yield Multiplier(self.prestige * 0.5, f'{Emojis.get_prestige_emoji(self.prestige)} Prestige {self.prestige}')

        if fox := self.pet_manager.get_active_pet(Pets.fox):
            level = fox.level
            yield Multiplier(0.02 + level * 0.01, f'{Pets.fox.display} (Level {level})')

    @property
    def bank_space_growth_multiplier(self) -> float:
        return aggregate_multipliers(self.walk_bank_space_growth_multipliers())

    @property
    def prestige(self) -> int:
        return self.data['prestige']

    @property
    def padlock_active(self) -> bool:
        return self.data['padlock_active']

    @property
    def last_alcohol_usage(self) -> datetime.datetime | None:
        return self.data.get('last_alcohol_usage')

    @property
    def alcohol_expiry(self) -> datetime.datetime | None:
        removed_at = self.data.get('alcohol_removed_at')
        if self.last_alcohol_usage is None or removed_at and removed_at >= self.last_alcohol_usage:
            return None

        elapsed = discord.utils.utcnow() - self.last_alcohol_usage
        if elapsed > self.ALCOHOL_ACTIVE_DURATION:
            return None
        return self.last_alcohol_usage + self.ALCOHOL_ACTIVE_DURATION

    @property
    def unread_notifications(self) -> int:
        return self.data['unread_notifications']

    @property
    def daily_streak(self) -> int:
        return self.data['daily_streak']

    @property
    def weekly_streak(self) -> int:
        return self.data['weekly_streak']

    @property
    def dm_notifications(self) -> bool:
        return self.data['dm_notifications']

    @property
    def anonymous_mode(self) -> bool:
        return self.data['anonymous_mode']

    @property
    def hide_partnerships(self) -> bool:
        return self.data['hide_partnerships']

    @property
    def hide_tips(self) -> bool:
        return self.data['hide_tips']

    @property
    def block_word_traps(self) -> bool:
        return self.data['block_word_traps']

    @property
    def max_equipped_pets(self) -> int:
        return self.data['max_equipped_pets']

    @property
    def pet_operations(self) -> int:
        return self.data['pet_operations']

    @property
    def pet_operations_cooldown_start(self) -> datetime.datetime:
        return self.data['pet_operations_cooldown_start']

    @property
    def last_dbl_vote(self) -> datetime.datetime:
        return self.data['last_dbl_vote']

    @property
    def total_votes(self) -> int:
        return self.data['total_votes']

    @property
    def votes_this_month(self) -> int:
        return self.data['votes_this_month']

    @property
    def deepest_dig(self) -> int:
        return self.data['deepest_dig']

    @property
    def job(self) -> JobProvider | None:
        if self.data.get('job') is None:
            return None
        return JobProvider(self)

    @property
    def job_switch_cooldown_expiry(self) -> datetime.datetime:
        return self.data['job_switch_cooldown_expires_at']

    @property
    def work_experience(self) -> int:
        return self.data['work_experience']

    @property
    def iq(self) -> int:
        return self.data['iq']

    @property
    def battle_hp(self) -> int:
        return self.data['battle_hp']

    @property
    def battle_stamina(self) -> int:
        return self.data['battle_stamina']

    @property
    def cigarette_expiry(self) -> datetime.datetime:
        return self.data['cigarette_expiry']

    @property
    def last_level_reward(self) -> int:
        return self.data['last_level_reward']

    @property
    def equipped_backpack(self) -> Backpack:
        return get_by_key(Backpacks, self.data['backpack'])

    @property
    def unlocked_backpacks(self) -> list[Backpack]:
        out = [get_by_key(Backpacks, b) for b in self.data['unlocked_backpacks']]
        if Backpacks.standard_backpack not in out:
            out.append(Backpacks.standard_backpack)
        return out

    @property
    def railgun_expiry(self) -> datetime.datetime | None:
        return self.data.get('dig_railgun_cooldown_expires_at')

    @property
    def wheel_resets_at(self) -> datetime.datetime | None:
        return self.data['wheel_resets_at']

    @property
    def wheel_spins_this_cycle(self) -> int:
        return self.data['wheel_spins_this_cycle']

    @property
    def redeemed_vote_wheel_spin(self) -> bool:
        return self.data['redeemed_vote_wheel_spin']

    @property
    def wheel_rewards(self) -> list[Reward] | None:
        if rewards := self.data.get('wheel_rewards'):
            return [Reward.from_db_wheel(r) for r in rewards]

    async def set_wheel_rewards(self, rewards: list[Reward]) -> None:
        await self.update(wheel_rewards=[reward.to_db_wheel() for reward in rewards])

    @property
    def quest_rerolls_remaining(self) -> int:
        return self.data['quest_rerolls_remaining']

    @property
    def last_quest_reroll_update(self) -> datetime.datetime | None:
        return self.data['last_quest_reroll_update']

    async def update_quest_rerolls_remaining(self) -> int:
        DEFAULT_MAX_REROLLS: int = 5

        now = discord.utils.utcnow()
        if self.last_quest_reroll_update is None or (
            now >= next_weekday_utc_midnight(self.last_quest_reroll_update, weekday=0)
        ):
            await self.update(last_quest_reroll_update=now, quest_rerolls_remaining=DEFAULT_MAX_REROLLS)
            await self.quest_manager.reset_rerolls()
            return self.quest_rerolls_remaining

        return self.quest_rerolls_remaining

    @property
    def compact_digging(self) -> bool:
        return self.data.get('compact_digging', False)

    @property
    def premium_type(self) -> UserPremiumType:
        return UserPremiumType.none

    @property
    def email(self) -> str | None:
        return self.data.get('email')

    @property
    def token(self) -> str | None:
        return self.data.get('token')

    @property
    def inventory_manager(self) -> InventoryManager:
        if not self.__inventory_manager:
            self.__inventory_manager = InventoryManager(self)

        return self.__inventory_manager

    @property
    def notifications_manager(self) -> NotificationsManager:
        if not self.__notifications_manager:
            self.__notifications_manager = NotificationsManager(self)

        return self.__notifications_manager

    @property
    def cooldown_manager(self) -> CooldownManager:
        if not self.__cooldown_manager:
            self.__cooldown_manager = CooldownManager(self)

        return self.__cooldown_manager

    @property
    def skill_manager(self) -> SkillManager:
        if not self.__skill_manager:
            self.__skill_manager = SkillManager(self)

        return self.__skill_manager

    @property
    def crop_manager(self) -> CropManager:
        if not self.__crop_manager:
            self.__crop_manager = CropManager(self)

        return self.__crop_manager

    @property
    def pet_manager(self) -> PetManager:
        if not self.__pet_manager:
            self.__pet_manager = PetManager(self)

        return self.__pet_manager

    @property
    def quest_manager(self) -> QuestManager:
        """Returns the quest manager for the user."""
        if not self.__quest_manager:
            self.__quest_manager = QuestManager(self)

        return self.__quest_manager

    @property
    def digging_manager(self) -> DiggingManager:
        """Returns the digging manager for the user."""
        if not self.__digging_manager:
            self.__digging_manager = DiggingManager(self)

        return self.__digging_manager


class GuildRecord(BaseRecord):
    """Represents a guild record in the database."""

    def __init__(self, guild_id: int, *, db: Database) -> None:
        self.guild_id: int = guild_id
        self.data: dict[str, Any] = {}
        self.db: Database = db

    async def fetch(self) -> GuildRecord:
        """Fetches the guild record from the database."""
        query = """
                INSERT INTO
                    guilds (guild_id)
                VALUES ($1)
                ON CONFLICT (guild_id)
                DO UPDATE
                    SET guild_id = $1
                RETURNING
                    *
                """

        self.data.update(await self.db.fetchrow(query, self.guild_id))
        return self

    async def _update(
        self,
        key: Callable[[tuple[int, str]], str],
        values: dict[str, Any],
        *,
        connection: asyncpg.Connection | None = None,
    ) -> GuildRecord:
        query = '/**/ UPDATE guilds SET {} WHERE guild_id = $1 RETURNING *'
        # noinspection PyTypeChecker
        self.data.update(
            await (connection or self.db).fetchrow(
                query.format(', '.join(map(key, enumerate(values.keys(), start=2)))),
                self.guild_id,
                *values.values(),
            ),
        )
        return self

    @property
    def prefixes(self) -> list[str]:
        """Returns the guild's prefixes."""
        return self.data['prefixes']

    @property
    def word_trap_mode(self) -> WordTrapMode:
        """Returns whether (and how) word traps can be set in this guild."""
        return WordTrapMode(self.data['word_trap_mode'])

    @property
    def premium_type(self) -> GuildPremiumType:
        """Returns the guild's premium type."""
        return GuildPremiumType.none
