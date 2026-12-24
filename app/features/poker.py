from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress
from datetime import datetime, timedelta
from enum import Enum
from logging import getLogger
from typing import Any, Awaitable, Callable, Coroutine, Final, NamedTuple

import aiohttp
import discord
from discord.utils import format_dt

from app.core import Context
from app.database import InsufficientFunds, OpenBet
from app.extensions.casino import Card, CardRank, Deck, _handle_quests
from app.util.converters import get_amount, NotEnough, NotAnInteger, PastMinimum
from app.util.types import TypedInteraction
from app.util.views import _user_view_on_error
from config import Colors, Emojis

log = getLogger(__name__)

# Seconds of inactivity before...
LOBBY_TIMEOUT: Final[int] = 60  # ...a game which hasn't started is cancelled and everyone is refunded
TURN_TIMEOUT: Final[int] = 60  # ...the current player automatically checks or folds
INTERMISSION_TIMEOUT: Final[int] = 120  # ...the table closes and everyone is cashed out, if no new hand is started

MAX_PLAYERS: Final[int] = 8

# Messages can be deleted and interactions can expire at any time, which should never affect the game itself
DISCORD_ERRORS: Final[tuple[type[Exception], ...]] = (
    discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError, OSError,
)


class PokerHandType(Enum):
    high_card = 0
    pair = 1
    two_pair = 2
    three_of_a_kind = 3
    straight = 4
    flush = 5
    full_house = 6
    four_of_a_kind = 7
    straight_flush = 8
    royal_flush = 9

    @property
    def is_flush(self) -> bool:
        return self is PokerHandType.flush or self >= PokerHandType.straight_flush

    def __lt__(self, other: PokerHandType) -> bool:
        return self.value < other.value

    def __eq__(self, other: PokerHandType) -> bool:
        return self.value == other.value

    def __str__(self) -> str:
        return self.name.replace('_', ' ').title().replace('Of A', 'of a')


class PokerHand(NamedTuple):
    type: PokerHandType
    ranks: list[CardRank]  # only lists relevant ranks

    @property
    def rank(self) -> CardRank:
        return self.ranks[0]

    @property
    def kicker(self) -> CardRank:
        return self.ranks[2 if self.type is PokerHandType.two_pair else 1]

    def __lt__(self, other: PokerHand) -> bool:
        return self.cmp_key < other.cmp_key

    def __eq__(self, other: PokerHand) -> bool:
        return not self.cmp_key < other.cmp_key and not other.cmp_key < self.cmp_key

    def __gt__(self, other: PokerHand) -> bool:
        return self.cmp_key > other.cmp_key

    @property
    def cmp_key(self):  # -> impl PartialOrd
        return self.type, *(r.poker_rank for r in self.ranks)

    def __str__(self) -> str:
        return str(self.type)


def find_straight(ranks: list[CardRank]) -> CardRank | None:
    """Finds the highest rank of the best straight in a list of ranks."""
    values = {rank.poker_rank for rank in ranks}
    if CardRank.ace in ranks:
        values.add(1)  # aces are also low (A-2-3-4-5)

    for high in range(14, 4, -1):
        if all(value in values for value in range(high - 4, high + 1)):
            return CardRank.ace if high == 14 else CardRank(high)

    return None


def evaluate_hand(cards: list[Card]) -> PokerHand:
    """Finds the best hand of up to five cards which can be made from the given cards."""
    cards = sorted(cards, reverse=True, key=lambda card: card.rank.poker_rank)
    ranks = [card.rank for card in cards]

    suit, count = Counter(card.suit for card in cards).most_common(1)[0]
    flush = [card.rank for card in cards if card.suit is suit] if count >= 5 else []

    if flush:
        # The straight has to be made out of the cards of the flush
        if straight := find_straight(flush):
            type = PokerHandType.royal_flush if straight is CardRank.ace else PokerHandType.straight_flush
            return PokerHand(type, [straight])

    # Most common ranks first, then highest ranks first
    groups = sorted(Counter(ranks).items(), reverse=True, key=lambda group: (group[1], group[0].poker_rank))
    counts = [count for _, count in groups]

    def with_kickers(type: PokerHandType, n: int) -> PokerHand:
        """n is the amount of different ranks which make up the hand itself"""
        hand = [rank for rank, _ in groups[:n]]
        kickers = 5 - sum(counts[:n])
        return PokerHand(type, hand + [rank for rank in ranks if rank not in hand][:kickers])

    if counts[0] == 4:
        return with_kickers(PokerHandType.four_of_a_kind, 1)
    if counts[0] == 3 and len(counts) > 1 and counts[1] >= 2:
        return PokerHand(PokerHandType.full_house, [groups[0][0], groups[1][0]])
    if flush:
        return PokerHand(PokerHandType.flush, flush[:5])
    if straight := find_straight(ranks):
        return PokerHand(PokerHandType.straight, [straight])
    if counts[0] == 3:
        return with_kickers(PokerHandType.three_of_a_kind, 1)
    if counts[0] == 2 and len(counts) > 1 and counts[1] == 2:
        return with_kickers(PokerHandType.two_pair, 2)
    if counts[0] == 2:
        return with_kickers(PokerHandType.pair, 1)
    return with_kickers(PokerHandType.high_card, 0)


class PokerState:
    """Represents the state of a poker player."""

    def __init__(self, user: discord.User, interaction: TypedInteraction | None, *, bet: int, hand: list[Card]) -> None:
        self.user: discord.User = user
        self.bet: int = bet  # initial bet
        self.invested: int = 0  # bet for this round
        self.contributed: int = 0  # bet for this entire hand, including this round
        self.folded: bool = False
        self.remaining: int = bet  # remaining chips (coins)
        self.hand: list[Card] = hand
        self.requested_leave: bool = False
        self.done: bool = False
        self.last_action: str = ''
        self.interaction: TypedInteraction | None = interaction
        self.message: discord.Message | None = None
        self.edit_cards: Callable[..., Awaitable[Any]] | None = None  # edits the message with this player's cards
        self.view: PokerEphemeralView | None = None
        self.show: bool = False

    def __repr__(self) -> str:
        return f'<PokerState: {self.user}>'

    def __eq__(self, other: PokerState) -> bool:
        return self.user == other.user

    def __hash__(self) -> int:
        return hash(self.user)

    @property
    def display_hand(self) -> str:
        joiner = '`\u2002`'
        return f'`{joiner.join(card.display for card in self.hand)}`'

    @property
    def all_in(self) -> bool:
        return self.remaining <= 0

    @property
    def can_play(self) -> bool:
        return not self.requested_leave and self.remaining > 0

    def stop_view(self) -> None:
        """Makes the message with this player's cards unusable, for when the hand is over."""
        if self.view:
            self.view.stop()
        self.view = None
        self.edit_cards = None

    def reset(self, hand: list[Card]) -> None:
        """Resets the state for a new round."""
        self.invested = 0
        self.contributed = 0
        self.done = False
        self.folded = False
        self.show = False
        self.hand = hand
        self.last_action = ''

    def raise_bet(self, amount: int) -> None:
        """Raises the player's bet. This goes all-in if there aren't enough chips left."""
        amount = min(amount, self.remaining)
        self.invested += amount
        self.contributed += amount
        self.remaining -= amount
        self.last_action = f'Raise {self.invested:,}'

    def fold(self) -> None:
        """Folds the player's hand."""
        self.folded = True
        self.done = True
        self.last_action = 'Fold'

    def calculate_hand(self, cards: list[Card]) -> PokerHand:
        """Calculates the best hand from the player's hand and the community cards."""
        return evaluate_hand(cards + self.hand)


class CustomRaiseModal(discord.ui.Modal, title='Raise Bet'):
    bet = discord.ui.TextInput(label='Raise to how much?')

    def __init__(self, view: PokerEphemeralView) -> None:
        self.bet.label = f'Raise by how much? (You have {view.state.remaining:,})'
        self.bet.placeholder = 'Enter a bet amount (e.g. 50, 1k, 1/3, or 20%)'
        self.view = view
        self.game = view.game
        super().__init__()

    async def on_submit(self, interaction: TypedInteraction) -> Any:
        # The turn, or even the entire hand, could have ended while the modal was open
        if self.view.is_finished():
            return await interaction.response.send_message('It is not your turn.', ephemeral=True)
        if not await self.game.is_current_turn(interaction, self.view.state):
            return

        maximum = self.view.max_raise
        try:
            raise_by = get_amount(total=maximum, minimum=self.game.big_blind, maximum=maximum, arg=self.bet.value)
        except NotEnough:
            return await interaction.response.send_message(
                f'You have **{self.game.coin} {self.view.state.remaining:,}** remaining, '
                f'so you can only raise by up to {self.game.coin} **{maximum:,}**',
                ephemeral=True,
            )
        except PastMinimum:
            return await interaction.response.send_message(
                f'Must raise by at least the big blind ({self.game.coin} {self.game.big_blind:,})',
                ephemeral=True,
            )
        except (NotAnInteger, ValueError, ArithmeticError):
            return await interaction.response.send_message('Invalid bet amount', ephemeral=True)

        await self.view.raise_to(interaction, self.game.bet + raise_by)


class RaiseButton(discord.ui.Button['PokerEphemeralView']):
    def __init__(self, bet: int, *, label: str) -> None:
        self.bet: int = bet
        super().__init__(style=discord.ButtonStyle.primary, label=label, row=0)

    async def callback(self, interaction: TypedInteraction) -> Any:
        view = self.view  # Removing this item from the view would unset it
        if not await view.game.is_current_turn(interaction, view.state):
            return

        await view.raise_to(interaction, self.bet)


class PokerEphemeralView(discord.ui.View):
    def __init__(self, game: Poker, state: PokerState) -> None:
        super().__init__(timeout=None)
        self.game: Poker = game
        self.state: PokerState = state
        self.update()

    def update(self) -> None:
        self.game.update()
        self.update_buttons()

    def update_buttons(self) -> None:
        self.clear_items()

        call = self.game.bet - self.state.invested
        if call >= self.state.remaining:
            self.check_button.label = 'All-in'
        else:
            self.check_button.label = 'Check' if call == 0 else f'Call {call:,}'
            if self.max_raise >= self.game.base_raise:
                bet = self.game.bet + self.game.base_raise
                self.add_item(RaiseButton(bet, label=f'Raise to {bet:,}'))
            if self.max_raise >= self.game.big_blind:
                self.add_item(self.raise_button)
            self.add_item(RaiseButton(self.state.invested + self.state.remaining, label='All-in'))

        self.add_item(self.check_button)
        self.add_item(self.fold_button)

        for item in self.children:
            item.disabled = not self.game.is_turn_of(self.state)

        if self.state.folded:
            self.add_item(self.show_button)
            self.show_button.disabled = self.state.show

    @property
    def max_raise(self) -> int:
        """The maximum amount this player can raise the current bet by."""
        return self.state.invested + self.state.remaining - self.game.bet

    @property
    def display(self) -> str:
        state = self.state
        return (
            f'{state.calculate_hand(self.game.community_cards)}: **{state.display_hand}**'
            if self.game.community_cards else f'**{state.display_hand}**'
        )

    async def finish_turn(self, interaction: TypedInteraction) -> None:
        """Updates all messages after this player made a move."""
        self.update()
        self.game._last_interactions[interaction.user] = interaction

        with suppress(*DISCORD_ERRORS):
            await interaction.response.edit_message(content=self.display, view=self)
        await self.game.update_message()

    async def raise_to(self, interaction: TypedInteraction, bet: int) -> None:
        if not self.game.raise_to(self.state, bet):
            await interaction.response.send_message('You can\'t raise to that amount anymore.', ephemeral=True)
            return
        await self.finish_turn(interaction)

    @discord.ui.button(label='Fold', style=discord.ButtonStyle.danger, row=1)
    async def fold_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if not await self.game.is_current_turn(interaction, self.state):
            return

        self.game.fold(self.state)
        await self.finish_turn(interaction)

    @discord.ui.button(label='Check', style=discord.ButtonStyle.success, row=1)
    async def check_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if not await self.game.is_current_turn(interaction, self.state):
            return

        self.game.check_or_call(self.state)
        await self.finish_turn(interaction)

    @discord.ui.button(label='Raise Custom', style=discord.ButtonStyle.primary, row=0)
    async def raise_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if not await self.game.is_current_turn(interaction, self.state):
            return

        self.game._last_interactions[interaction.user] = interaction
        await interaction.response.send_modal(CustomRaiseModal(self))

    @discord.ui.button(label='Show Hand', style=discord.ButtonStyle.secondary, row=1)
    async def show_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        # This can be done at any time, regardless of whose turn it is
        if not any(player is self.state for player in self.game.players):
            return await interaction.response.send_message('You are not in the game.', ephemeral=True)

        if not self.state.folded:
            return await interaction.response.send_message('You have not folded this hand.', ephemeral=True)

        self.state.show = True
        self.update()
        self.game._last_interactions[interaction.user] = interaction

        # If already showing, update the message
        if self.game.show:
            self.game.show_hands()

        with suppress(*DISCORD_ERRORS):
            await interaction.response.edit_message(content=self.display, view=self)
        if self.game.show:
            await self.game.update_message()


class Poker(discord.ui.View):
    def __init__(self, ctx: Context, bet: OpenBet, *, buy_in: int, small_blind: int, big_blind: int) -> None:
        # Inactivity is handled by _reset_timer, as what happens depends on the state of the game
        super().__init__(timeout=None)

        self.ctx: Context = ctx
        self.coin = (
            Emojis.coin
            if not ctx.interaction and ctx.guild and ctx.channel.permissions_for(ctx.guild.me).external_emojis
            or ctx.interaction and ctx.interaction.app_permissions.external_emojis
            else '\U0001fa99'
        )
        self.host: discord.User = ctx.author
        self.players: list[PokerState] = []
        self.community_cards: list[Card] = []
        # Everyone in the queue has already paid the buy-in
        self.queue: dict[discord.User, TypedInteraction | None] = {ctx.author: None}
        # What everyone at the table is refunded if the bot stops, which is what they had at the start of the hand
        self._open_bets: dict[discord.User, OpenBet] = {ctx.author: bet}
        self._joining: set[discord.User] = set()  # seats reserved for users who are currently paying
        self._last_interactions: dict[discord.User, TypedInteraction] = {}
        self.deck: Deck = Deck()

        self.show: bool = False
        self.winners: list[PokerState] = []
        self.hands: dict[PokerState, PokerHand] = {}
        self.message: discord.Message | None = None
        self._starting: bool = False  # whether the message for the current hand is still being sent

        self.buy_in: int = buy_in
        self.small_blind: int = small_blind
        self.big_blind: int = big_blind
        self.dealer_idx: int = -1
        self.turn_idx: int = 0
        self.bet: int = 0
        self.pot: int = 0  # all chips from previous rounds of this hand, including side pots
        self.won_pots: list[int] = []  # only used for displaying the pots after they were paid out
        self.base_raise: int = self.big_blind

        self._tasks: set[asyncio.Task[None]] = set()
        self._timer: asyncio.Task[None] | None = None
        self.turn_expires_at: datetime | None = None
        self._reset_timer()
        self.update()

    async def on_error(self, interaction: TypedInteraction, error: Exception, item: discord.ui.Item, /) -> None:
        if not await _user_view_on_error(interaction, error):
            await super().on_error(interaction, error, item)

    async def interaction_check(self, interaction: TypedInteraction) -> bool:
        if not self.players or self.show:
            self._reset_timer()
        return True

    def _create_task(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = self.ctx.bot.loop.create_task(coro)
        self._tasks.add(task)  # tasks have to be referenced somewhere, or else they could disappear
        task.add_done_callback(self._tasks.discard)
        return task

    def _reset_timer(self) -> None:
        """(Re)starts the timer for whatever the game is currently waiting for."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self.is_finished():
            return

        self.turn_expires_at = None
        if not self.players:
            seconds = LOBBY_TIMEOUT
        elif self.show:
            seconds = INTERMISSION_TIMEOUT
        else:
            seconds = TURN_TIMEOUT
            self.turn_expires_at = discord.utils.utcnow() + timedelta(seconds=seconds)
        self._timer = self._create_task(self._run_timer(seconds))

    async def _run_timer(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self._timer = None  # or else starting the next timer would cancel this very task

        if not self.players or self.show:
            return await self.close()

        state = self.current_turn
        if self.bet > state.invested:
            self.fold(state)
        else:
            self.check_or_call(state)
        self.update()
        await self.update_message()

    @property
    def dealer(self) -> PokerState:
        return self.players[self.dealer_idx % len(self.players)]

    @property
    def small_blind_player(self) -> PokerState:
        return self.players[(self.dealer_idx + 1) % len(self.players)]

    @property
    def big_blind_player(self) -> PokerState:
        return self.players[(self.dealer_idx + 2) % len(self.players)]

    @property
    def previous_turn(self) -> PokerState:
        return self.players[(self.turn_idx - 1) % len(self.players)]

    @property
    def current_turn(self) -> PokerState:
        return self.players[self.turn_idx % len(self.players)]

    def next_game(self) -> None:
        """Starts a new game."""
        self.deck.reset()
        self.deck.shuffle()
        self.show = False
        self.winners = []

        self.community_cards = []
        for player in self.players:
            player.stop_view()

        self.players = [player for player in self.players if player.can_play]
        for player in self.players:
            player.reset(self.deck.draw_many(2))
            player.interaction = self._last_interactions.pop(player.user, player.interaction)
        self.players.extend(
            PokerState(user, itx, bet=self.buy_in, hand=self.deck.draw_many(2))
            for user, itx in self.queue.items()
        )
        self.queue.clear()
        self._ensure_host()

        self.pot = 0
        self.won_pots = []
        self.dealer_idx += 1
        if len(self.players) == 2:
            first_turn = self.dealer_idx + 1
        else:
            first_turn = self.dealer_idx + 3

        self.small_blind_player.raise_bet(self.small_blind)
        self.small_blind_player.last_action = f'Small Blind {self.small_blind_player.invested:,}'

        self.big_blind_player.raise_bet(self.big_blind)
        self.big_blind_player.last_action = f'Big Blind {self.big_blind_player.invested:,}'

        self.bet = self.big_blind
        self.base_raise = self.big_blind

        if not self._find_turn(first_turn):  # the blinds already put everyone all-in
            self.next_round()
        self._reset_timer()

    def show_hands(self) -> None:
        self.show = True
        self.hands = {
            player: player.calculate_hand(self.community_cards)
            for player in self.players
            if player.show or self.community_cards and not player.folded
        }

        for player in self.players:
            if not player.folded:
                player.last_action = ''

    def side_pots(self) -> list[tuple[int, list[PokerState]]]:
        """Splits the pot by who is able to win it, main pot first.

        A player can only win as much from every other player as they have bet themselves.
        """
        bets = {player: player.contributed - player.invested for player in self.players}
        pots, previous = [], 0

        for level in sorted({bet for player, bet in bets.items() if not player.folded and bet > 0}):
            amount = sum(min(bet, level) - min(bet, previous) for bet in bets.values())
            pots.append((amount, [player for player, bet in bets.items() if not player.folded and bet >= level]))
            previous = level

        # Someone who has bet more than anyone who is still playing has left
        if pots and (rest := self.pot - sum(amount for amount, _ in pots)):
            amount, players = pots[-1]
            pots[-1] = amount + rest, players

        return pots

    def _return_uncalled_bet(self) -> None:
        """Returns the part of the highest bet which nobody else has matched."""
        highest = max(self.players, key=lambda player: player.contributed)
        others = max((player.contributed for player in self.players if player is not highest), default=0)
        if highest.folded or highest.contributed <= others:
            return

        uncalled = highest.contributed - others
        highest.contributed -= uncalled
        highest.remaining += uncalled
        self.pot -= uncalled

    def finish_hand(self) -> None:
        """Pays out the pot."""
        self._return_uncalled_bet()

        not_folded = [player for player in self.players if not player.folded]
        pots = self.side_pots() if len(not_folded) > 1 else [(self.pot, not_folded)]
        self.won_pots = [amount for amount, _ in pots]
        self.pot = 0
        for player in self.players:
            player.contributed = 0

        winners = []
        for amount, players in pots:
            if len(players) > 1:
                hands = {player: player.calculate_hand(self.community_cards).cmp_key for player in players}
                best_hand = max(hands.values())
                players = [player for player in players if hands[player] == best_hand]

            # Chips which can't be split go to the first winner(s) after the dealer
            players.sort(key=lambda player: (self.players.index(player) - self.dealer_idx - 1) % len(self.players))
            share, odd_chips = divmod(amount, len(players))
            for i, player in enumerate(players):
                player.remaining += share + (i < odd_chips)
                if player not in winners:
                    winners.append(player)

        self.winners = winners
        self.show_hands()
        self._save_chips()

    async def refresh_card_views(self) -> None:
        for state in self.players.copy():
            if state.edit_cards and state.view:
                state.view.update_buttons()
                with suppress(*DISCORD_ERRORS):
                    await state.edit_cards(content=state.view.display, view=state.view)

    async def update_message(self) -> None:
        if not self.message or not self.players:
            return

        embed = self.game_embed
        try:
            await self.message.edit(embed=embed, view=self)
        except DISCORD_ERRORS:
            # Messages sent through interactions can only be edited through them for 15 minutes
            with suppress(*DISCORD_ERRORS):
                await self.ctx.channel.get_partial_message(self.message.id).edit(embed=embed, view=self)

    def draw_community_cards(self, count: int) -> None:
        self.community_cards.extend(self.deck.draw_many(count))

    def next_round(self) -> None:
        self.bet = 0
        for player in self.players:
            player.done = False
            player.last_action = ''
            self.pot += player.invested
            player.invested = 0

        if sum(not player.folded for player in self.players) <= 1:
            return self.finish_hand()

        if sum(not p.folded and not p.all_in for p in self.players) <= 1:
            self.draw_community_cards(5 - len(self.community_cards))
            return self.finish_hand()

        if len(self.community_cards) == 0:
            self.draw_community_cards(3)
        elif len(self.community_cards) in (3, 4):
            self.draw_community_cards(1)
        else:
            return self.finish_hand()

        self._find_turn(self.dealer_idx + 1)
        self.base_raise = self.big_blind

    def _needs_action(self, state: PokerState) -> bool:
        """Whether this player still has to make a move in this round."""
        if state.folded or state.all_in:
            return False

        others = [player for player in self.players if player is not state and not player.folded]
        if all(player.all_in for player in others):  # there is nobody left to bet against
            return state.invested < max((player.invested for player in others), default=0)
        return not state.done

    def _find_turn(self, start: int) -> bool:
        """Gives the turn to the first player who has to make a move. Returns False if there is no such player."""
        for turn_idx in range(start, start + len(self.players)):
            if self._needs_action(self.players[turn_idx % len(self.players)]):
                self.turn_idx = turn_idx
                return True
        return False

    def next_turn(self) -> None:
        """Advances the turn to the next player."""
        if not self._find_turn(self.turn_idx + 1):
            self.next_round()

        self._reset_timer()
        self._create_task(self.refresh_card_views())

    def fold(self, state: PokerState) -> None:
        """Folds a player's hand, even if it is not their turn."""
        was_current = self.is_turn_of(state)
        state.fold()
        if was_current or not self._needs_action(self.current_turn):
            self.next_turn()

    def check_or_call(self, state: PokerState) -> None:
        call = self.bet - state.invested
        state.raise_bet(call)
        state.last_action = 'Check' if call <= 0 else 'Call' if state.remaining else f'All-in {state.invested:,}'
        state.done = True
        self.next_turn()

    def raise_to(self, state: PokerState, bet: int) -> bool:
        """Raises the bet to the given amount. Returns whether this was possible."""
        cost = bet - state.invested
        all_in = cost == state.remaining
        if not 0 < cost <= state.remaining or not all_in and bet < self.bet + self.big_blind:
            return False

        state.raise_bet(cost)
        state.last_action = f"{'All-in' if all_in else 'Raise'} {bet:,}"
        if bet > self.bet:  # going all-in could also be less than a call
            self.base_raise = max(self.base_raise, bet - self.bet)
            self.bet = bet
            for player in self.players:
                if not player.folded:
                    player.done = False
        state.done = True
        self.next_turn()
        return True

    @property
    def seats(self) -> list[PokerState]:
        """All players who are still in the game. Those who lost everything are out once the hand is over."""
        return [
            player for player in self.players
            if not player.requested_leave and (player.remaining > 0 or not self.show)
        ]

    def _ensure_host(self) -> None:
        """Makes someone else the host if the current one isn't playing anymore."""
        if self.host not in self:
            users = [player.user for player in self.seats] + list(self.queue)
            self.host = next(iter(users), self.host)

    def __contains__(self, item: discord.User) -> bool:
        return any(player.user == item for player in self.seats) or item in self.queue

    def get_state(self, user: discord.User) -> PokerState | None:
        return next((player for player in self.players if player.user == user and not player.requested_leave), None)

    @property
    def pregame_embed(self) -> discord.Embed:
        embed = discord.Embed(color=Colors.primary, timestamp=self.ctx.now)
        embed.set_author(name=f'{self.host.display_name} wants to play Poker', icon_url=self.host.avatar)
        embed.set_footer(text=f'Game will start when {self.host.display_name} clicks the Start button.')
        embed.description = (
            f'Blind: {self.coin} {self.small_blind:,} SB / {self.big_blind:,} BB\n'
            f'Buy-in: {self.coin} **{self.buy_in:,}**\n-# Joining will cost you the buy-in amount.'
        )

        if self.queue:
            embed.add_field(
                name=f'Players ({len(self.queue)}/{MAX_PLAYERS})',
                value='\n'.join(f'- {user.mention}' for user in self.queue),
                inline=False,
            )

        return embed

    @property
    def game_embed(self) -> discord.Embed:
        embed = discord.Embed(color=Colors.secondary, timestamp=self.ctx.now)
        if not self.show:
            embed.set_author(
                name=f'{self.current_turn.user.display_name}\'s Turn',
                icon_url=self.current_turn.user.avatar,
            )
        elif len(self.winners) == 1:
            winner = self.winners[0]
            embed.set_author(name=f'{winner.user.display_name} wins this round!', icon_url=winner.user.avatar)
        else:
            embed.set_author(name='Split Pot')

        description = ''
        em_dash ='\u2014 '
        for i, player in enumerate(self.players):
            if self.show:
                name = player.user.display_name if player not in self.winners else f'**{player.user.display_name}** \U0001f3c6'
            else:
                name = player.user.display_name if self.turn_idx % len(self.players) != i else f'**{player.user.display_name}**'
                name += ' \U0001f518' if self.dealer_idx % len(self.players) == i else ''
            if player.folded:
                name = f'~~{name}~~'
            description += (
                f'{name}: {self.coin} **{max(0, player.remaining):,}** '
                f'{player.last_action and em_dash + player.last_action}'
            )
            if self.show and player in self.hands:
                folded = 'Folded ' if player.folded else ''
                description += f'\n-# {folded}{self.hands[player]}: {player.display_hand}'
            description += '\n'
        embed.description = description

        if self.community_cards:
            embed.description += f"## `{'` `'.join(card.display for card in self.community_cards)}`"

        if not self.show and self.turn_expires_at:
            embed.description += (
                f'\n-# {self.current_turn.user.display_name} will automatically check or fold '
                f'{format_dt(self.turn_expires_at, "R")}'
            )

        # embed.add_field(
        #     name='Community Cards',
        #     value=f"### `{'` `'.join(card.display for card in self.community_cards)}`"
        #     if self.community_cards else 'Preflop',
        #     inline=False,
        # )
        embed.add_field(name='Bet', value=f'{self.coin} **{self.bet:,}**')
        pots = self.won_pots if self.show else [amount for amount, _ in self.side_pots()]
        embed.add_field(name='Pot', value=f'{self.coin} **{sum(pots[:1]):,}**')
        if side_pot := sum(pots[1:]):
            embed.add_field(name='Side Pot', value=f'{self.coin} **{side_pot:,}**')
        embed.set_footer(
            text=f'{self.small_blind:,}/{self.big_blind:,} Stake \u2022 Hosted by {self.host.display_name}',
            icon_url=self.host.avatar,
        )
        return embed

    def update(self) -> None:
        self.clear_items()
        self.join_button.label = f'Join ({self.buy_in:,} Buy-in)'
        self.add_item(self.join_button)
        self.add_item(self.leave_button)
        self.leave_button.label = 'Leave / Cash out' if self.players else 'Leave'

        if not self.players:
            self.add_item(self.start_button)
            return
        elif self.show:
            self.add_item(self.next_game_button)
            return
        else:
            self.add_item(self.view_button)

    @discord.ui.button(label='Join', style=discord.ButtonStyle.success)
    async def join_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if interaction.user in self or interaction.user in self._joining:
            return await interaction.response.send_message('You are already in the game.', ephemeral=True)

        if len(self.seats) + len(self.queue) + len(self._joining) >= MAX_PLAYERS:
            return await interaction.response.send_message('The game is full.', ephemeral=True)

        self._joining.add(interaction.user)
        try:
            record = await self.ctx.db.get_user_record(interaction.user.id)
            if record.wallet < self.buy_in:
                return await interaction.response.send_message(
                    f'The buy-in for this poker game is {self.coin} **{self.buy_in:,}**, '
                    f'but you only have {self.coin} **{record.wallet:,}**.',
                    ephemeral=True,
                )

            bet = await record.place_bet(self.buy_in)
            if not self.is_finished():
                self._open_bets[interaction.user] = bet
                self.queue[interaction.user] = interaction
        finally:
            self._joining.discard(interaction.user)

        if self.is_finished():
            await bet.settle(self.buy_in)
            return await interaction.response.send_message('This poker game has already ended.', ephemeral=True)

        self._ensure_host()
        message = (
            f'You paid the buy-in of {Emojis.coin}**{self.buy_in:,}** and joined the game.\n'
            f'{Emojis.Expansion.standalone} You now have {Emojis.coin} **{record.wallet:,}**'
        )
        if not self.players:
            await interaction.response.edit_message(embed=self.pregame_embed)
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(f'{message}\n-# You will play next round.', ephemeral=True)

    async def _pay(self, user: discord.User, amount: int, *, rejoin: bool = False) -> None:
        """Pays out someone who leaves the table. If rejoin is set, then they pay the buy-in again at the same time."""
        bet = self._open_bets.pop(user, None)
        if bet is None:  # they already left, but some of their chips were returned because the hand was cancelled
            if amount:
                await self.ctx.db.get_user_record(user.id, fetch=False).add(wallet=amount)
            return

        try:
            next_bet = await bet.settle(amount, next_bet=self.buy_in if rejoin else 0)
        except InsufficientFunds:
            self._open_bets[user] = bet  # they can still be paid without rejoining
            raise
        except Exception:
            # These coins were already taken off the table, so at least make it possible to restore them
            log.error('Failed to pay %s coins from poker to user %s', amount, user.id)
            raise
        if next_bet:
            self._open_bets[user] = next_bet

    def _save_chips(self) -> None:
        """Updates what everyone is refunded if the bot stops. This is done after every hand."""
        for player in self.players:
            if player.requested_leave or not (bet := self._open_bets.get(player.user)):
                continue
            if player.remaining:
                self._create_task(self._save_bet(bet.set_refund(player.remaining)))
            else:
                del self._open_bets[player.user]
                self._create_task(self._save_bet(bet.settle()))

    @staticmethod
    async def _save_bet(coro: Coroutine[Any, Any, Any]) -> None:
        try:
            await coro
        except Exception as exc:  # this only matters if the bot stops
            log.exception('Failed to save poker chips', exc_info=exc)

    async def cash_out(self, state: PokerState, *, auto_join: bool = False) -> discord.Embed:
        """Moves all chips of a player back to their wallet, which removes them from the table.

        If auto_join is set, then they also pay the buy-in for the next game if they can afford it.
        """
        record = self.ctx.db.get_user_record(state.user.id, fetch=False)
        # Take the chips before anything else happens, so that they can't be cashed out twice
        amount, state.remaining = state.remaining, 0
        state.requested_leave = True

        if auto_join:
            self._joining.add(state.user)
            try:
                await self._pay(state.user, amount, rejoin=True)
                if self.is_finished():
                    auto_join = False
                    await self._pay(state.user, self.buy_in)
                else:
                    self.queue[state.user] = state.interaction
            except InsufficientFunds:
                auto_join = False
                await self._pay(state.user, amount)
            finally:
                self._joining.discard(state.user)
        else:
            await self._pay(state.user, amount)

        profit = amount - state.bet
        try:
            await _handle_quests(self.ctx, record, bet=state.bet, profit=profit)
        except Exception as exc:
            log.exception('Failed to update quests of %s after playing poker', state.user.id, exc_info=exc)

        embed = discord.Embed(
            color=Colors.success if profit > 0 else Colors.error if profit < 0 else Colors.warning
        )
        embed.set_author(name=f'{state.user.display_name}: Cash out', icon_url=state.user.avatar)
        exp = Emojis.Expansion.standalone if self.coin == Emojis.coin else '\u2937'
        extra = (
            f'-# You also repaid the buy-in of {self.coin} **{self.buy_in:,}**\n'
            f'-# Leave the game to receive back the buy-in.\n'
        ) if auto_join else ''
        embed.add_field(
            name=f'Cashed out {self.coin} **{amount:,}**',
            value=(
                f'You {"profited" if profit > 0 else "lost"} {self.coin} **{abs(profit):,}**.\n{extra}'
                f'{exp} You now have {self.coin} **{record.wallet:,}**'
            ) if profit else 'You broke even.'
        )
        return embed

    async def lobby(self, interaction: TypedInteraction) -> None:
        """Returns to the lobby because there aren't enough players left to start another hand."""
        if not self.players or self.is_finished():
            return

        players, self.players = self.players, []
        message, self.message = self.message, None
        self.show = False
        self.community_cards = []
        self.update()
        self._reset_timer()

        # cash out to remaining player
        for player in players:
            player.stop_view()
            if player.can_play:
                embed = await self.cash_out(player, auto_join=True)
                embed.set_footer(text='Automatically cashed out because all players left')
                if itx := player.interaction:
                    if player.message:
                        self._create_task(self._delete(player.message))
                    with suppress(*DISCORD_ERRORS):
                        await itx.followup.send(embed=embed, ephemeral=True)

        if message:
            await self._delete(message)

        if not self.queue:
            return await self.close()

        self._ensure_host()
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
            self.message = await interaction.followup.send(embed=self.pregame_embed, view=self, wait=True)
        except DISCORD_ERRORS:
            await self.close()

    @staticmethod
    async def _delete(message: discord.Message) -> None:
        with suppress(*DISCORD_ERRORS):
            await message.delete()

    async def close(self) -> None:
        """Ends the game and returns everything which is still on the table."""
        if self.is_finished():
            return

        embeds = [self.game_embed] if self.players and self.show else []
        self.stop()
        self._reset_timer()

        payouts = [(user, self.buy_in, None) for user in self.queue]
        self.queue.clear()
        players, self.players = self.players, []
        for player in players:
            player.stop_view()
            # If a hand is still being played, then it doesn't count
            player.remaining += player.contributed
            player.contributed = player.invested = 0
            if player.remaining:
                payouts.append((player.user, player.remaining, player))
        self.pot = 0

        lines = []
        for user, amount, player in payouts:
            try:
                if player:
                    await self.cash_out(player)
                else:
                    await self._pay(user, amount)
            except Exception as exc:
                # The others should still be paid
                log.exception('Failed to close poker game for user %s', user.id, exc_info=exc)
                continue
            action = 'cashed out' if player else 'was refunded'
            lines.append(f'- {user.mention} {action} {self.coin} **{amount:,}**')

        embed = discord.Embed(color=Colors.warning, description='\n'.join(lines), timestamp=self.ctx.now)
        embed.set_author(name='This poker game has ended')
        embeds.append(embed)

        with suppress(*DISCORD_ERRORS):
            if not self.message:
                if self.ctx.interaction:
                    await self.ctx.interaction.edit_original_response(embeds=embeds, view=None)
                return
            try:
                await self.message.edit(embeds=embeds, view=None)
            except DISCORD_ERRORS:
                await self.ctx.channel.get_partial_message(self.message.id).edit(embeds=embeds, view=None)

    @discord.ui.button(label='Leave', style=discord.ButtonStyle.danger)
    async def leave_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if interaction.user in self.queue:
            self.queue.pop(interaction.user, None)
            self._ensure_host()
            # Return buy-in
            await self._pay(interaction.user, self.buy_in)

            message = f'You left the game! You were refunded the buy-in of {Emojis.coin} **{self.buy_in:,}**.'
            with suppress(*DISCORD_ERRORS):
                if self.players or not self.queue:
                    await interaction.response.send_message(message, ephemeral=True)
                else:
                    await interaction.response.edit_message(embed=self.pregame_embed)
                    await interaction.followup.send(message, ephemeral=True)

            if not self.players and not self.queue:
                await self.close()

        elif state := self.get_state(interaction.user):
            state.requested_leave = True
            if not self.show:
                self.fold(state)
            state.last_action = 'Left'
            self._ensure_host()
            self.update()

            embed = await self.cash_out(state)
            with suppress(*DISCORD_ERRORS):
                await interaction.response.send_message(embed=embed, ephemeral=True)

            if self.show and len(self.seats) + len(self.queue) < 2:
                await self.lobby(interaction)
            else:
                await self.update_message()
        else:
            return await interaction.response.send_message('You are not in the game.', ephemeral=True)

    def is_turn_of(self, state: PokerState) -> bool:
        return bool(self.players) and not self.show and not state.folded and self.current_turn is state

    async def is_current_turn(self, interaction: TypedInteraction, state: PokerState) -> bool:
        if not self.get_state(interaction.user):
            await interaction.response.send_message('You are not in the game.', ephemeral=True)
            return False

        if self.current_turn.user != interaction.user or not self.is_turn_of(state):
            await interaction.response.send_message('It is not your turn.', ephemeral=True)
            return False

        return True

    async def _start_hand(self, interaction: TypedInteraction, content: str) -> None:
        self.next_game()
        self.update()
        self.message = None

        self._starting = True
        try:
            with suppress(*DISCORD_ERRORS):
                await interaction.response.edit_message(content=content, embed=None, view=None)
            if not self.players:  # everyone left in the meantime
                return
            message = await interaction.followup.send(embed=self.game_embed, view=self, wait=True)
        except Exception:
            if self.players:
                await self.close()  # nobody would be able to play
            raise
        finally:
            self._starting = False

        if not self.players:
            return await self._delete(message)
        self.message = message

        turn = self.turn_idx, len(self.community_cards), self.show
        await asyncio.gather(*(self._send_cards(state) for state in self.players))
        if turn != (self.turn_idx, len(self.community_cards), self.show):
            await self.refresh_card_views()

    async def _send_cards(self, state: PokerState) -> None:
        if not state.interaction:
            return

        state.view = view = PokerEphemeralView(self, state)
        with suppress(*DISCORD_ERRORS):
            message = await state.interaction.followup.send(state.display_hand, view=view, ephemeral=True, wait=True)
            if state.view is view and not state.edit_cards:
                state.message = message
                state.edit_cards = message.edit

    @discord.ui.button(label='Start', style=discord.ButtonStyle.primary)
    async def start_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if interaction.user != self.host:
            return await interaction.response.send_message('Only the host can start the game.', ephemeral=True)

        if len(self.queue) < 2:
            return await interaction.response.send_message(
                'You can only start the game with two or more players.',
                ephemeral=True,
            )

        if self.players:  # already started
            return await interaction.response.defer()

        self.queue[self.host] = interaction
        await self._start_hand(interaction, 'Starting...')

    @discord.ui.button(label='View Cards', style=discord.ButtonStyle.secondary)
    async def view_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if state := self.get_state(interaction.user):
            state.interaction = interaction
            state.message = None
            state.edit_cards = None
            self._last_interactions[interaction.user] = interaction

            if not state.view or state.view.is_finished():
                state.view = PokerEphemeralView(self, state)
            state.view.update_buttons()
            await interaction.response.send_message(state.view.display, view=state.view, ephemeral=True)
            state.edit_cards = interaction.edit_original_response
            return
        await interaction.response.send_message('You are not in the game.', ephemeral=True)

    @discord.ui.button(label='Next Game', style=discord.ButtonStyle.primary)
    async def next_game_button(self, interaction: TypedInteraction, _button: discord.ui.Button) -> Any:
        if interaction.user != self.host:
            return await interaction.response.send_message('Only the host can use this button.', ephemeral=True)

        if not self.show or self._starting:  # already started
            return await interaction.response.defer()

        self._last_interactions[self.host] = interaction
        if len(self.seats) + len(self.queue) < 2:
            return await self.lobby(interaction)

        await self._start_hand(interaction, 'Starting next game...')
