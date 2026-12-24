from __future__ import annotations

import datetime
import re
import unicodedata
from collections import defaultdict
from contextlib import AsyncExitStack
from dataclasses import dataclass
from enum import Enum
from functools import cached_property
from logging import getLogger
from typing import Any, Final, Literal, NamedTuple, TYPE_CHECKING

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ext.commands import BadArgument
from discord.utils import format_dt, utcnow

from app.core import BAD_ARGUMENT, Cog, Context, HybridContext, REPLY, group, simple_cooldown
from app.core.helpers import EPHEMERAL
from app.database import NotificationData, WordTrapMode
from app.util.common import converter
from app.util.converters import CaseInsensitiveMemberConverter, NotAnInteger, NotEnough, PastMinimum, get_amount
from app.util.structures import LockWithReason
from app.util.views import ModalButton, UserView, invoke_command
from config import Colors, Emojis

if TYPE_CHECKING:
    from app.core import Bot
    from app.database import UserRecord
    from app.util.types import CommandResponse, TypedInteraction

log = getLogger(__name__)

TRAP_EMOJI: Final[str] = '\U0001faa4'
TRAP_DURATION: Final[datetime.timedelta] = datetime.timedelta(hours=24)
OFFER_TIMEOUT: Final[int] = 600

MIN_STAKE: Final[int] = 500
MAX_STAKE: Final[dict[WordTrapMode, int]] = {
    WordTrapMode.agreement: 500_000,
    WordTrapMode.surprise: 50_000,  # The target never agreed to this, so keep their losses small
}
MIN_SURPRISE_LEVEL: Final[int] = 5  # Same as /rob
MAX_ACTIVE_TRAPS: Final[int] = 3  # Per person, per server

# The target must send this many messages to win, otherwise staying silent for a day would be a free win.
MIN_MESSAGES: Final[int] = 10

# URLs, custom emojis and command mentions contain words which the author did not really "say"
_NOISE: Final[re.Pattern[str]] = re.compile(r'https?://\S+|<a?:\w+:\d+>|</[^>]+:\d+>')
# These scripts attach words to each other without spaces, so word boundaries can't be used for them
_UNSPACED: Final[re.Pattern[str]] = re.compile(r'[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]')

with open('assets/common_words.txt', 'r', encoding='utf-8') as _fp:
    COMMON_WORDS: Final[frozenset[str]] = frozenset(_fp.read().split())


def normalize(text: str) -> str:
    """Normalizes text so that case, fancy fonts, and invisible characters don't affect matching."""
    text = unicodedata.normalize('NFKC', text).replace('\u2019', "'")
    return ''.join(c for c in text if unicodedata.category(c) != 'Cf').casefold()


def parse_word(raw: str) -> str:
    """Validates a trap word and returns its normalized form."""
    word = normalize(raw.strip())

    if (
        not word
        or not (word[0].isalpha() and word[-1] not in "'-")
        or any(unicodedata.category(c)[0] not in 'LM' and c not in "'-" for c in word)
    ):
        raise BadArgument('The trap word must be a single word made of letters only.')

    minimum = 2 if _UNSPACED.search(word) else 3
    if not minimum <= len(word) <= 32:
        raise BadArgument(f'The trap word must be between {minimum} and 32 letters long.')

    if word in COMMON_WORDS:
        raise BadArgument(f'**{word}** is too common, that would be way too easy. Pick another word.')

    return word


def word_pattern(word: str) -> re.Pattern[str]:
    escaped = re.escape(word)
    # [^\W_] is \w without underscores, as those are used for _italics_
    return re.compile(escaped if _UNSPACED.search(word) else rf'(?<![^\W_]){escaped}(?![^\W_])')


class TrapArguments(NamedTuple):
    user: discord.Member
    word: str | None = None
    stake: str | None = None


@converter
async def TrapArgumentsConverter(ctx: Context, argument: str) -> TrapArguments:
    """Parses ``<user>`` or ``<user> <word> <stake>``. Names can have spaces in them, with or without quotes."""
    convert = CaseInsensitiveMemberConverter().convert
    argument = argument.strip()

    try:
        return TrapArguments(await convert(ctx, argument.strip('"')))
    except commands.MemberNotFound:
        match argument.rsplit(maxsplit=2):
            case user, word, stake:
                return TrapArguments(await convert(ctx, user.strip('"')), word, stake)
        raise


class Outcome(Enum):
    sprung = 0  # The target said the word
    survived = 1  # The target never said the word
    refunded = 2  # Nobody wins


@dataclass
class Trap:
    id: int
    guild_id: int
    setter_id: int
    target_id: int
    word: str
    stake: int
    agreed: bool
    messages_seen: int
    expires_at: datetime.datetime

    @cached_property
    def pattern(self) -> re.Pattern[str]:
        return word_pattern(self.word)

    def matches(self, content: str) -> bool:
        return self.pattern.search(normalize(_NOISE.sub(' ', content))) is not None


class TrapOffer(discord.ui.View):
    """Asks the target of a trap whether they agree to it. Nothing is staked until they do."""

    def __init__(self, cog: Traps, *, setter: discord.Member, target: discord.Member, word: str, stake: int) -> None:
        super().__init__(timeout=OFFER_TIMEOUT)
        self.cog = cog
        self.setter = setter
        self.target = target
        self.word = word
        self.stake = stake
        self.message: discord.Message | None = None

    @property
    def key(self) -> tuple[int, int, int]:
        return self.setter.guild.id, self.setter.id, self.target.id

    @property
    def embed(self) -> discord.Embed:
        embed = discord.Embed(color=Colors.primary, description=(
            f'{self.setter.mention} picked a secret word and bets {Emojis.coin} **{self.stake:,}** that you\'ll say it '
            f'in this server within 24 hours.\n\n'
            f'- If you say the word, you will lose {Emojis.coin} **{self.stake:,}**.\n'
            f'- If you don\'t say the word, you will win **{self.stake:,}**.\n'
            f'  If you send less than {MIN_MESSAGES} messages, nothing happens\n\n'
            f'-# By accepting, {Emojis.coin} {self.stake:,} will be taken from both of your wallets until the trap ends.'
        ))
        embed.set_author(name=f'{self.setter.name} wants to set a word trap on you!')
        embed.set_footer(text='You can block all word traps with /settings set')
        return embed

    async def interaction_check(self, interaction: TypedInteraction) -> bool:
        # Accepting spends coins, so unlike UserView this has no bypass for the bot owner
        if interaction.user == self.target:
            return True

        await interaction.response.send_message(f'Only {self.target.mention} can answer this.', ephemeral=True)
        return False

    async def _close(self, content: str) -> None:
        self.stop()
        self.cog.pending_offers.discard(self.key)
        try:
            await self.message.edit(content=content, embed=None, view=None)
        except discord.HTTPException:
            pass

    @discord.ui.button(label='Accept', style=discord.ButtonStyle.success)
    async def accept(self, interaction: TypedInteraction, _) -> None:
        await interaction.response.defer()
        try:
            guild = await self.cog.bot.db.get_guild_record(self.setter.guild.id)
            if guild.word_trap_mode is WordTrapMode.off:
                raise BadArgument('Word traps have been turned off in this server.')

            trap = await self.cog.create_trap(
                self.setter, self.target, word=self.word, stake=self.stake, agreed=True,
            )
        except BadArgument as exc:
            # Leave the offer open, as most of these can be resolved by either player
            return await interaction.followup.send(str(exc), ephemeral=True)

        await self._close(
            f'{TRAP_EMOJI} {self.target.mention} accepted {self.setter.mention}\'s word trap for '
            f'{Emojis.coin} **{self.stake:,}**! It ends {format_dt(trap.expires_at, "R")}. Watch your words...'
        )

    @discord.ui.button(label='Decline', style=discord.ButtonStyle.danger)
    async def decline(self, interaction: TypedInteraction, _) -> None:
        await interaction.response.defer()
        await self._close(f'{self.target.mention} declined {self.setter.mention}\'s word trap.')

    async def on_timeout(self) -> None:
        await self._close(f'{self.target.mention} didn\'t respond to {self.setter.mention}\'s word trap in time.')


class TrapModal(discord.ui.Modal, title='Set a Word Trap'):
    word = discord.ui.TextInput(label='Secret word', min_length=2, max_length=32)
    stake = discord.ui.TextInput(label='Stake', placeholder='e.g. 5000, 10%, half', max_length=20)

    def __init__(self, cog: Traps, target: discord.Member) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.target = target

    async def on_submit(self, interaction: TypedInteraction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            response = await self.cog.start_trap(
                interaction.channel, interaction.user, self.target, word=self.word.value, stake=self.stake.value,
            )
        except BadArgument as exc:
            response = str(exc)
        await interaction.followup.send(response, ephemeral=True)


class Traps(Cog):
    """Bet that your friends will say a secret word."""

    emoji = TRAP_EMOJI

    def __init__(self, bot: Bot) -> None:
        super().__init__(bot)
        # (guild_id, target_id) -> {trap_id: trap}
        self._active: defaultdict[tuple[int, int], dict[int, Trap]] = defaultdict(dict)
        self._settling: set[int] = set()
        # (guild_id, setter_id, target_id)
        self.pending_offers: set[tuple[int, int, int]] = set()
        self.add_user_menu('Set Word Trap', self._trap_context_menu_callback)

    def cog_load(self) -> None:
        self.expire_traps.start()

    async def cog_unload(self) -> None:
        await super().cog_unload()
        self.expire_traps.cancel()

    # Trap lifecycle

    def _traps_in(self, guild_id: int) -> list[Trap]:
        return [trap for (gid, _), traps in self._active.items() if gid == guild_id for trap in traps.values()]

    async def _refresh_records(self, *records: UserRecord) -> None:
        """Updates cached records after their wallets were changed inside of a transaction."""
        async with self.bot.db.acquire() as conn:
            for record in records:
                record.data.update(await conn.fetchrow('SELECT * FROM users WHERE user_id = $1', record.user_id))
                await record.update_history(connection=conn)

    async def create_trap(
        self, setter: discord.Member, target: discord.Member, *, word: str, stake: int, agreed: bool,
    ) -> Trap:
        """Takes the stake(s) and activates the trap."""
        db = self.bot.db
        guild_id = setter.guild.id
        records = [await db.get_user_record(user.id) for user in (setter, target)]
        self._check_limits(setter, target)
        payers = [setter, target] if agreed else [setter]

        async with AsyncExitStack() as stack:
            # A pending transaction has already checked its owner's wallet, so don't take coins from under it
            for user in sorted(payers, key=lambda u: u.id):
                lock = self.bot.transaction_locks.setdefault(user.id, LockWithReason())
                if lock.locked():
                    raise BadArgument(f'{user.mention} has a pending transaction, try again once it is finished.')
                await stack.enter_async_context(lock)

            try:
                async with db.acquire() as conn, conn.transaction():
                    for user in sorted(payers, key=lambda u: u.id):
                        paid = await conn.fetchval(
                            'UPDATE users SET wallet = wallet - $2 WHERE user_id = $1 AND wallet >= $2 RETURNING TRUE',
                            user.id, stake,
                        )
                        if not paid:
                            raise BadArgument(
                                f'{user.mention} doesn\'t have {Emojis.coin} **{stake:,}** in their wallet.'
                            )

                    row = await conn.fetchrow(
                        """
                        INSERT INTO word_traps (guild_id, setter_id, target_id, word, stake, agreed, expires_at)
                        VALUES ($1, $2, $3, $4, $5, $6, $7)
                        RETURNING *
                        """,
                        guild_id, setter.id, target.id, word, stake, agreed, utcnow() + TRAP_DURATION,
                    )
            except asyncpg.UniqueViolationError:
                raise BadArgument(f'You already have a trap set on {target.mention} in this server.')

            trap = Trap(**row)
            self._active[guild_id, target.id][trap.id] = trap
            await self._refresh_records(*records)

        return trap

    async def settle_trap(self, trap: Trap, outcome: Outcome) -> int | None:
        """Ends a trap and pays everyone out.

        Returns the number of coins won, or ``None`` if the trap has already ended.
        """
        if trap.id in self._settling:
            return None

        self._settling.add(trap.id)
        try:
            return await self._settle_trap(trap, outcome)
        finally:
            self._settling.discard(trap.id)

    async def _settle_trap(self, trap: Trap, outcome: Outcome) -> int | None:
        db = self.bot.db
        setter = await db.get_user_record(trap.setter_id)
        target = await db.get_user_record(trap.target_id)

        async with AsyncExitStack() as stack:
            if outcome is Outcome.sprung and not trap.agreed:
                # This takes coins straight from the target's wallet, so wait for their pending transactions
                await stack.enter_async_context(
                    self.bot.transaction_locks.setdefault(trap.target_id, LockWithReason())
                )

            async with db.acquire() as conn, conn.transaction():
                # Always lock in the same order so that two traps between the same people can't deadlock
                wallets = dict(await conn.fetch(
                    'SELECT user_id, wallet FROM users WHERE user_id = ANY($1::BIGINT[]) ORDER BY user_id FOR UPDATE',
                    [trap.setter_id, trap.target_id],
                ))
                # Whoever deletes the row pays it out, so a trap can never be paid out twice
                if not await conn.fetchval('DELETE FROM word_traps WHERE id = $1 RETURNING TRUE', trap.id):
                    self._active[trap.guild_id, trap.target_id].pop(trap.id, None)
                    return None

                held = trap.stake * trap.agreed  # What the target already paid
                winnings = 0
                match outcome:
                    case Outcome.sprung:
                        winnings = held if trap.agreed else min(trap.stake, max(wallets[trap.target_id], 0))
                        change = {trap.setter_id: trap.stake + winnings, trap.target_id: held - winnings}
                    case Outcome.survived:
                        winnings = trap.stake
                        change = {trap.setter_id: 0, trap.target_id: held + winnings}
                    case Outcome.refunded:
                        change = {trap.setter_id: trap.stake, trap.target_id: held}

                for user_id, amount in change.items():
                    if amount:
                        await conn.execute('UPDATE users SET wallet = wallet + $2 WHERE user_id = $1', user_id, amount)

            self._active[trap.guild_id, trap.target_id].pop(trap.id, None)
            await self._refresh_records(setter, target)

        return winnings

    async def _end_trap(self, trap: Trap, *, refund_reason: str | None = None) -> None:
        """Ends a trap that wasn't sprung and notifies its players."""
        outcome = Outcome.survived if refund_reason is None else Outcome.refunded
        coins = await self.settle_trap(trap, outcome)
        if coins is None:
            return

        guild = self.bot.get_guild(trap.guild_id)
        for user_id, other_id in ((trap.setter_id, trap.target_id), (trap.target_id, trap.setter_id)):
            is_setter = user_id == trap.setter_id
            if outcome is Outcome.refunded and not is_setter and not trap.agreed:
                continue  # They never knew about it nor staked anything

            record = await self.bot.db.get_user_record(user_id)
            await record.notifications_manager.add_notification(NotificationData.WordTrapEnded(
                user_id=other_id, guild_name=guild.name if guild else 'Unknown Server', word=trap.word, coins=coins,
                is_setter=is_setter, refund_reason=refund_reason,
            ))

    @tasks.loop(seconds=30)
    async def expire_traps(self) -> None:
        now = utcnow()
        for trap in [trap for traps in self._active.values() for trap in traps.values() if trap.expires_at <= now]:
            try:
                target = await self.bot.db.get_user_record(trap.target_id)
                reason = None
                if target.block_word_traps and not trap.agreed:
                    reason = 'they block word traps'
                elif trap.messages_seen < MIN_MESSAGES:
                    reason = f'fewer than {MIN_MESSAGES} messages were sent'
                await self._end_trap(trap, refund_reason=reason)
            except Exception as exc:  # An error here would otherwise stop the loop for every other trap
                log.exception('Failed to end word trap %s', trap.id, exc_info=exc)

        for key in [key for key, traps in self._active.items() if not traps]:
            del self._active[key]

    @expire_traps.before_loop
    async def _load_traps(self) -> None:
        await self.bot.db.wait()
        for row in await self.bot.db.fetch('SELECT * FROM word_traps'):
            self._active[row['guild_id'], row['target_id']].setdefault(row['id'], Trap(**row))
        await self.bot.wait_until_ready()

    # Listening for words

    @staticmethod
    def _setter_can_see(trap: Trap, message: discord.Message) -> bool:
        """Traps ignore channels the setter can't see, or they would reveal what is said in there."""
        setter = message.guild.get_member(trap.setter_id)
        channel = message.channel
        if setter is None:
            return False
        if isinstance(channel, discord.Thread) and (channel.is_private() or channel.parent is None):
            return False
        return channel.permissions_for(setter).view_channel

    @Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return

        # Content is only ever looked at for people with an active trap on them
        traps = self._active.get((message.guild.id, message.author.id))
        if not traps:
            return

        record = await self.bot.db.get_user_record(message.author.id)
        for trap in list(traps.values()):
            if (
                trap.expires_at <= utcnow()
                or record.block_word_traps and not trap.agreed
                or not self._setter_can_see(trap, message)
            ):
                continue

            if trap.matches(message.content):
                await self._spring_trap(trap, message)
            elif trap.messages_seen < MIN_MESSAGES:
                trap.messages_seen += 1
                await self.bot.db.execute(
                    'UPDATE word_traps SET messages_seen = messages_seen + 1 WHERE id = $1', trap.id,
                )

    async def _spring_trap(self, trap: Trap, message: discord.Message) -> None:
        coins = await self.settle_trap(trap, Outcome.sprung)
        if coins is None:
            return

        lost = f'lost {Emojis.coin} **{coins:,}** to them' if coins else 'had no coins to lose'
        try:
            await message.channel.send(
                f'{TRAP_EMOJI} **TRAPPED!** {message.author.mention} said <@{trap.setter_id}>\'s secret word, '
                f'**{trap.word}**, and {lost}!',
                reference=message.to_reference(fail_if_not_exists=False),
            )
        except discord.HTTPException:
            pass  # They are still notified below

        for user_id, other_id in ((trap.setter_id, trap.target_id), (trap.target_id, trap.setter_id)):
            record = await self.bot.db.get_user_record(user_id)
            await record.notifications_manager.add_notification(NotificationData.WordTrapSprung(
                user_id=other_id, guild_name=message.guild.name, word=trap.word, coins=coins,
                is_setter=user_id == trap.setter_id,
            ))

    # Commands

    def _check_limits(self, setter: discord.Member, target: discord.Member) -> None:
        traps = self._traps_in(setter.guild.id)
        if any(trap.setter_id == setter.id and trap.target_id == target.id for trap in traps):
            raise BadArgument(f'You already have a trap set on {target.mention} in this server.')
        if sum(trap.setter_id == setter.id for trap in traps) >= MAX_ACTIVE_TRAPS:
            raise BadArgument(f'You can only have {MAX_ACTIVE_TRAPS} active traps per server.')
        if sum(trap.target_id == target.id for trap in traps) >= MAX_ACTIVE_TRAPS:
            raise BadArgument(f'{target.mention} already has too many traps set on them, give them a break.')

    async def start_trap(
        self,
        channel: discord.abc.MessageableChannel,
        setter: discord.Member,
        target: discord.Member,
        *,
        word: str,
        stake: str,
    ) -> str:
        """Validates a trap, then either activates it or offers it to the target depending on the server's mode.

        Returns a response that must only be shown to the setter.
        """
        if target == setter:
            raise BadArgument('You can\'t set a trap on yourself.')
        if target.bot:
            raise BadArgument('You can\'t set traps on bots.')

        guild = await self.bot.db.get_guild_record(setter.guild.id)
        mode = guild.word_trap_mode
        if mode is WordTrapMode.off:
            raise BadArgument('Word traps are turned off in this server.')

        word = parse_word(word)
        record = await self.bot.db.get_user_record(setter.id)
        target_record = await self.bot.db.get_user_record(target.id)
        if target_record.block_word_traps:
            raise BadArgument(f'{target.mention} blocks word traps.')

        try:
            stake = get_amount(record.wallet, MIN_STAKE, MAX_STAKE[mode], stake)
        except NotEnough:
            raise BadArgument(f'You only have {Emojis.coin} **{record.wallet:,}** in your wallet.')
        except PastMinimum:
            raise BadArgument(f'You must stake at least {Emojis.coin} **{MIN_STAKE:,}**.')
        except (NotAnInteger, ZeroDivisionError):
            raise BadArgument('Your stake must be a positive number of coins that you have in your wallet.')

        self._check_limits(setter, target)

        if mode is WordTrapMode.surprise:
            if min(record.level, target_record.level) < MIN_SURPRISE_LEVEL:
                raise BadArgument(f'Both of you must be at least level {MIN_SURPRISE_LEVEL}.')

            trap = await self.create_trap(setter, target, word=word, stake=stake, agreed=False)
            return (
                f'Trap set! If {target.mention} says **{word}** in this server before '
                f'{format_dt(trap.expires_at, "f")}, you\'ll steal up to {Emojis.coin} **{stake:,}** from their wallet. '
                f'(And if they don\'t, {target.mention} will earn {Emojis.coin} {stake:,} from you!)'
            )

        if not channel.permissions_for(target).view_channel:
            raise BadArgument(f'{target.mention} can\'t see this channel, so they wouldn\'t be able to accept.')

        offer = TrapOffer(self, setter=setter, target=target, word=word, stake=stake)
        if offer.key in self.pending_offers:
            raise BadArgument(f'{target.mention} hasn\'t answered your last trap yet.')

        self.pending_offers.add(offer.key)
        try:
            # This can't be a response to the interaction, as Discord would show the command's arguments to everyone
            offer.message = await channel.send(target.mention, embed=offer.embed, view=offer)
        except discord.HTTPException:
            self.pending_offers.discard(offer.key)
            raise BadArgument('I don\'t have permission to send messages in this channel.')

        return (
            f'I\'ve asked {target.mention} to accept your trap. Your word is **{word}** and your stake is '
            f'{Emojis.coin} **{stake:,}**.'
        )

    @group('trap', aliases={'traps', 'wordtrap', 'wordtraps'}, hybrid=True, fallback='list', expand_subcommands=True)
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    @commands.guild_only()
    @simple_cooldown(2, 5)
    async def trap(self, ctx: Context) -> CommandResponse:
        """View your active word traps in this server.

        Set a trap on someone by picking a secret word and staking coins on it.
        If they say the word within 24 hours, you win. If they don't, they win your stake.
        """
        traps = self._traps_in(ctx.guild.id)
        embed = discord.Embed(color=Colors.primary, timestamp=ctx.now)
        embed.set_author(name=f'Word Traps: {ctx.author.name}', icon_url=ctx.author.display_avatar)

        # Traditional commands are answered publicly, so don't leak words there
        word = lambda trap: f'**{trap.word}**' if ctx.is_interaction else '*hidden*'
        yours = [
            f'- <@{t.target_id}>: {word(t)} for {Emojis.coin} **{t.stake:,}** (ends {format_dt(t.expires_at, "R")})'
            for t in traps if t.setter_id == ctx.author.id
        ]
        embed.add_field(name='Traps you set', value='\n'.join(yours) or 'None. Set one with `/trap set`!', inline=False)

        on_you = [
            f'- <@{t.setter_id}>: {Emojis.coin} **{t.stake:,}** (ends {format_dt(t.expires_at, "R")})'
            for t in traps if t.target_id == ctx.author.id and t.agreed
        ]
        embed.add_field(name='Traps you agreed to', value='\n'.join(on_you) or 'None', inline=False)

        record = await ctx.fetch_guild_record()
        if record.word_trap_mode is WordTrapMode.surprise:
            embed.set_footer(text='Surprise traps are allowed here. Opt out with the Block Word Traps setting.')

        return embed, REPLY, EPHEMERAL

    @trap.command(
        'set', aliases={'add', 'create', 'new'}, usage='<user> [word] [stake]', hybrid=True, with_app_command=False,
    )
    @commands.guild_only()
    @simple_cooldown(1, 30)
    async def trap_set(self, ctx: Context, *, user: TrapArgumentsConverter) -> CommandResponse:
        """Bet that someone will say a secret word within 24 hours.

        If you include the word and stake in your message, I will try to delete it to keep your word a secret.
        Leave them out to enter them privately instead.
        """
        user, word, stake = user
        if word is not None:
            return await self._set_trap_publicly(ctx, user, word=word, stake=stake)

        if ctx.interaction:
            await ctx.interaction.response.send_modal(TrapModal(self, user))
            return

        view = UserView(ctx.author, timeout=120)
        view.add_item(ModalButton(lambda _: TrapModal(self, user), label='Pick a word', style=discord.ButtonStyle.primary))
        return f'{TRAP_EMOJI} Setting a word trap on **{user.name}**. Pick your secret word below.', view, REPLY

    async def _set_trap_publicly(
        self, ctx: Context, user: discord.Member, *, word: str, stake: str,
    ) -> CommandResponse | None:
        """Sets a trap from a message that contains the word. Everyone can see the response, so it can't have the word."""
        deleted = True
        try:
            await ctx.message.delete()  # Before anything else, since the target could be reading it right now
        except discord.NotFound:
            pass
        except discord.HTTPException:
            deleted = False

        try:
            await self.start_trap(ctx.channel, ctx.author, user, word=word, stake=stake)
        except BadArgument as exc:
            # Errors are usually sent as a reply, which isn't possible if the message was deleted
            ctx.command.reset_cooldown(ctx)
            return f'{ctx.author.mention} {exc}', {'delete_after': 30}

        lines = []
        if (await ctx.fetch_guild_record()).word_trap_mode is WordTrapMode.surprise:
            lines.append(f'{ctx.author.mention} Your trap is set!')
        if not deleted:
            lines.append(
                '-# I don\'t have permission to delete your message, so everyone can see your word. '
                'Next time, use `/trap set` or leave out the word.'
            )
        return '\n'.join(lines) or None

    @trap_set.define_app_command()
    @app_commands.describe(
        user='The person to set a trap on.',
        word='The secret word. Only you can see this.',
        stake='How many coins to bet, e.g. "5000", "10%", or "half".',
    )
    async def trap_set_app_command(self, ctx: HybridContext, user: discord.Member, word: str, stake: str) -> None:
        await ctx.defer(ephemeral=True)
        response = await self.start_trap(ctx.channel, ctx.author, user, word=word, stake=stake)
        # Not ctx.send, which falls back to a public message if the interaction has expired
        await ctx.interaction.followup.send(response, ephemeral=True)

    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def _trap_context_menu_callback(self, interaction: TypedInteraction, user: discord.Member) -> None:
        await invoke_command(self.trap_set, interaction, args=(), kwargs={'user': (user, None, None)})

    MODE_DESCRIPTIONS: Final[dict[WordTrapMode, str]] = {
        WordTrapMode.agreement: '**Agreement**: people must accept a trap before it can be set on them.',
        WordTrapMode.surprise: (
            '**Surprise**: traps can be set on people without telling them. '
            'They can still opt out with the *Block Word Traps* setting.'
        ),
        WordTrapMode.off: '**Off**: traps can\'t be set in this server.',
    }

    @trap.command('mode', aliases={'settings', 'config'}, hybrid=True)
    @app_commands.describe(mode='The new mode. Changing this requires the Manage Server permission.')
    @commands.guild_only()
    @simple_cooldown(2, 5)
    async def trap_mode(
        self, ctx: Context, mode: Literal['agreement', 'surprise', 'off'] | None = None,
    ) -> CommandResponse:
        """View or change whether people must agree to word traps in this server."""
        record = await ctx.fetch_guild_record()
        if mode is None:
            return f'Word traps in this server are set to {self.MODE_DESCRIPTIONS[record.word_trap_mode]}', REPLY

        # Checked here rather than with user_permissions, since anyone can view the current mode
        if not ctx.author.guild_permissions.manage_guild:
            return 'You need the **Manage Server** permission to change this.', BAD_ARGUMENT

        mode = WordTrapMode(mode)
        await ctx.defer()
        await record.update(word_trap_mode=mode.value)

        ended = [
            trap for trap in self._traps_in(ctx.guild.id)
            if mode is WordTrapMode.off or mode is WordTrapMode.agreement and not trap.agreed
        ]
        for trap in ended:
            await self._end_trap(trap, refund_reason='the server changed its word trap settings')

        extra = f'\nEnded and refunded {len(ended)} active trap{"" if len(ended) == 1 else "s"}.' if ended else ''
        return f'Word traps in this server are now set to {self.MODE_DESCRIPTIONS[mode]}{extra}', REPLY


setup = Traps.simple_setup
