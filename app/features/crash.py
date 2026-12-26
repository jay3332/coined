from __future__ import annotations

import asyncio
import logging
import math
import random
from datetime import datetime, timedelta
from typing import Any, Final, TYPE_CHECKING

import discord

from app.extensions.casino import _handle_quests
from app.util.common import pluralize
from app.util.converters import CasinoBet, CashOutMultiplier
from app.util.views import UserView, _user_view_on_error
from config import Colors, Emojis

if TYPE_CHECKING:
    from app.core import Context
    from app.database import OpenBet, UserRecord
    from app.util.types import TypedInteraction

log = logging.getLogger(__name__)

HOUSE_EDGE: Final[float] = 0.03
MAX_MULTIPLIER: Final[float] = 100.0
GROWTH_RATE: Final[float] = 0.1  # 2x after 7 seconds, 10x after 23 seconds, 100x after 46 seconds
MAX_PLAYERS: Final[int] = 15
LOBBY_SECONDS: Final[int] = 15
# Discord allows 5 edits every 5 seconds per channel
UPDATE_INTERVAL: Final[float] = 1.25


def _floor(multiplier: float) -> float:
    """Rounds down to two decimal places, tolerating float errors such as 2.3 * 100 = 229.99999999999997"""
    return math.floor(multiplier * 100 + 1e-6) / 100


def generate_crash_point() -> float:
    """The chance of reaching a multiplier is (1 - HOUSE_EDGE) / multiplier, so no strategy is better than another."""
    return min(MAX_MULTIPLIER, max(1.0, _floor((1 - HOUSE_EDGE) / (1 - random.random()))))


def multiplier_at(elapsed: float) -> float:
    return min(MAX_MULTIPLIER, _floor(math.exp(GROWTH_RATE * elapsed)))


class CrashPlayer:
    """Someone who has already paid their bet."""

    def __init__(self, user: discord.abc.User, record: UserRecord, *, bet: OpenBet, auto: float | None = None) -> None:
        self.user: discord.abc.User = user
        self.record: UserRecord = record
        self.open_bet: OpenBet = bet
        self.bet: int = bet.amount
        self.auto: float | None = auto
        self.cashed_out_at: float | None = None

    @property
    def payout(self) -> int:
        return math.floor(self.bet * self.cashed_out_at + 1e-6) if self.cashed_out_at is not None else 0

    @property
    def profit(self) -> int:
        return self.payout - self.bet


class JoinCrashModal(discord.ui.Modal, title='Join Crash'):
    bet = discord.ui.TextInput(label='How many coins do you want to bet?', placeholder='e.g. 5000, half, max')
    auto = discord.ui.TextInput(
        label='Cash out automatically at (optional)', placeholder='e.g. 2x', required=False, max_length=10,
    )

    def __init__(self, game: CrashView) -> None:
        super().__init__(timeout=LOBBY_SECONDS + 5)
        self.game: CrashView = game
        self.bet.default = f'{game.players[game.host].bet}'

    async def on_submit(self, interaction: TypedInteraction) -> None:
        await self.game.join(interaction, self.bet.value, self.auto.value)

    async def on_error(self, interaction: TypedInteraction, error: Exception, /) -> None:
        if not await _user_view_on_error(interaction, error):
            await super().on_error(interaction, error)


class CrashView(UserView):
    """A round of Crash. The view belongs to the host, but anyone may join it."""

    def __init__(
        self, ctx: Context, record: UserRecord, *, bet: OpenBet, auto: float | None = None, solo: bool = False,
    ) -> None:
        super().__init__(ctx.author, timeout=None)  # the round always ends by itself
        self.ctx: Context = ctx
        self.host: discord.abc.User = ctx.author
        self.players: dict[discord.abc.User, CrashPlayer] = {
            ctx.author: CrashPlayer(ctx.author, record, bet=bet, auto=auto),
        }
        self._joining: set[discord.abc.User] = set()  # users who are currently paying
        self.message: discord.Message | None = None

        self.crash_point: float = generate_crash_point()
        self.crash_time: float = math.log(self.crash_point) / GROWTH_RATE  # seconds after the start
        self.started_at: float | None = None
        self.start_event: asyncio.Event = asyncio.Event()
        self.settled_event: asyncio.Event = asyncio.Event()  # set once everyone has cashed out
        self.lobby_ends_at: datetime = discord.utils.utcnow() + timedelta(seconds=LOBBY_SECONDS)

        self.solo: bool = solo
        if solo:  # There is no lobby, and nobody can join
            self.start_event.set()
            self._show_cash_out_button()
        else:
            self.remove_item(self.cash_out_button)

    async def interaction_check(self, interaction: TypedInteraction) -> bool:
        return True

    @property
    def elapsed(self) -> float:
        if self.started_at is None:  # Solo rounds can be cashed out of right after their message was sent
            return 0.0
        return asyncio.get_running_loop().time() - self.started_at

    def _show_cash_out_button(self) -> None:
        self.clear_items()
        self.add_item(self.cash_out_button)

    @property
    def crashed(self) -> bool:
        return self.started_at is not None and self.elapsed >= self.crash_time

    # Lobby

    @discord.ui.button(label='Join', style=discord.ButtonStyle.success)
    async def join_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> None:
        if not await self._check_joinable(interaction):
            return
        await interaction.response.send_modal(JoinCrashModal(self))

    @discord.ui.button(label='Start Now', style=discord.ButtonStyle.primary)
    async def start_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> None:
        if interaction.user != self.host:
            await interaction.response.send_message(
                f'Only {self.host.mention} can start this round early.', ephemeral=True,
            )
            return
        self.start_event.set()
        await interaction.response.defer()

    async def _check_joinable(self, interaction: TypedInteraction) -> bool:
        if self.start_event.is_set():
            message = 'This round has already started, wait for the next one!'
        elif interaction.user in self.players or interaction.user in self._joining:
            message = 'You are already in this round.'
        elif len(self.players) + len(self._joining) >= MAX_PLAYERS:
            message = 'This round is full.'
        else:
            return True

        await interaction.response.send_message(message, ephemeral=True)
        return False

    async def join(self, interaction: TypedInteraction, raw_bet: str, raw_auto: str) -> None:
        if not await self._check_joinable(interaction):
            return

        user = interaction.user
        self._joining.add(user)
        try:
            record = await self.ctx.db.get_user_record(user.id)
            bet = CasinoBet().parse(record, raw_bet, command='crash')
            auto = CashOutMultiplier.parse(raw_auto) if raw_auto.strip() else None

            open_bet = await record.place_bet(bet)
            if started := self.start_event.is_set():  # the round started while they were paying
                await open_bet.settle(bet)
            else:
                self.players[user] = CrashPlayer(user, record, bet=open_bet, auto=auto)
        finally:
            self._joining.discard(user)

        if started:
            await interaction.response.send_message(
                'The round started before you could join, so your bet was given back.', ephemeral=True,
            )
            return
        await interaction.response.edit_message(embed=self.build_embed())

    # Round

    @discord.ui.button(label='Cash Out', emoji='\U0001f4b8', style=discord.ButtonStyle.success)
    async def cash_out_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> None:
        player = self.players.get(interaction.user)
        if player is None:
            message = 'You are not in this round.'
        elif player.cashed_out_at is not None:
            message = f'You already cashed out at **{player.cashed_out_at:.2f}x**.'
        elif self.crashed or self.is_finished():
            message = 'Too late, it already crashed!'
        else:
            await self.cash_out(player, multiplier_at(self.elapsed))
            message = (
                f'You cashed out at **{player.cashed_out_at:.2f}x** and got {Emojis.coin} **{player.payout:,}**! '
                f'({player.profit:+,})'
            )
        await interaction.response.send_message(message, ephemeral=True)

    async def cash_out(self, player: CrashPlayer, multiplier: float) -> None:
        """Pays out a player. Their state changes before anything is awaited, so this can't happen twice."""
        if player.cashed_out_at is not None:
            return
        player.cashed_out_at = multiplier
        if all(p.cashed_out_at is not None for p in self.players.values()):
            self.settled_event.set()

        try:
            await player.open_bet.settle(player.payout)
        except Exception:
            log.error('Failed to pay %s coins from crash to user %s', player.payout, player.user.id)
            raise

    async def _cash_out_automatically(self, multiplier: float) -> None:
        """Cashes out everyone whose target is at most the given multiplier, at exactly their target."""
        for player in self.players.values():
            target = player.auto or MAX_MULTIPLIER
            if player.cashed_out_at is None and target <= multiplier:
                await self.cash_out(player, target)

    async def _edit(self, **kwargs: Any) -> None:
        try:
            await self.message.edit(**kwargs)
        except discord.NotFound:
            # Nobody can press the button anymore, so don't let them lose because of that
            if self.started_at is not None and not self.crashed:
                multiplier = multiplier_at(self.elapsed)
                for player in self.players.values():
                    await self.cash_out(player, multiplier)
        except discord.HTTPException as exc:
            log.warning('Failed to update a crash game: %s', exc)

    async def run(self) -> None:
        """Runs the round from the lobby until everyone was paid."""
        try:
            await self._run()
        except BaseException:
            for player in self.players.values():
                if player.cashed_out_at is None and not player.open_bet.settled:
                    await self.cash_out(player, 1.0)
            raise
        finally:
            self.stop()

    async def _run(self) -> None:
        try:
            await asyncio.wait_for(self.start_event.wait(), timeout=LOBBY_SECONDS)
        except asyncio.TimeoutError:
            self.start_event.set()

        self._show_cash_out_button()
        self.started_at = asyncio.get_running_loop().time()

        while not self.crashed and not self.settled_event.is_set():
            multiplier = multiplier_at(self.elapsed)
            await self._cash_out_automatically(multiplier)
            await self._edit(embed=self.build_embed(multiplier), view=self)
            try:
                delay = min(UPDATE_INTERVAL, max(0.0, self.crash_time - self.elapsed))
                await asyncio.wait_for(self.settled_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

        # Targets may have been reached since the last update
        await self._cash_out_automatically(self.crash_point)
        self.stop()
        self.cash_out_button.disabled = True

        for player in self.players.values():
            if player.cashed_out_at is None:
                await player.open_bet.settle()
        for player in self.players.values():
            await _handle_quests(self.ctx, player.record, bet=player.bet, profit=max(0, player.profit))
        await self._edit(embed=self.build_embed(self.crash_point, finished=True), view=self)

    # Display

    def _player_line(self, player: CrashPlayer, *, finished: bool) -> str:
        if player.cashed_out_at is not None:
            return (
                f'{Emojis.enabled} {player.user.mention} cashed out at **{player.cashed_out_at:.2f}x** '
                f'({Emojis.coin} **{player.profit:+,}**)'
            )
        if finished:
            return f'{Emojis.disabled} {player.user.mention} lost {Emojis.coin} **{player.bet:,}**'

        auto = f' \u2022 auto **{player.auto:.2f}x**' if player.auto else ''
        return f'{Emojis.warning} {player.user.mention} bet {Emojis.coin} **{player.bet:,}**{auto}'

    def build_embed(self, multiplier: float | None = None, *, finished: bool = False) -> discord.Embed:
        embed = discord.Embed(color=Colors.primary, timestamp=self.ctx.now)
        embed.set_author(name=f'{self.host.display_name}\'s Crash', icon_url=self.host.display_avatar)

        if multiplier is None:
            embed.description = (
                f'Starting {discord.utils.format_dt(self.lobby_ends_at, "R")}\n'
                'Cash out before the multiplier crashes!'
            )
        elif finished:
            survived = all(player.cashed_out_at is not None for player in self.players.values())
            embed.colour = Colors.success if survived else Colors.error
            if self.crash_point >= MAX_MULTIPLIER:
                embed.description = f'# \U0001f315 {MAX_MULTIPLIER:.0f}x\nIt made it all the way to the maximum!'
            else:
                verb = 'It would have crashed' if survived else 'Crashed'
                embed.description = f'# \U0001f4a5 {self.crash_point:.2f}x\n{verb} at **{self.crash_point:.2f}x**.'
        else:
            embed.colour = Colors.warning
            trail = '\u25ac' * min(16, 1 + round(math.log(multiplier) * 4))
            embed.description = f'# {multiplier:.2f}x\n{trail}\U0001f680'

        embed.add_field(
            name=pluralize(f'{len(self.players)} Player(s)'),
            value='\n'.join(self._player_line(player, finished=finished) for player in self.players.values()),
            inline=False,
        )
        return embed
