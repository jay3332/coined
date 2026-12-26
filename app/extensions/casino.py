from __future__ import annotations

import asyncio
import random
from collections import defaultdict
from enum import Enum
from math import comb
from textwrap import dedent
from typing import Any, ClassVar, Final, Generic, Iterable, Iterator, NamedTuple, TYPE_CHECKING, TypeVar

import discord
from discord import app_commands
from discord.ext.commands import max_concurrency, BucketType
from discord.utils import format_dt

from app.core import (
    BAD_ARGUMENT, Cog, Context, EDIT, HybridContext, REPLY, command, lock_transactions, simple_cooldown,
    user_max_concurrency,
)
from app.core.flags import Flags, flag, store_true
from app.core.helpers import process_message
from app.data.items import Items
from app.data.quests import QuestTemplates
from app.util.common import pluralize
from app.util.converters import CashOutMultiplier, CasinoBet
from app.util.structures import DottedDict
from app.util.types import CommandResponse, TypedInteraction
from app.util.views import FollowUpButton, UserView
from config import Colors, Emojis

if TYPE_CHECKING:
    from app.database import OpenBet, UserRecord

CardT = TypeVar('CardT', bound='Card')


class CasinoGameView(UserView):
    """A game which has already been paid for, and pays out when it ends.

    ``stop`` must be called before anything is awaited when the game ends, so that it can only end once.
    The bet has to be settled even if nothing is paid out, or else it will be given back when the bot restarts.
    """

    busy: bool = False

    async def interaction_check(self, interaction: TypedInteraction) -> bool:
        if not await super().interaction_check(interaction):
            return False

        # Clicks made right before the game ended may still arrive afterwards
        if self.busy or self.is_finished():
            await interaction.response.defer()
            return False

        return True


class ScratchCell(Enum):
    empty = 0
    lose = 1
    coin = 2
    medal = 3
    trophy = 4
    crown = 5
    star = 6
    spinning_coin = 7


class ScratchCellInfo(NamedTuple):
    emoji: str | None
    chance: float
    max_occurences: int | None = None
    style: discord.ButtonStyle = discord.ButtonStyle.primary
    profit: float | None = None


class ScratchButton(discord.ui.Button['ScratchView']):
    def __init__(self, cell: ScratchCell, info: ScratchCellInfo, row: int):
        self.cell: ScratchCell = cell
        self.info: ScratchCellInfo = info
        self.scratched: bool = False

        super().__init__(style=discord.ButtonStyle.secondary, row=row, label='\u200b')

    async def callback(self, interaction: TypedInteraction) -> None:
        view = self.view  # Removing this item from the view would unset it
        if self.scratched:
            return await interaction.response.defer()

        self.scratched = self.disabled = True
        view.scratches -= 1

        match self.cell, self.info:
            case ScratchCell.empty, _:
                message = 'Empty cell.'
            case ScratchCell.lose, _:
                message = f'{self.info.emoji} You scratched a skull and you lose your bet.'
            case _, info:
                view.multiplier += info.profit
                message = f'Scratched {info.emoji} {Emojis.arrow} {Emojis.coin} **+{view.bet * info.profit:,.0f}** (+{info.profit:.0%})'
            case _:
                raise

        self.emoji = self.info.emoji
        self.style = self.info.style

        view.description.append(f'{5 - view.scratches}. {message}')
        view.update_embed(self.cell)

        if self.cell is ScratchCell.lose:
            view.multiplier = 0
            await view.finish('You scratched off a skull emoji.')
        elif view.scratches <= 0:
            await view.finish('You did not scratch off any profitable cells.')

        await interaction.response.edit_message(embed=view.embed, view=view)


class ScratchView(CasinoGameView):
    SCRATCH_CELLS: Final[ClassVar[dict[ScratchCell, ScratchCellInfo]]] = {
        ScratchCell.empty: ScratchCellInfo(emoji=None, chance=0.5),
        ScratchCell.lose: ScratchCellInfo(emoji='\U0001f480', chance=0, max_occurences=1, style=discord.ButtonStyle.red),  # add manually
        ScratchCell.coin: ScratchCellInfo(emoji='<:coin:896432147152400394>', chance=0.24, max_occurences=8, profit=0.3),
        ScratchCell.medal: ScratchCellInfo(emoji='\U0001f3c5', chance=0.1, max_occurences=4, profit=0.5),
        ScratchCell.trophy: ScratchCellInfo(emoji='\U0001f3c6', chance=0.04, max_occurences=3, profit=0.8),
        ScratchCell.crown: ScratchCellInfo(emoji='\U0001f451', chance=0.015, max_occurences=3, profit=1.2),
        ScratchCell.star: ScratchCellInfo(emoji='\U0001f320', chance=0.0045, max_occurences=2, profit=2),
        ScratchCell.spinning_coin: ScratchCellInfo(emoji='<a:spinning_coin:939937188836147240>', chance=0.001, max_occurences=1, profit=4),
    }

    if TYPE_CHECKING:
        cells: list[list[ScratchCell]]

    def __init__(self, ctx: Context, bet: OpenBet) -> None:
        super().__init__(ctx.author, timeout=120)
        self.fill_cells()
        self.update_buttons()
        self.ctx: Context = ctx
        self.record = ctx.db.get_user_record(ctx.author.id, fetch=False)

        self.scratches: int = 5
        self.multiplier: float = 0
        self.open_bet: OpenBet = bet
        self.bet: int = bet.amount
        self.description: list[str] = []

        self.embed = embed = discord.Embed(color=Colors.primary, timestamp=ctx.now)
        embed.description = f'Press a button to scratch it off! You have {self.scratches} scratches left.'
        embed.set_author(name=f'{ctx.author.name}: Scratch-off ticket', icon_url=ctx.author.display_avatar)

    def fill_cells(self):
        cells = []
        occurences = defaultdict(int)

        for _ in range(5):
            row = []
            for _ in range(3):
                cell = random.choices(*zip(*(
                    (key, info.chance) for key, info in self.SCRATCH_CELLS.items()
                    if info.max_occurences is None or occurences[key] < info.max_occurences
                )))[0]

                occurences[cell] += 1
                row.append(cell)

            cells.append(row)

        cells[random.randint(0, 4)][random.randint(0, 2)] = ScratchCell.lose
        self.cells = cells

    @discord.utils.cached_property
    def table_text(self) -> str:
        def emoji_of(cell: ScratchCell) -> str:
            return self.SCRATCH_CELLS[cell].emoji

        return dedent(f"""
            {emoji_of(ScratchCell.lose)} = Automatic loss
            {emoji_of(ScratchCell.coin)} = +30% of bet
            {emoji_of(ScratchCell.medal)} = +50% of bet
            {emoji_of(ScratchCell.trophy)} = +80% of bet
            {emoji_of(ScratchCell.crown)} = +120% of bet
            {emoji_of(ScratchCell.star)} = +200% (2x) of bet
            {emoji_of(ScratchCell.spinning_coin)} = +400% (4x) of bet
        """)

    def update_buttons(self) -> None:
        self.clear_items()

        for i, row in enumerate(self.cells):
            for cell in row:
                self.add_item(ScratchButton(cell, self.SCRATCH_CELLS[cell], i))

        self.add_item(FollowUpButton(self.table_text, label='View Scratch Key', style=discord.ButtonStyle.green, row=4))

    def update_embed(self, cell: ScratchCell | None = None) -> None:
        self.embed.description = '\n'.join(self.description)
        if self.scratches and (cell is None or cell is not ScratchCell.lose):
            self.embed.description += pluralize(f'\nYou have {self.scratches} scratch(es) left.')

        if self.multiplier:
            self.embed.remove_field(0)
            self.embed.add_field(name='Return', value=f'{Emojis.coin} {self.bet * self.multiplier:,.0f} ({self.multiplier:.0%})')

    def disable_items(self) -> None:
        for child in self.children:
            if not isinstance(child, ScratchButton):
                continue

            child.disabled = True
            if not child.scratched:
                child.emoji = child.info.emoji

    async def finish(self, message: str) -> None:
        """Ends the game and pays out what was scratched off. The message is only shown if that was nothing."""
        self.stop()
        self.disable_items()
        self.embed.clear_fields()

        if not self.multiplier:
            await self.open_bet.settle()
            self.embed.colour = Colors.error
            self.embed.add_field(
                name='You got nothing!',
                value=message + f'\nYou now have {Emojis.coin} **{self.record.wallet:,}**.',
            )
            await _handle_quests(self.ctx, self.record, bet=self.bet)
            return

        gain = round(self.bet * self.multiplier)
        profit = gain - self.bet
        await self.open_bet.settle(gain)
        await _handle_quests(self.ctx, self.record, bet=self.bet, profit=profit)

        self.embed.colour = Colors.success if profit > 0 else Colors.warning
        self.embed.add_field(
            name=f'You got {Emojis.coin} **{gain:,}**! ({self.multiplier:.0%})',
            value=f'Profit: {Emojis.coin} **{profit:+,}**\nYou now have {Emojis.coin} **{self.record.wallet:,}**.'
        )

    async def finish_timeout(self) -> None:
        self.embed.description = '\n'.join((*self.description, 'You ran out of time!'))
        await self.finish('You did not scratch off any profitable cells in time.')


class CardSuit(Enum):
    spades   = 0
    hearts   = 1
    diamonds = 2
    clubs    = 3

    def __str__(self) -> str:
        return self.name.title()

    def __repr__(self) -> str:
        return f'<CardSuit.{self.name}>'

    @property
    def emoji(self) -> str:
        return {
            CardSuit.spades: '\u2660',
            CardSuit.hearts: '\u2665',
            CardSuit.diamonds: '\u2666',
            CardSuit.clubs: '\u2663',
        }[self]


class CardRank(Enum):
    ace   = 1
    two   = 2
    three = 3
    four  = 4
    five  = 5
    six   = 6
    seven = 7
    eight = 8
    nine  = 9
    ten   = 10
    jack  = 11
    queen = 12
    king  = 13

    def __str__(self) -> str:
        match self:
            case CardRank.ace:
                return 'A'
            case CardRank.jack:
                return 'J'
            case CardRank.queen:
                return 'Q'
            case CardRank.king:
                return 'K'
            case _:
                return str(self.value)

    def __repr__(self) -> str:
        return f'<CardRank.{self.name}>'

    def __lt__(self, other: CardRank) -> bool:
        return self.value < other.value

    @property
    def poker_rank(self) -> int:
        return self.value if self is not CardRank.ace else 14

    @property
    def rank_value(self) -> int:
        match self:
            case CardRank.jack | CardRank.queen | CardRank.king:
                return 10
            case _:
                return self.value


class Card(NamedTuple):
    suit: CardSuit
    rank: CardRank

    def __str__(self) -> str:
        return f'{self.rank} of {self.suit}'

    def __repr__(self) -> str:
        return f'<Card: {self}>'

    @property
    def display(self) -> str:
        return f'{self.suit.emoji} {self.rank}'


class Deck(Generic[CardT]):
    def __init__(self, count: int = 1, *, cls: type[CardT] = Card) -> None:
        self.cards: list[CardT] = []
        self.reset(count, cls=cls)

    def reset(self, count: int = 1, *, cls: type[CardT] = Card) -> None:
        self.cards.clear()
        for _ in range(count):
            self.cards.extend(self.generate(cls=cls))

    def shuffle(self) -> None:
        random.shuffle(self.cards)

    @staticmethod
    def generate(*, cls: type[CardT] = Card) -> Iterable[CardT]:
        for suit in CardSuit:
            for rank in CardRank:
                yield cls(suit, rank)

    def draw(self) -> CardT:
        return self.cards.pop()

    def draw_many(self, n: int) -> list[CardT]:
        return [self.draw() for _ in range(n)]

    def __len__(self) -> int:
        return len(self.cards)

    def __iter__(self) -> Iterator[CardT]:
        return iter(self.cards)

    def __repr__(self) -> str:
        return f'<Deck of {len(self.cards)}>'


class BlackjackCard(Card):
    @property
    def value(self) -> int:
        return self.rank.rank_value


class BlackjackHand(NamedTuple):
    cards: list[BlackjackCard]

    @property
    def total(self) -> int:
        """In blackjack, aces can be either 1 or 11 depending on the rest of the hand."""
        total = sum(card.value for card in self.cards)
        # Counting more than one ace as 11 would always go over 21
        if total + 10 <= 21 and any(card.rank is CardRank.ace for card in self.cards):
            total += 10
        return total

    @property
    def natural(self) -> bool:
        return self.total == 21 and len(self.cards) == 2

    def __repr__(self) -> str:
        return f'<BlackjackHand worth {self.total}: {self.cards}>'

    @property
    def full_display(self) -> str:
        """Displays the hand with all cards visible."""
        return ' '.join(f'`{card.display}`' for card in self.cards)

    @property
    def hidden_display(self) -> str:
        """Displays the hand with only the first card visible."""
        return ' '.join(f'`{card.display}`' if i == 0 else '`?`' for i, card in enumerate(self.cards))


class Blackjack(CasinoGameView):
    """Implements a game of Blackjack. The bet should already be taken from the player."""

    def __init__(self, ctx: Context, *, bet: OpenBet, record: UserRecord) -> None:
        super().__init__(ctx.author, timeout=60)

        self.ctx = ctx
        self.record = record
        self.open_bet: OpenBet = bet
        self.bet: int = bet.amount
        self._embed = discord.Embed(color=Colors.secondary, timestamp=ctx.now).set_author(
            name=f'{ctx.author}: Blackjack Game', icon_url=ctx.author.avatar,
        )

        # setup blackjack
        self.deck: Deck[BlackjackCard] = Deck(2, cls=BlackjackCard)  # blackjack is usually played with 1-8 decks
        self.deck.shuffle()
        # draw cards
        self.player: BlackjackHand = BlackjackHand(self.deck.draw_many(2))
        self.dealer: BlackjackHand = BlackjackHand(self.deck.draw_many(2))
        self.doubled_down: bool = False

        if record.wallet < self.bet:
            self.double_down.disabled = True

    def make_embed(self) -> discord.Embed:
        embed = self._embed.copy()
        embed.clear_fields()

        embed.description = f'**Bet:** {Emojis.coin} {self.bet:,}'
        if self.doubled_down:
            embed.description += '\n**Doubled down:** Your bet has been doubled.'

        embed.add_field(name=f'{self.ctx.author}: **{self.player.total}**', value=self.player.full_display)
        if self.is_finished():
            embed.add_field(name=f'Dealer: **{self.dealer.total}**', value=self.dealer.full_display)
            embed.set_footer(text=f'Next card: {self.deck.cards[-1].display if self.deck.cards else "None"}')
        else:
            embed.add_field(name=f'Dealer', value=self.dealer.hidden_display)

        return embed

    async def handle_lose(self, message: str) -> discord.Embed:
        self.stop()
        await self.open_bet.settle()
        embed = self.make_embed()
        embed.colour = Colors.error
        await _handle_quests(self.ctx, self.record, bet=self.bet)

        embed.add_field(
            name=f"**{message}**",
            value=dedent(f'''
                You lost {Emojis.coin} **{self.bet:,} coins**.
                You now have {Emojis.coin} **{self.record.wallet:,}**.
            '''),
            inline=False,
        )
        return embed

    async def lose(self, interaction: TypedInteraction, message: str) -> None:
        embed = await self.handle_lose(message)
        await interaction.response.edit_message(embed=embed, view=None)

    async def handle_win(self, message: str) -> discord.Embed:
        self.stop()
        multiplier = random.uniform(0.7, 1.0)
        adjustment, adjusted_text = Casino.adjust_multiplier(self.record, modification=0.6)
        multiplier += adjustment
        profit = round(self.bet * multiplier)
        await self.open_bet.settle(self.bet + profit)
        await _handle_quests(self.ctx, self.record, bet=self.bet, profit=profit)

        embed = self.make_embed()
        embed.colour = Colors.success
        embed.add_field(
            name=f"**{message}**",
            value=dedent(f"""
                You won {Emojis.coin} **{profit:,} coins**.
                Multiplier: **{multiplier:.1%}**{adjusted_text}
                You now have {Emojis.coin} **{self.record.wallet:,}**.
            """),
            inline=False,
        )
        return embed

    async def win(self, interaction: TypedInteraction, message: str) -> None:
        embed = await self.handle_win(message)
        await interaction.response.edit_message(embed=embed, view=None)

    async def handle_tie(self, message: str) -> discord.Embed:
        self.stop()
        await self.open_bet.settle(self.bet)
        embed = self.make_embed()
        embed.colour = Colors.warning
        embed.add_field(
            name=f"**{message}**",
            value=dedent(f"""
                You neither won nor lost any coins.
                You still have {Emojis.coin} **{self.record.wallet:,}**.
            """),
            inline=False,
        )
        await _handle_quests(self.ctx, self.record, bet=self.bet)
        return embed

    async def tie(self, interaction: TypedInteraction, message: str) -> None:
        embed = await self.handle_tie(message)
        await interaction.response.edit_message(embed=embed, view=None)

    async def handle_hit(self, interaction: TypedInteraction) -> None:
        self.player.cards.append(self.deck.draw())
        if self.player.total > 21:
            return await self.lose(interaction, 'Bust! You went over 21!')

        # Automatically stand if the player has 21
        if self.player.total == 21:
            await self.handle_stand(interaction)

    @discord.ui.button(label='Hit', style=discord.ButtonStyle.success)
    async def hit(self, interaction: TypedInteraction, _: discord.ui.Button) -> None:
        await self.handle_hit(interaction)
        if self.is_finished():
            return
        await interaction.response.edit_message(embed=self.make_embed())

    async def handle_stand(self, interaction: TypedInteraction) -> None:
        while self.dealer.total < 17:
            self.dealer.cards.append(self.deck.draw())

        if self.dealer.total > 21:
            return await self.win(interaction, 'Dealer bust!')

        if self.player.total > self.dealer.total:
            return await self.win(interaction, 'You beat the dealer!')
        elif self.player.total == self.dealer.total:
            return await self.tie(interaction, 'You tied with the dealer!')

        return await self.lose(interaction, 'Dealer beat you!')

    @discord.ui.button(label='Stand', style=discord.ButtonStyle.secondary)
    async def stand(self, interaction: TypedInteraction, _: discord.ui.Button) -> None:
        await self.handle_stand(interaction)

    @discord.ui.button(label='Double Down', style=discord.ButtonStyle.primary)
    async def double_down(self, interaction: TypedInteraction, button: discord.ui.Button) -> None:
        # Nothing else may be played while the extra bet is being taken
        self.busy = True
        try:
            raised = await self.open_bet.raise_by(self.bet)
        finally:
            self.busy = False

        if self.is_finished():  # Timed out in the meantime
            if raised:
                await self.record.add(wallet=self.bet)
            return await interaction.response.defer()

        self.bet *= 2
        self.doubled_down = True
        button.disabled = True

        await self.handle_hit(interaction)
        if self.is_finished():
            return

        await self.handle_stand(interaction)

    @discord.ui.button(label='Surrender', style=discord.ButtonStyle.danger)
    async def surrender(self, interaction: TypedInteraction, _: discord.ui.Button) -> None:
        await self.lose(interaction, 'You surrendered!')


class SlotsCell(Enum):
    coinhead = 0
    spinning_coin = 1
    seven = 2
    bell = 3
    diamond = 4
    clover = 5
    cherry = 6
    watermelon = 7
    grape = 8

    @property
    def emoji(self) -> str:
        return SLOTS_EMOJI_MAPPING[self]


SLOTS_EMOJI_MAPPING: Final[dict[SlotsCell, str]] = {
    SlotsCell.coinhead: Items.coinhead.emoji,
    SlotsCell.spinning_coin: Items.spinning_coin.emoji,
    SlotsCell.seven: '<:slots_7:1379667368174948402>',
    SlotsCell.bell: '<:slots_bell:1379667379918995536>',
    SlotsCell.diamond: '<:slots_diamond:1379667353217798214>',
    SlotsCell.clover: '<:slots_clover:1379667348499464252>',
    SlotsCell.cherry: '<:slots_cherry:1379667390291247125>',
    SlotsCell.watermelon: '<:slots_watermelon:1379667387464417363>',
    SlotsCell.grape: '<:slots_grape:1379667377658007614>',
}

SLOTS_SPINNING_EMOJIS: Final[list[str]] = [
    '<a:slots_spinning_1:1379667361551876158>',
    '<a:slots_spinning_2:1379667373937660088>',
    '<a:slots_spinning_3:1379667356594475188>',
    '<a:slots_spinning_4:1379667359077236747>',
    '<a:slots_spinning_5:1379667382028603473>',
    '<a:slots_spinning_6:1379667351019982909>',
    '<a:slots_spinning_7:1379667385392304229>',
    '<a:slots_spinning_8:1379667370980806677>',
]

SLOTS_TRIPLE_MULTIPLIERS: Final[dict[SlotsCell, int | float]] = {
    SlotsCell.coinhead: 10,
    SlotsCell.spinning_coin: 8,
    SlotsCell.seven: 7,
    SlotsCell.bell: 6,
    SlotsCell.diamond: 5,
    SlotsCell.clover: 4,
    SlotsCell.cherry: 3,
    SlotsCell.watermelon: 2,
    SlotsCell.grape: 2,
}

SLOTS_DOUBLE_MULTIPLIERS: Final[dict[SlotsCell, int | float]] = {
    SlotsCell.coinhead: 1.8,
    SlotsCell.spinning_coin: 1.5,
    SlotsCell.seven: 1.2,
    SlotsCell.bell: 1,
    SlotsCell.diamond: 1,
    SlotsCell.clover: 0.8,
    SlotsCell.cherry: 0.8,
    SlotsCell.watermelon: 0.6,
    SlotsCell.grape: 0.6,
}


class MinesGemButton(discord.ui.Button['MinesView']):
    def __init__(self, *, row: int) -> None:
        super().__init__(label='\u200b', row=row)
        self.revealed: bool = False

    def reveal(self) -> None:
        self.revealed = True
        self.style = discord.ButtonStyle.success
        self.label = '\U0001f48e'  # Gem
        self.disabled = True

    async def callback(self, interaction: TypedInteraction) -> None:
        view = self.view  # Removing this item from the view would unset it
        if self.revealed:
            return await interaction.response.defer()

        view.gems += 1
        self.reveal()
        view.cash_out.disabled = False

        if view.gems >= view.max_gems:
            await view.cash_out.callback(interaction)
        else:
            embed = view.base_embed
            embed.add_field(name='Return', value=view.return_expansion, inline=False)
            await interaction.response.edit_message(embed=embed, view=view)


class MinesSkullButton(discord.ui.Button['MinesView']):
    def __init__(self, *, row: int) -> None:
        super().__init__(label='\u200b', row=row)

    def reveal(self) -> None:
        self.style = discord.ButtonStyle.danger
        self.label = '\U0001f480'  # Skull
        self.disabled = True

    async def callback(self, interaction: TypedInteraction) -> None:
        view = self.view  # Removing this item from the view would unset it
        view.lost = True
        view.stop()
        view.reveal_all()
        await view.open_bet.settle()

        embed = view.base_embed
        embed.description = ''
        embed.add_field(name='You hit a mine!', inline=False, value=(
            f'You lost {Emojis.coin} **{view.bet:,}**.\n'
            f'{Emojis.Expansion.single} You now have {Emojis.coin} **{view.record.wallet:,}**.'
        ))
        embed.colour = Colors.error

        await _handle_quests(view.ctx, view.record, bet=view.bet)
        await interaction.response.edit_message(embed=embed, view=view)


class MinesView(CasinoGameView):
    """Implements a game of mines and gems."""

    HOUSE_EDGE = 0.02

    def __init__(self, ctx: Context, record: UserRecord, *, bet: OpenBet, size: int = 4, mines: int = 1) -> None:
        super().__init__(ctx.author, timeout=300)
        self.ctx: Context = ctx
        self.record: UserRecord = record
        self.open_bet: OpenBet = bet
        self.bet: int = bet.amount
        self.gems: int = 0
        self.mines: int = mines
        self.size: int = size
        self.lost: bool = False

        self.remove_item(self.cash_out)
        locations = random.sample(range(self.cells), mines)
        for idx in range(self.cells):
            row = idx // self.size
            self.add_item(MinesSkullButton(row=row) if idx in locations else MinesGemButton(row=row))

        self.cash_out.row = self.size
        self.cash_out.disabled = True
        self.add_item(self.cash_out)

    def reveal_all(self) -> None:
        for child in self.children:
            if isinstance(child, (MinesGemButton, MinesSkullButton)):
                child.reveal()
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(label='Cash Out', emoji='\U0001f4b8', style=discord.ButtonStyle.primary)
    async def cash_out(self, interaction: TypedInteraction, _button: discord.ui.Button['MinesView']) -> None:
        embed = await self.handle_cash_out()
        await interaction.response.edit_message(embed=embed, view=self)

    async def handle_cash_out(self) -> discord.Embed:
        self.stop()
        self.reveal_all()

        if self.lost:
            raise RuntimeError('should never have gotten here')

        await self.open_bet.settle(round(self.bet * self.multiplier))
        await _handle_quests(self.ctx, self.record, bet=self.bet, profit=self.prospective_profit)

        expansion = (
            self.return_expansion.replace(Emojis.Expansion.single, Emojis.Expansion.first)
            + f'\n{Emojis.Expansion.last} You now have {Emojis.coin} **{self.record.wallet:,}**.'
        )
        embed = self.base_embed.add_field(name='Profit', value=expansion, inline=False)
        embed.description = ''
        embed.colour = Colors.success
        return embed

    async def handle_timeout(self) -> discord.Embed:
        if self.gems:
            embed = await self.handle_cash_out()
            embed.description = 'You ran out of time, so your gems were cashed out.'
            return embed

        await self.open_bet.settle()
        self.reveal_all()
        embed = self.base_embed
        embed.description = ''
        embed.colour = Colors.error
        embed.add_field(name='You ran out of time!', inline=False, value=(
            f'You did not collect any gems and lost {Emojis.coin} **{self.bet:,}**.\n'
            f'{Emojis.Expansion.single} You now have {Emojis.coin} **{self.record.wallet:,}**.'
        ))
        await _handle_quests(self.ctx, self.record, bet=self.bet)
        return embed

    _GAME_INSTRUCTIONS = (
        'Click on cells to collect gems. If you hit a mine (denoted with a \U0001f480), you will lose your bet.'
    )

    @property
    def base_embed(self) -> discord.Embed:
        embed = discord.Embed(color=Colors.secondary, description=self._GAME_INSTRUCTIONS, timestamp=self.ctx.now)
        embed.add_field(name='Bet', value=f'{Emojis.coin} **{self.bet:,}**')
        s = 's' if self.mines != 1 else ''
        embed.add_field(
            name='Configuration',
            value=f'{self.size}x{self.size} grid, {self.mines} mine{s}'
        )

        embed.set_author(name=f'{self.ctx.author.name}: Mines', icon_url=self.ctx.author.display_avatar)
        return embed

    @property
    def prospective_profit(self) -> int:
        """Calculates the prospective profit based on the current number of gems."""
        return round(self.bet * (self.multiplier - 1))

    @property
    def return_expansion(self) -> str:
        profit_multiplier = self.multiplier - 1
        return (
            f'\U0001f48e {self.gems} {Emojis.arrow} **{self.multiplier:.02f}x** (+{profit_multiplier:.02%})\n'
            f'{Emojis.Expansion.single} {Emojis.coin} **+{self.prospective_profit:,}**'
        )

    @property
    def max_gems(self) -> int:
        return self.cells - self.mines

    @property
    def cells(self) -> int:
        return self.size * self.size

    @property
    def multiplier(self) -> float:
        edge = 1 - self.HOUSE_EDGE if self.cells else 1
        return edge * comb(self.cells, self.gems) / comb(self.max_gems, self.gems)


class MinesFlags(Flags):
    size: int = flag(short='s', default=4)
    mines: int = flag(short='m', default=1)


class PokerFlags(Flags):
    small_blind: int = flag(short='s', aliases=('sb', 'small-blind'), converter=CasinoBet(5, 5000))
    big_blind: int = flag(short='b', aliases=('bb', 'big-blind'), converter=CasinoBet(10, 10000))


class CrashFlags(Flags):
    solo = store_true(short='s')


async def _handle_quests(ctx: Context, record: UserRecord, *, bet: int, profit: int = 0, connection=None) -> None:
    quests = await record.quest_manager.wait()

    if quest := quests.get_active_quest(QuestTemplates.gamble_coins):
        await quest.add_progress(bet, connection=connection)
    if profit > 0:
        if quest := quests.get_active_quest(QuestTemplates.gamble_wins):
            await quest.add_progress(1, connection=connection)
        if quest := quests.get_active_quest(QuestTemplates.gamble_wins_specific_command):
            if ctx.command.qualified_name == quest.quest.extra:
                await quest.add_progress(1, connection=connection)

        if quest := quests.get_active_quest(QuestTemplates.gamble_profit):
            await quest.add_progress(profit, connection=connection)
        if quest := quests.get_active_quest(QuestTemplates.gamble_profit_specific_command):
            if ctx.command.qualified_name == quest.quest.extra:
                await quest.add_progress(profit, connection=connection)


async def _send_game(
    ctx: Context, bet: OpenBet, *payload: Any, view: CasinoGameView | None = None,
) -> None:
    """Sends the first message of a game which was already paid for, giving the bet back if that fails.

    This can't be done around a ``yield``, since commands aren't told about messages which failed to send.
    """
    try:
        await process_message(ctx, (*payload, view, REPLY))
    except BaseException:
        if view is not None:
            if view.is_finished():
                raise
            view.stop()
        await bet.settle(bet.amount)
        raise


class Casino(Cog):
    """Gamble off all of your coins at the casino!"""

    emoji = '\U0001f911'

    @staticmethod
    def _format_roll(roll: tuple[int, int] | list[int]) -> str:
        assert len(roll) == 2

        first, second = roll
        return f"{Emojis.dice[first]} {Emojis.dice[second]}"

    @staticmethod
    def adjust_multiplier(record: UserRecord, *, modification: float = 1.0) -> tuple[float, str]:
        expansion = Emojis.Expansion
        if expiry := record.alcohol_expiry:
            multiplier = 0.25 * modification
            return (
                multiplier,
                f'\n{expansion.first} applied +{multiplier:.0%} multiplier from {Items.alcohol.emoji} Alcohol'
                f'\n{expansion.last} expires {format_dt(expiry, "R")}'
            )
        return 0, ''

    @command(aliases={'diceroll', 'r', 'bet', 'gamble'}, hybrid=True)
    @app_commands.describe(
        bet='The amount of coins to bet. Must be between 200 and 500,000. Use "max" to bet as many coins as possible.',
    )
    @simple_cooldown(1, 25)
    @user_max_concurrency(1)
    @lock_transactions
    async def roll(self, ctx: Context, *, bet: CasinoBet()) -> Any:
        """You and I each will roll a pair of dice. The one with the higher sum wins!"""
        record = await ctx.db.get_user_record(ctx.author.id)
        open_bet = await record.place_bet(bet)

        await _send_game(ctx, open_bet, f'{Emojis.loading} Rolling...')
        await asyncio.sleep(random.uniform(2, 4))

        await record.add_random_exp(10, 15, chance=0.5, ctx=ctx)
        await record.add_random_bank_space(10, 15, chance=0.5)

        their_dice = random.choices(range(1, 7), k=2)
        my_dice = random.randint(2, 6), random.randint(1, 6)

        their_sum = sum(their_dice)
        my_sum = sum(my_dice)

        embed = discord.Embed(timestamp=ctx.now)
        embed.add_field(name=f'Your Roll ({their_sum})', value=self._format_roll(their_dice), inline=True)
        embed.add_field(name=f'My Roll ({my_sum})', value=self._format_roll(my_dice), inline=True)

        if their_sum > my_sum:
            multiplier = random.uniform(0.55, 0.95)
            adjustment, adjusted_text = self.adjust_multiplier(record)
            multiplier += adjustment

            profit = round(bet * multiplier)
            await open_bet.settle(bet + profit)
            await _handle_quests(ctx, record, bet=bet, profit=profit)

            embed.colour = Colors.success
            embed.set_author(name='Winner!', icon_url=ctx.author.display_avatar)

            embed.add_field(name=f'You won {Emojis.coin} **{profit:,}**!', inline=False, value=dedent(f"""
                Multiplier: **{multiplier:.1%}**{adjusted_text}
                You now have {Emojis.coin} **{record.wallet:,}**.
            """))

        elif their_sum == my_sum:
            await open_bet.settle(bet)

            embed.colour = Colors.warning
            embed.set_author(name='Tie!', icon_url=ctx.author.display_avatar)
            embed.add_field(name='**We tied!**', value='You get absolutely nothing, try again next time.', inline=False)

        else:
            await open_bet.settle()
            await _handle_quests(ctx, record, bet=bet)

            embed.colour = Colors.error
            embed.set_author(name='Loser!', icon_url=ctx.author.display_avatar)

            embed.add_field(name='**You lost!**', inline=False, value=dedent(f"""
                You lost {Emojis.coin} **{bet:,}**.
                You now have {Emojis.coin} **{record.wallet:,}**.
            """))

            embed.set_footer(text='Better luck next time!')

        yield '', embed, EDIT

    @command('slots', aliases={'slot', 'sl'}, hybrid=True)
    @app_commands.describe(
        bet='The amount of coins to bet. Must be between 200 and 500,000. Use "max" to bet as many coins as possible.',
    )
    @simple_cooldown(1, 30)
    @user_max_concurrency(1)
    async def slots(self, ctx: Context, *, bet: CasinoBet()) -> CommandResponse:
        """Spin the slot machine and earn coins for matching symbols!"""
        record = await ctx.db.get_user_record(ctx.author.id)
        open_bet = await record.place_bet(bet)

        embed = discord.Embed(color=Colors.warning, timestamp=ctx.now)
        embed.set_author(name=f'{ctx.author.display_name}\'s Slot Machine', icon_url=ctx.author.display_avatar)
        embed.description = f'# **\xbb** {" ".join(random.sample(SLOTS_SPINNING_EMOJIS, k=3))} **\xab**'
        await _send_game(ctx, open_bet, embed)

        slots = [first, second, third] = random.choices(list(SlotsCell), k=3)
        if first is second is third:
            match first:
                case SlotsCell.coinhead: field = '**MEGA MEGA JACKPOT!!!**'
                case SlotsCell.spinning_coin: field = '**MEGA JACKPOT!!**'
                case SlotsCell.seven: field = '**JACKPOT!**'
                case _: field = '**Three in a row!**'

            multiplier = SLOTS_TRIPLE_MULTIPLIERS[first]
        elif first is second or first is third:
            field = 'Two in a row!'
            multiplier = SLOTS_DOUBLE_MULTIPLIERS[first]
        elif second is third:
            field = 'Two in a row!'
            multiplier = SLOTS_DOUBLE_MULTIPLIERS[second]
        else:
            field = 'Loser!'
            multiplier = 0

        embed.description = f'# **\xbb** {" ".join(s.emoji for s in slots)} **\xab**'
        embed.colour = Colors.success if multiplier else Colors.error

        profit = 0
        if multiplier:
            adjustment, adjusted_text = self.adjust_multiplier(record)
            multiplier += adjustment
            profit = round(bet * multiplier)
            await open_bet.settle(profit + bet)

            embed.add_field(name=field, value=dedent(f"""
                You won {Emojis.coin} **{profit:,}**!
                Multiplier: **{multiplier:.1%}**{adjusted_text}
                You now have {Emojis.coin} **{record.wallet:,}**.
            """))
        else:
            await open_bet.settle()
            embed.add_field(
                name=field,
                value=f'You lost {Emojis.coin} **{bet:,}**.\nYou now have {Emojis.coin} **{record.wallet:,}**.',
            )

        await _handle_quests(ctx, record, bet=bet, profit=profit)
        await asyncio.sleep(random.uniform(2.5, 4.0))
        yield embed, EDIT

    @command(aliases={'scratchticket', 'scratch-ticket', 'scratchoff', 'scr'}, hybrid=True)
    @app_commands.describe(
        bet='The amount of coins to bet. Must be between 500 and 500,000. Use "max" to bet as many coins as possible.',
    )
    @simple_cooldown(1, 25)
    @user_max_concurrency(1)
    async def scratch(self, ctx: Context, *, bet: CasinoBet(500)) -> Any:
        """Scratch a scratch-off ticket and hope for profit."""
        record = await ctx.db.get_user_record(ctx.author.id)
        open_bet = await record.place_bet(bet)

        view = ScratchView(ctx, open_bet)
        await _send_game(ctx, open_bet, view.embed, view=view)
        if await view.wait():
            await view.finish_timeout()
            yield view.embed, view, EDIT

    @command(aliases={'bj', '21'}, hybrid=True)
    @app_commands.describe(
        bet='The amount of coins to bet. Must be between 500 and 500,000. Use "max" to bet as many coins as possible.',
    )
    @simple_cooldown(1, 25)
    @user_max_concurrency(1)
    @lock_transactions
    async def blackjack(self, ctx: Context, *, bet: CasinoBet(500)) -> Any:
        """Bet your coins in a game of Blackjack."""
        record = await ctx.db.get_user_record(ctx.author.id)
        open_bet = await record.place_bet(bet)

        game = Blackjack(ctx, bet=open_bet, record=record)
        # Check for blackjack
        if game.player.natural:
            if game.dealer.natural:
                yield await game.handle_tie('Standoff'), REPLY
            else:
                yield await game.handle_win('Blackjack!'), REPLY
            return
        elif game.dealer.natural:
            yield await game.handle_lose('Dealer got blackjack!'), REPLY
            return

        await _send_game(ctx, open_bet, game.make_embed(), view=game)
        if await game.wait():
            yield await game.handle_lose('You ran out of time!'), {'view': None}, EDIT

    @command(aliases={'skulls', 'mn'}, hybrid=True, with_app_command=False)
    @simple_cooldown(1, 25)
    @user_max_concurrency(1)
    async def mines(self, ctx: Context, bet: CasinoBet(100), *, flags: MinesFlags) -> Any:
        """Win big by collecting as many gems as possible without hitting any mines.

        By default, you will receive a 4x4 grid with one mine where you can win up to a ~15x multiplier, however
        you can use flags (documented below) to alter the size of the grid and amount of mines planted.

        Flags:
        - ``--size <2|3|4>``: The size of the grid (you will get a ``size x size`` grid). Defaults to `4` (as in ``4x4``)
        - ``--mines <N>``: Indicates that N mines will be planted. N must be less than ``size * size``.
        """
        if not 2 <= flags.size <= 4:
            yield 'Grid size must be either 2, 3, or 4', BAD_ARGUMENT
            return

        if flags.mines < 1:
            yield 'Mines must be greater than or equal to 1', BAD_ARGUMENT
            return

        if flags.mines >= flags.size * flags.size:
            yield (
                f'For a {flags.size}x{flags.size} grid, there must be less than {flags.size * flags.size} mines.',
                BAD_ARGUMENT,
            )
            return

        record = await ctx.db.get_user_record(ctx.author.id)
        open_bet = await record.place_bet(bet)

        game = MinesView(ctx, record, bet=open_bet, size=flags.size, mines=flags.mines)
        await _send_game(ctx, open_bet, game.base_embed, view=game)
        if await game.wait():
            yield await game.handle_timeout(), game, EDIT

    @mines.define_app_command()
    @app_commands.describe(
        bet='The amount of coins to bet. Must be between 100 and 500,000. Use "max" to bet as many coins as possible.',
        size='The size of the grid (you will get a NxN grid). Defaults to 4.',
        mines='The number of mines planted. Must be less than (size * size). Defaults to 1.',
    )
    async def mines_app_command(self, ctx: HybridContext, bet: str, size: int = 4, mines: int = 1) -> Any:
        flags: Any = DottedDict(size=size, mines=mines)
        bet = await CasinoBet(100)().convert(ctx, bet)
        await ctx.invoke(ctx.command, bet=bet, flags=flags)

    @command(aliases={'holdem', 'hold\'em', 'pok'}, hybrid=True, with_app_command=False)
    @simple_cooldown(1, 25)
    @max_concurrency(1, BucketType.channel)
    async def poker(self, ctx: Context, buy_in: CasinoBet(500), *, flags: PokerFlags) -> CommandResponse:
        """Play a game of Texas Hold'em Poker with your friends."""
        from app.features.poker import Poker

        if flags.small_blind:
            if not flags.big_blind:
                s, b = flags.small_blind, flags.small_blind * 2
            elif flags.small_blind >= flags.big_blind:
                yield 'The small blind must be less than the big blind.', BAD_ARGUMENT
                return
            else:
                s, b = flags.small_blind, flags.big_blind
        elif flags.big_blind:
            s, b = flags.big_blind // 2, flags.big_blind
        else:
            s, b = buy_in // 100, buy_in // 50

        if b > buy_in:
            yield 'The big blind can\'t be more than the buy-in.', BAD_ARGUMENT
            return

        record = await ctx.db.get_user_record(ctx.author.id)
        game = Poker(ctx, await record.place_bet(buy_in), buy_in=buy_in, small_blind=s, big_blind=b)
        try:
            game.message = await process_message(ctx, (game.pregame_embed, game, REPLY))
        except Exception:
            await game.close()  # refunds the buy-in
            raise
        await game.wait()

    @poker.define_app_command()
    @app_commands.describe(
        buy_in='The amount of coins the players should start with. Must be between 500 and 500,000.',
        small_blind='The amount of coins the small blind should be. Must be between 5 and 5,000',
        big_blind='The amount of coins the big blind should be. Must be between 10 and 10,000',
    )
    async def poker_app_command(
        self,
        ctx: HybridContext,
        buy_in: str,
        small_blind: str | None = None,
        big_blind: str | None = None,
    ) -> Any:
        buy_in = await CasinoBet(500)().convert(ctx, buy_in)
        small_blind = await CasinoBet(5, 5000)().convert(ctx, small_blind) if small_blind else None
        big_blind = await CasinoBet(10, 10000)().convert(ctx, big_blind) if big_blind else None
        flags: Any = DottedDict(small_blind=small_blind, big_blind=big_blind)
        await ctx.invoke(ctx.command, buy_in=buy_in, flags=flags)

    @command(aliases={'cr', 'rocket'}, hybrid=True, with_app_command=False)
    @simple_cooldown(1, 25)
    @max_concurrency(1, BucketType.channel)
    async def crash(
        self, ctx: Context, bet: CasinoBet(), *, auto: CashOutMultiplier = None, flags: CrashFlags,
    ) -> None:
        """Watch the multiplier rise and cash out before it crashes! Anyone in the channel can join.

        Arguments:
        - `bet`: The amount of coins to bet. Must be between 200 and 500,000.
        - `auto`: Automatically cash out at this multiplier, such as `2x`. Leave blank to only cash out yourself.

        Flags:
        - `--solo`: Start immediately instead of waiting for others to join.
        """
        from app.features.crash import CrashView

        record = await ctx.db.get_user_record(ctx.author.id)
        open_bet = await record.place_bet(bet)

        game = CrashView(ctx, record, bet=open_bet, auto=auto, solo=flags.solo)
        try:
            game.message = await process_message(ctx, (game.build_embed(1.0 if flags.solo else None), game, REPLY))
            if game.message is None:  # responses to interactions don't return the message
                game.message = await ctx.interaction.original_response()
        except BaseException:
            game.stop()
            game.start_event.set()  # nobody can join anymore
            await open_bet.settle(bet)
            raise
        await game.run()

    @crash.define_app_command()
    @app_commands.describe(
        bet='The amount of coins to bet. Must be between 200 and 500,000. Use "max" to bet as many coins as possible.',
        auto='Automatically cash out at this multiplier, such as "2x". Must be between 1.01x and 100x.',
        solo='Whether to start immediately instead of waiting for others to join. Defaults to False.',
    )
    async def crash_app_command(self, ctx: HybridContext, bet: str, auto: str = None, solo: bool = False) -> None:
        bet = await CasinoBet()().convert(ctx, bet)
        auto = CashOutMultiplier.parse(auto) if auto else None
        await ctx.invoke(ctx.command, bet=bet, auto=auto, flags=DottedDict(solo=solo))  # type: ignore


setup = Casino.simple_setup
