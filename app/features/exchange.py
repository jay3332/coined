from __future__ import annotations

from typing import Any, TYPE_CHECKING

import discord
from discord import ui
from discord.ext.commands import BadArgument
from discord.utils import format_dt

from app.util.common import next_utc_midnight
from app.util.converters import NotAnInteger, NotEnough, PastMinimum, ZeroQuantity, get_amount
from app.util.views import UserLayoutView, _user_view_on_error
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


class ExchangeActionRow(ui.ActionRow['ExchangeView']):
    @ui.button(label='Buy Orbs', style=discord.ButtonStyle.success)
    async def buy(self, interaction: TypedInteraction, _button: ui.Button) -> None:
        await self.open_modal(interaction, buying=True)

    @ui.button(label='Sell Orbs', style=discord.ButtonStyle.primary)
    async def sell(self, interaction: TypedInteraction, _button: ui.Button) -> None:
        await self.open_modal(interaction, buying=False)

    @ui.button(emoji=Emojis.refresh, style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: TypedInteraction, _button: ui.Button) -> None:
        self.view.update()
        await interaction.response.edit_message(view=self.view)

    async def open_modal(self, interaction: TypedInteraction, *, buying: bool) -> None:
        self.view.ensure_possible(buying=buying)
        await interaction.response.send_modal(ExchangeModal(self.view, buying=buying))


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

    async def exchange(self, interaction: TypedInteraction, raw_amount: str, *, buying: bool) -> None:
        self.ensure_possible(buying=buying)
        maximum = self.maximum(buying=buying)
        verb = 'buy' if buying else 'sell'
        try:
            amount = get_amount(maximum, 1, maximum, raw_amount)
        except NotEnough:
            raise BadArgument(f'You can only {verb} up to {Emojis.orb} **{maximum:,}** right now.')
        except (NotAnInteger, PastMinimum, ZeroQuantity, ZeroDivisionError):
            raise BadArgument(f'The amount of orbs to {verb} must be a positive number.')

        coins = await self.record.exchange_orbs(**{'bought' if buying else 'sold': amount})
        self.update()
        await interaction.response.edit_message(view=self)

        orbs, coins = f'{Emojis.orb} **{amount:,}**', f'{Emojis.coin} **{abs(coins):,}**'
        await interaction.followup.send(
            f'You bought {orbs} for {coins}.' if buying else f'You sold {orbs} for {coins}.', ephemeral=True,
        )

    def update(self) -> None:
        record = self.record
        self.clear_items()

        container: ui.Container[Any] = ui.Container(accent_colour=Colors.primary)
        container.add_item(ui.TextDisplay(
            '## Orb Exchange\n'
            f'You have {Emojis.coin} **{record.wallet:,}** in your wallet and {Emojis.orb} **{record.orbs:,}**.'
        ))
        container.add_item(ui.Separator())
        container.add_item(ui.TextDisplay(
            f'**Buy:** {Emojis.orb} **1** for {Emojis.coin} **{record.ORB_BUY_PRICE:,}**\n'
            f'-# {record.orbs_buyable_today:,}/{record.orb_exchange_limit:,} left today\n'
            f'**Sell:** {Emojis.orb} **1** for {Emojis.coin} **{record.ORB_SELL_PRICE:,}**\n'
            f'-# {record.orbs_sellable_today:,}/{record.orb_exchange_limit:,} left today'
        ))
        container.add_item(ExchangeActionRow())
        container.add_item(ui.TextDisplay(
            f'-# Limits reset {format_dt(next_utc_midnight(), "R")}. Each prestige raises both of them by 50 orbs.'
        ))
        self.add_item(container)
