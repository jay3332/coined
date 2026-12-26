from __future__ import annotations

from typing import Any, TYPE_CHECKING

import discord
from discord import ui
from discord.ext.commands import BadArgument
from discord.utils import format_dt

from app.util.common import next_utc_midnight
from app.util.converters import NotAnInteger, NotEnough, PastMinimum, ZeroQuantity, get_amount
from app.util.views import SimpleRefreshButton, UserLayoutView, _user_view_on_error
from config import Colors, Emojis

if TYPE_CHECKING:
    from app.core import Context
    from app.database import UserRecord
    from app.util.types import TypedInteraction


class ExchangeModal(ui.Modal):
    def __init__(self, view: ExchangeView, *, buying: bool) -> None:
        super().__init__(title='Buy Orbs' if buying else 'Sell Orbs', timeout=300)
        self.view: ExchangeView = view
        self.buying: bool = buying

        price = view.record.ORB_BUY_PRICE if buying else view.record.ORB_SELL_PRICE
        self.amount = ui.TextInput(placeholder='e.g. 25, half, max', max_length=20)
        self.add_item(ui.Label(
            text=f'How many orbs do you want to {"buy" if buying else "sell"}?',
            description=(
                f'Each orb {"costs" if buying else "gives you"} {price:,} coins. '
                f'You can {"buy" if buying else "sell"} up to {view.maximum(buying=buying):,} right now.'
            ),
            component=self.amount,
        ))

    async def on_submit(self, interaction: TypedInteraction) -> None:
        await self.view.exchange(interaction, self.amount.value, buying=self.buying)

    async def on_error(self, interaction: TypedInteraction, error: Exception, /) -> None:
        if not await _user_view_on_error(interaction, error):
            await super().on_error(interaction, error)


class ExchangeButton(ui.Button['ExchangeView']):
    def __init__(self, *, buying: bool) -> None:
        super().__init__(
            label='Buy' if buying else 'Sell',
            style=discord.ButtonStyle.success if buying else discord.ButtonStyle.primary,
        )
        self.buying: bool = buying

    async def callback(self, interaction: TypedInteraction) -> None:
        self.view.ensure_possible(buying=self.buying)
        await interaction.response.send_modal(ExchangeModal(self.view, buying=self.buying))


class ExchangeView(UserLayoutView):
    def __init__(self, ctx: Context, record: UserRecord) -> None:
        super().__init__(ctx.author, timeout=300)
        self.record: UserRecord = record
        self.update()

    def maximum(self, *, buying: bool) -> int:
        if buying:
            return min(self.record.orbs_buyable_today, self.record.wallet // self.record.ORB_BUY_PRICE)
        return min(self.record.orbs_sellable_today, self.record.orbs)

    def ensure_possible(self, *, buying: bool) -> None:
        """Explains why no orbs can be bought or sold, if that's the case."""
        record = self.record
        if not (record.orbs_buyable_today if buying else record.orbs_sellable_today):
            raise BadArgument(
                f'You already {"bought" if buying else "sold"} as many orbs as you can today. '
                f'Come back {format_dt(next_utc_midnight(), "R")}!'
            )
        if not self.maximum(buying=buying):
            raise BadArgument(
                f'You need at least {Emojis.coin} **{record.ORB_BUY_PRICE:,}** in your wallet to buy an orb.'
                if buying else 'You do not have any orbs to sell.'
            )

    def parse_amount(self, raw_amount: str, *, buying: bool) -> int:
        self.ensure_possible(buying=buying)
        maximum = self.maximum(buying=buying)
        verb = 'buy' if buying else 'sell'
        try:
            return get_amount(maximum, 1, maximum, raw_amount)
        except NotEnough:
            raise BadArgument(f'You can only {verb} up to {Emojis.orb} **{maximum:,}** right now.')
        except (NotAnInteger, PastMinimum, ZeroQuantity, ZeroDivisionError):
            raise BadArgument(f'The amount of orbs to {verb} must be a positive number.')

    def describe(self, amount: int, *, buying: bool) -> str:
        price = self.record.ORB_BUY_PRICE if buying else self.record.ORB_SELL_PRICE
        return f'{Emojis.orb} **{amount:,}** for {Emojis.coin} **{amount * price:,}**'

    async def complete(self, amount: int, *, buying: bool) -> str:
        """Exchanges the given amount of orbs. Returns a message which describes what happened."""
        await self.record.exchange_orbs(**{'bought' if buying else 'sold': amount})
        return f'You {"bought" if buying else "sold"} {self.describe(amount, buying=buying)}.'

    async def exchange(self, interaction: TypedInteraction, raw_amount: str, *, buying: bool) -> None:
        message = await self.complete(self.parse_amount(raw_amount, buying=buying), buying=buying)
        if interaction.message is None:  # The modal was opened by a slash command
            await interaction.response.send_message(message)
            return

        self.update()
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(message, ephemeral=True)

    def update(self) -> None:
        record = self.record
        self.clear_items()

        container: ui.Container[Any] = ui.Container(accent_colour=Colors.primary)
        container.add_item(ui.Section(
            '## Orb Exchange\n'
            f'You have {Emojis.coin} **{record.wallet:,}** in your wallet and {Emojis.orb} **{record.orbs:,}**.',
            accessory=SimpleRefreshButton(self.update),
        ))
        container.add_item(ui.Separator())
        for buying, price, left in (
            (True, record.ORB_BUY_PRICE, record.orbs_buyable_today),
            (False, record.ORB_SELL_PRICE, record.orbs_sellable_today),
        ):
            container.add_item(ui.Section(
                f'{"Buy" if buying else "Sell"} {Emojis.orb} 1 per {Emojis.coin} {price:,}\n'
                f'-# {left:,}/{record.orb_exchange_limit:,} left today',
                accessory=ExchangeButton(buying=buying),
            ))
        container.add_item(ui.TextDisplay(f'-# Limits reset {format_dt(next_utc_midnight(), "R")}.'))
        self.add_item(container)
