from __future__ import annotations

from typing import Annotated, Any, Awaitable, Callable, Final, Literal, TYPE_CHECKING

import discord
from discord import app_commands, ui
from discord.app_commands import Choice, Transformer
from discord.ext.commands import Converter
from discord.utils import format_dt

from app.core import (
    BAD_ARGUMENT,
    Bot,
    Context,
    Cog,
    NO_EXTRA,
    command,
    group,
    REPLY,
    simple_cooldown,
    user_max_concurrency,
)
from app.core.helpers import check_transaction_lock, get_transaction_lock
from app.data.digging import Backpacks, Backpack, Biome, Biomes, DrillSkins, DrillSkin
from app.data.items import Items, Price
from app.database import DiggingBiome, DiggingDrillRecord, DiggingDrillState, DiggingDrillsManager, DiggingManager, \
    UserRecord
from app.util.common import (
    expansion_list,
    get_by_key,
    humanize_duration,
    image_url_from_emoji,
    progress_bar,
    query_collection,
    query_collection_many,
    walk_collection,
)
from app.util.pagination import EntryNavigableItem, NavigationRow
from app.util.views import SimpleRefreshButton, StaticCommandButton, UserLayoutView, invoke_command
from config import Emojis

if TYPE_CHECKING:
    from app.util.types import CommandResponse, TypedInteraction

BIOME_ORDER: list[Biome] = list(walk_collection(Biomes, Biome))
BACKPACK_ORDER: list[Backpack] = list(walk_collection(Backpacks, Backpack, method=vars))
DRILL_SKIN_ORDER: list[DrillSkin] = list(walk_collection(DrillSkins, DrillSkin, method=vars))


class BiomeConverter(Transformer[Bot], Converter[Biome]):
    async def transform(self, interaction: TypedInteraction, value: str) -> Biome:
        return query_collection(Biomes, Biome, value)

    async def autocomplete(self, interaction: TypedInteraction, value: str) -> list[Choice[str]]:
        return [
            Choice(name=biome.name, value=biome.key)
            for biome in query_collection_many(Biomes, Biome, value)
        ]

    async def convert(self, ctx: Context, argument: str) -> Biome:
        return query_collection(Biomes, Biome, argument)


class DiggingCog(Cog, name='Digging'):
    """Commands involved with the digging system."""

    emoji = Items.shovel.emoji

    @group('dig', aliases={'shovel', 'di', 'mine', 'pickaxe', 'm'}, hybrid=True, expand_subcommands=True)
    async def dig(self, ctx: Context) -> None:
        """Dig up items from the ground and sell them for profit!"""
        if ctx.interaction:  # Only buttons can do this, so there are no arguments to parse
            await invoke_command(self.dig_start, ctx, args=(), kwargs={}, nested=True)
        else:
            await self.dig_start.invoke(ctx)

    @dig.command('start', hybrid=True)
    @app_commands.describe(biome='The biome to dig in. Leave blank to dig in your default biome.')
    @simple_cooldown(1, 30)
    @user_max_concurrency(1)
    async def dig_start(self, ctx: Context, biome: Annotated[Biome, BiomeConverter] = None) -> CommandResponse:
        """Starts a new digging session. Dig up coins and items from the ground!

        Arguments:
        - `biome`: The biome to dig in. Defaults to the user's current biome.
        """
        record = await ctx.fetch_author_record()
        digging = await record.digging_manager.wait_for_dependencies()

        biome_record: DiggingBiome | None
        # any active biomes?
        if biome is None:
            active_biomes = [r for r in digging.biomes.values() if r.is_active]
            if not active_biomes or any(b.biome == digging.default_biome for b in active_biomes):
                biome_record = digging.biomes[digging.default_biome]
            else:
                biome_record = active_biomes[0]
        else:
            biome_record = digging.biomes.get(biome)

        if not biome_record:
            yield "You haven't unlocked that biome yet.", BAD_ARGUMENT
            return

        state = biome_record.state
        if state is None:
            if price := biome_record.biome.entry_price:
                await check_transaction_lock(ctx)
                if record.wallet < price:
                    yield (
                        f'You need {Emojis.coin} **{price:,}** in your wallet to start digging in '
                        f'**{biome_record.biome.display}**, but you only have {Emojis.coin} **{record.wallet:,}**.',
                        BAD_ARGUMENT,
                    )
                    return
            state = await biome_record.start()
        session = await state.session(ctx)

        yield await state.generate_image(), session, REPLY, NO_EXTRA
        await session.wait()

        record = await state.record.preload()
        async with ctx.db.acquire() as conn:
            await record.add_exp(session.xp_earned, ctx=ctx, connection=conn)
            await record.add_bank_space(session.bank_space_earned, connection=conn)

    @dig.group('biomes', aliases=('bi', 'bio', 'biome', 'b', 'regions'), hybrid=True, fallback='view')
    @app_commands.describe(biome='The specific biome to view')
    @simple_cooldown(3, 6)
    async def dig_biomes(self, ctx: Context, *, biome: Annotated[Biome, BiomeConverter] = None) -> CommandResponse:
        """View, manage, buy, and explore individual digging biomes.

        **Note:** If using prefix commands, run `.dig biome` or `.dig b` to view your default biome and `.dig biomes`
        to view a list of all biomes.

        Arguments:
        - `biome`: The specific biome to view. If not provided, defaults to the user's current biome.
        """
        record = await ctx.fetch_author_record()
        digging = await record.digging_manager.wait_for_dependencies()
        if not ctx.interaction and ctx.invoked_with == 'biomes' and not biome:
            browsing = None
        else:
            browsing = biome or digging.default_biome

        view = BiomesView(ctx, record, browsing=browsing)
        yield await view.container.refresh(), REPLY, NO_EXTRA
        await view.wait()

    @dig_biomes.command('list', aliases=('ls', 'l', 'all'), hybrid=True)
    @simple_cooldown(3, 6)
    async def dig_biomes_list(self, ctx: Context) -> CommandResponse:
        """View and browse a list of all biomes."""
        record = await ctx.fetch_author_record()
        await record.digging_manager.wait_for_dependencies()

        view = BiomesView(ctx, record, browsing=None)
        yield await view.container.refresh(), REPLY, NO_EXTRA
        await view.wait()

    @dig.command('backpacks', aliases=('bp', 'backpack'), hybrid=True)
    @simple_cooldown(3, 6)
    async def dig_backpacks(self, ctx: Context) -> CommandResponse:
        """View the backpack shop and manage your backpacks."""
        await ctx.db.get_user_record(ctx.author.id)
        return BackpacksView(ctx), REPLY, NO_EXTRA

    @dig.command('railgun', aliases=('railguns', 'rg', 'rail', 'gun', 'r'), hybrid=True)
    @simple_cooldown(3, 6)
    async def dig_railgun(self, ctx: Context) -> CommandResponse:
        """View and upgrade your digging railgun!"""
        record = await ctx.fetch_author_record()
        await record.digging_manager.wait_for_dependencies()

        view = RailgunView(ctx)
        yield view, REPLY, NO_EXTRA
        await view.wait()

    @dig.command('drills', aliases=('drill', 'dr', 'd', 'autodig', 'jackhammer', 'jackhammers'), hybrid=True)
    @simple_cooldown(3, 6)
    async def dig_drills(self, ctx: Context) -> CommandResponse:
        """View and manage your digging drills."""
        record = await ctx.fetch_author_record()
        await record.digging_manager.wait_for_dependencies()

        view = DrillsView(ctx)
        await view.prepare()
        yield view, REPLY, NO_EXTRA
        await view.wait()

    @command('backpacks', aliases=('bp', 'backpack'), hidden=True)
    @simple_cooldown(3, 6)
    async def _legacy_backpacks(self, ctx: Context) -> None:
        """Alias for `/dig backpacks`."""
        await self.dig_backpacks.invoke(ctx)

    @command('biomes', aliases=('biome', 'bi'), hidden=True)
    @simple_cooldown(3, 6)
    async def _legacy_biomes(self, ctx: Context, *, biome: Annotated[Biome, BiomeConverter] = None) -> None:
        """Alias for `/dig biomes`."""
        await ctx.invoke(self.dig_biomes, biome=biome)

    @command('railgun', aliases=('rg', 'rail', 'railguns'), hidden=True)
    @simple_cooldown(3, 6)
    async def _legacy_railgun(self, ctx: Context) -> None:
        """Alias for `/dig railgun`."""
        await self.dig_railgun.invoke(ctx)

    @command('drills', aliases=('drill', 'dr'), hidden=True)
    @simple_cooldown(3, 6)
    async def _legacy_drills(self, ctx: Context) -> None:
        """Alias for `/dig drills`."""
        await self.dig_drills.invoke(ctx)


class EquipBackpack(ui.Button['BackpacksView']):
    def __init__(self, backpack: Backpack, container: BackpacksContainer) -> None:
        super().__init__()
        self.backpack: Backpack = backpack
        self.container: BackpacksContainer = container

    def update(self, *, equipped: bool) -> None:
        if equipped:
            self.label = 'Equipped!'
            self.style = discord.ButtonStyle.secondary
            self.disabled = True
        else:
            self.label = 'Equip'
            self.style = discord.ButtonStyle.primary
            self.disabled = False

    async def callback(self, interaction: TypedInteraction) -> Any:
        container: BackpacksContainer = self.container
        record = container.record

        if self.backpack not in record.unlocked_backpacks:
            return await interaction.response.send_message(
                f'You do not own the **{self.backpack.name}** backpack.',
                ephemeral=True,
            )

        current = record.equipped_backpack
        self.update(equipped=True)
        if btn := container._btn_mapping.get(current):
            if isinstance(btn, EquipBackpack):
                btn.update(equipped=False)

        await record.update(backpack=self.backpack.key)
        await interaction.response.edit_message(view=self.view)
        return await interaction.followup.send(f'Equipped **{self.backpack.display}**', ephemeral=True)


class UnlockBackpack(ui.Button['BackpacksView']):
    def __init__(self, backpack: Backpack, container: BackpacksContainer, **kwargs) -> None:
        super().__init__(**kwargs)
        self.backpack: Backpack = backpack
        self.container: BackpacksContainer = container

    async def callback(self, interaction: TypedInteraction) -> Any:
        container: BackpacksContainer = self.container
        record = container.record

        if record.prestige < self.backpack.min_prestige:
            return await interaction.response.send_message(
                f'You need to be at least Prestige {self.backpack.min_prestige} to unlock this backpack.',
                ephemeral=True,
            )
        if not self.backpack.price.check(record):
            return await interaction.response.send_message(
                f'You need {self.backpack.price.principal_chunk} to unlock **{self.backpack.name}**, '
                'but you don\'t have that many.',
                ephemeral=True,
            )

        if self.backpack in record.unlocked_backpacks:
            return await interaction.response.send_message('You already own this backpack.', ephemeral=True)

        if not await check_transaction_lock(container.ctx):
            return

        original_id = interaction.message.id
        confirmed = await container.ctx.confirm(
            f'Are you sure you want to unlock **{self.backpack.display}** '
            f'for {self.backpack.price.principal_chunk}?',
            edit=False,
            interaction=interaction,
            replace_interaction='next_interaction',
            ephemeral=True,
        )
        next_interaction = getattr(container.ctx, 'next_interaction', interaction)
        if not confirmed:
            return await next_interaction.response.edit_message(content='Cancelled.', view=None)

        async with get_transaction_lock(container.ctx, update_jump_url=True):
            if self.backpack in record.unlocked_backpacks:  # Bought from another message in the meantime
                return await next_interaction.response.edit_message(content='You already own this backpack.', view=None)
            updated = list(set(b.key for b in record.unlocked_backpacks) | {self.backpack.key})
            async with container.ctx.db.transaction(record) as conn:
                await self.backpack.price.charge(record, connection=conn)
                await record.update(unlocked_backpacks=updated, connection=conn)

            container.update()

        remaining = (
            f'{Emojis.coin} **{record.wallet:,}** coins left in your wallet.'
            if self.backpack.price.coins
            else f'{Emojis.orb} **{record.orbs:,}** orbs remaining.'
        )
        await next_interaction.response.edit_message(
            content=(
                f'Unlocked **{self.backpack.display}** for {self.backpack.price.principal_chunk}.\n'
                f'You now have {remaining}'
            ),
            view=None,
        )
        await interaction.followup.edit_message(original_id, view=container.view)


class BackpacksContainer(ui.Container['BackpacksView'], EntryNavigableItem[Backpack]):
    def __init__(self, parent: BackpacksView) -> None:
        self.host: BackpacksView = parent
        self.record: UserRecord = parent.ctx.db.get_user_record(parent.ctx.author.id, fetch=False)

        ui.Container.__init__(self)
        EntryNavigableItem.__init__(self, entries=BACKPACK_ORDER, per_page=3)
        self._nav = NavigationRow(self)
        self._refresh = SimpleRefreshButton(self.update)
        self.update()

    def update(self) -> None:
        entries = self.get_page_entries()
        self.clear_items()
        self.add_item(ui.Section(f'## Backpack Shop', accessory=self._refresh))
        self._btn_mapping: dict[Backpack, ui.Button] = {}

        for i, backpack in enumerate(entries):
            self.add_item(
                ui.Separator(spacing=discord.SeparatorSpacing.large) if i == 0 else ui.Separator(visible=False)
            )
            self.add_item(self.render_backpack(backpack))

        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))
        self._nav.update()
        self.add_item(self._nav)

    async def set_entries(self, interaction: TypedInteraction, _) -> None:
        self.update()
        await interaction.response.edit_message(view=self.view)

    def render_backpack(self, backpack: Backpack) -> ui.Section:
        if backpack in self.record.unlocked_backpacks:
            accessory = EquipBackpack(backpack, container=self)
            accessory.update(equipped=backpack is self.record.equipped_backpack)
        elif self.record.prestige < backpack.min_prestige:
            accessory = ui.Button(
                label=f'Prestige {backpack.min_prestige} Required',
                style=discord.ButtonStyle.secondary,
                emoji=Emojis.get_prestige_emoji(backpack.min_prestige),
                disabled=True,
            )
        else:
            accessory = UnlockBackpack(
                backpack,
                container=self,
                label=f'Unlock ({backpack.price.principal_label})',
                style=discord.ButtonStyle.success,
                emoji=backpack.price.principal_emoji,
                disabled=not backpack.price.check(self.record),
            )
        self._btn_mapping[backpack] = accessory
        lines = [
            f'- **Price to Unlock:** {backpack.price.principal_chunk}',
            f'- **Capacity:** {backpack.capacity:,} storage units',
        ]
        if backpack.min_prestige:
            lines.insert(
                0,
                f'- {Emojis.get_prestige_emoji(backpack.min_prestige)} **Prestige {backpack.min_prestige}** Required',
             )
        return ui.Section(
            f'### **{backpack.display}**\n-# {backpack.description}',
            '\n'.join(lines),
            accessory=accessory,
        )

    @property
    def ctx(self) -> Context:
        return self.host.ctx


class BackpacksView(UserLayoutView):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx.author, timeout=60)
        self.ctx: Context = ctx
        inventory_mention = ctx.bot.tree.get_app_command('inventory').mention
        self.add_item(ui.TextDisplay(
            f'**Looking for your permanent inventory?** Use {inventory_mention} instead.')
        )
        self.add_item(BackpacksContainer(self))


class MakeDefaultBiomeButton(ui.Button):
    def __init__(self, record: UserRecord, biome: Biome) -> None:
        super().__init__(style=discord.ButtonStyle.success, label='Make Default')
        self.record: UserRecord = record
        self.biome: Biome = biome

    async def callback(self, interaction: TypedInteraction) -> Any:
        await self.record.update(dig_default_biome=self.biome.key)

        self.label = 'Set as default biome!'
        self.disabled = True
        await interaction.response.edit_message(view=self.view)


class UnlockBiomeButton(ui.Button['BiomesView']):
    def __init__(self, parent: BiomesContainer, biome: Biome) -> None:
        super().__init__()
        self.host: BiomesContainer = parent
        self.biome: Biome = biome
        self.update()

    def update(self) -> None:
        record = self.host.record
        req = self.biome.unlock_requirements
        # eligible to buy?
        if record.prestige >= req.prestige and record.level >= req.level:
            self.label = f'Unlock for {req.price.principal_label}'
            self.emoji = req.price.principal_emoji
            self.style = discord.ButtonStyle.success
            self.disabled = False
        else:
            self.label = 'Unlock requirements not met!'
            self.style = discord.ButtonStyle.secondary
            self.disabled = True

    async def callback(self, interaction: TypedInteraction) -> Any:
        lock = get_transaction_lock(self.host.ctx, update_jump_url=True)
        async with lock:
            record = self.host.record
            req = self.biome.unlock_requirements

            if not req.price.check(record):
                return await interaction.response.send_message(
                    f'You need {req.price.principal_chunk} to buy this biome, but you don\'t have that many.',
                    ephemeral=True,
                )

            confirmed = await self.host.ctx.confirm(
                f'Are you sure you want to unlock **{self.biome.name}** for {req.price.principal_chunk}?',
                interaction=interaction,
                replace_interaction='next_interaction',
                ephemeral=True,
                edit=False,
            )
            interaction: TypedInteraction = getattr(self.host.ctx, 'next_interaction')
            if not confirmed:
                return await interaction.response.edit_message(content='Cancelled.', view=None)

            async with record.db.transaction(record) as conn:
                await req.price.charge(record, connection=conn)
                await self.host.digging.add_biome(self.biome, connection=conn)

            kwargs = await self.host.refresh()
            await interaction.response.edit_message(
                content=f'Unlocked the **{self.biome.name}** biome for {req.price.principal_chunk}.',
                view=ui.View(timeout=60).add_item(StaticCommandButton(
                    command=self.host.ctx.bot.get_command('dig start'),
                    command_args=(self.biome,),
                    label='Start Digging',
                    style=discord.ButtonStyle.primary,
                )).add_item(MakeDefaultBiomeButton(self.host.record, self.biome))
            )
            await self.host.ctx.maybe_edit(**kwargs)


class BiomesListActionRow(ui.ActionRow['BiomesView']):
    def __init__(self, parent: BiomesContainer, biome: Biome) -> None:
        super().__init__()
        self.host: BiomesContainer = parent
        self.biome: Biome = biome
        self._idx = BIOME_ORDER.index(biome) if biome in BIOME_ORDER else None
        self.update()

    @property
    def biome_record(self) -> DiggingBiome | None:
        return self.host.digging.biomes.get(self.biome)

    def update(self) -> None:
        self.clear_items()
        self.add_item(self.info_button)

        if self.biome_record:
            self.add_item(StaticCommandButton(
                command=self.host.ctx.bot.get_command('dig start'),
                command_args=(self.biome,),
                label=(
                    'View Current Session' if self.biome_record.state
                    else f'Start Session ({price:,} coins)' if (price := self.biome.entry_price)
                    else 'Start Session'
                ),
                style=discord.ButtonStyle.primary,
            ))
            return

        req = self.biome.unlock_requirements
        if self.host.record.prestige >= req.prestige and self.host.record.level >= req.level:
            self.add_item(UnlockBiomeButton(self.host, self.biome))

    @ui.button(label='Info')
    async def info_button(self, interaction: TypedInteraction, _btn) -> Any:
        self.host.biome_idx = self._idx
        await interaction.response.edit_message(**await self.host.refresh())


class UpdateBiomesViewButton(ui.Button['BiomesView']):
    def __init__(self, parent: BiomesContainer) -> None:
        super().__init__(emoji=Emojis.refresh, style=discord.ButtonStyle.secondary)
        self.host: BiomesContainer = parent

    async def callback(self, interaction: TypedInteraction) -> Any:
        await interaction.response.edit_message(**await self.host.refresh())


class BiomeActionRow(ui.ActionRow['BiomesView']):
    def __init__(self, parent: BiomesContainer) -> None:
        super().__init__()
        self.host: BiomesContainer = parent
        if parent.current_biome not in parent.digging.biomes:
            self.remove_item(self.set_default_button)
        elif parent.digging.default_biome is parent.current_biome:
            self.set_default_button.disabled = True
            self.set_default_button.label = 'Default Biome'
            self.set_default_button.style = discord.ButtonStyle.secondary

    @ui.button(label='Set as Default Biome', style=discord.ButtonStyle.success)
    async def set_default_button(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        if self.host.current_biome not in self.host.digging.biomes:
            return await interaction.response.send_message('You haven\'t unlocked that biome yet.', ephemeral=True)

        await self.host.record.update(dig_default_biome=self.host.current_biome.key)
        await interaction.response.edit_message(**await self.host.refresh())
        await interaction.followup.send(
            f'Set **{self.host.current_biome.display}** as your default biome.',
            ephemeral=True,
        )

    @ui.button(emoji=Emojis.refresh, style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        await interaction.response.edit_message(**await self.host.refresh())


class BiomeNavigationRow(ui.ActionRow['BiomesView']):
    def __init__(self, parent: BiomesContainer) -> None:
        super().__init__()
        self.host: BiomesContainer = parent
        self.update()

    def update(self) -> None:
        self.clear_items()
        if self.host.current_biome is None:
            raise NotImplementedError

        idx = self.host.biome_idx
        if idx > 0:
            prev = BIOME_ORDER[idx - 1]
            self.previous_button.emoji = prev.emoji
            self.previous_button.label = f'Previous Biome ({prev.name})'
            self.add_item(self.previous_button)
        if idx < len(BIOME_ORDER) - 1:
            next_biome = BIOME_ORDER[idx + 1]
            self.next_button.emoji = next_biome.emoji
            self.next_button.label = f'Next Biome ({next_biome.name})'
            self.add_item(self.next_button)
        self.add_item(self.list_biomes)

    @ui.button(emoji=Emojis.menu, style=discord.ButtonStyle.secondary)
    async def list_biomes(self, interaction: TypedInteraction, _btn) -> Any:
        self.host.biome_idx = None
        await interaction.response.edit_message(**await self.host.refresh())

    @ui.button(label='Previous Biome', style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction: TypedInteraction, _btn) -> Any:
        container = self.host
        if container.biome_idx - 1 < 0:
            container.biome_idx = len(BIOME_ORDER)

        container.biome_idx -= 1
        await interaction.response.edit_message(**await container.refresh())

    @ui.button(label='Next Biome', style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: TypedInteraction, _btn) -> Any:
        container = self.host
        if container.biome_idx is None:
            container.biome_idx = BIOME_ORDER.index(container.digging.default_biome)

        if container.biome_idx + 1 >= len(BIOME_ORDER):
            container.biome_idx = -1

        container.biome_idx += 1
        await interaction.response.edit_message(**await container.refresh())


class BiomesContainer(ui.Container['BiomesView']):
    def __init__(self, ctx: Context, record: UserRecord, *, browsing: Biome | None) -> None:
        self.ctx: Context = ctx
        self.record: UserRecord = record
        self.biome_idx: int | None = browsing and BIOME_ORDER.index(browsing)

        super().__init__()
        self.update()

    @property
    def current_biome(self) -> Biome | None:
        if self.biome_idx is None:
            return None
        return BIOME_ORDER[self.biome_idx]

    @property
    def digging(self) -> DiggingManager:
        return self.record.digging_manager

    @property
    def biome_record(self) -> DiggingBiome | None:
        return self.current_biome and self.digging.biomes.get(self.current_biome)

    def _requirement_chunks(self, biome: Biome) -> list[str]:
        out = []
        req = biome.unlock_requirements
        level_mention = self.ctx.bot.tree.get_app_command('level').mention
        if req.prestige and self.record.prestige < req.prestige:
            out.append(f'{Emojis.get_prestige_emoji(req.prestige)} Prestige {req.prestige} Required')
        elif req.level and self.record.level < req.level:
            out.append(f'\u2728 Level {req.level:,} Required ({level_mention})')
        if req.orbs:
            out.append(f'Unlock Price: {Emojis.orb} **{req.orbs:,}**')
        elif req.coins:
            out.append(f'Unlock Price: {Emojis.coin}  **{req.coins:,}**')
        return out

    def _update_biomes_list(self) -> dict[str, Any]:
        self.clear_items()
        self.add_item(ui.Section('## Biomes', accessory=UpdateBiomesViewButton(self)))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        attachments = []
        for biome in walk_collection(Biomes, Biome):
            expansion = []
            base = ''
            if biome_record := self.digging.biomes.get(biome):
                if state := biome_record.state:
                    base = f'Session Active (started {format_dt(biome_record.last_session_start, "R")})\n'
                    expansion.append(f'{(state.shovel or Items.shovel).emoji} Current Depth: {state.depth:,} meter{"s" if state.depth != 1 else ""}')

                    backpack_pbar = progress_bar(state.backpack_occupied / state.backpack.capacity)
                    expansion.append(
                        f'{state.backpack.emoji} {backpack_pbar} {state.backpack_occupied:,}/{state.backpack.capacity:,}'
                    )
                    for drill in biome_record.active_drills:
                        battery_ratio = drill.battery_minutes_remaining / drill.battery_capacity
                        expansion.append(
                            f'{drill.skin.emoji} Level {drill.level:,} {drill.skin.name} Active\n'
                            f'{Emojis.Expansion.standalone} {Emojis.Battery.from_ratio(battery_ratio)} {battery_ratio:.0%} battery remaining\n'
                            f'{Emojis.space} {Emojis.space} Runs out {format_dt(drill.battery_expires_at, "R")}'
                        )
                else:
                    expansion.append(f'Deepest Depth: {biome_record.deepest_dig:,} meters')
                    expansion.append(f'Session Count: {biome_record.session_count:,}')
                    if biome_record.last_session_start:
                        expansion.append(f'Last Session: {format_dt(biome_record.last_session_start, "R")}')
            else:
                expansion.extend(self._requirement_chunks(biome))

            attachments.append(discord.File(biome.thumbnail_path))
            self.add_item(ui.Section(
                f'### {biome.name} {biome.emoji}\n-# {biome.description}',
                base + expansion_list(expansion),
                accessory=ui.Thumbnail(f'attachment://{biome.key}.png'),
            ))
            self.add_item(BiomesListActionRow(self, biome))

        return dict(view=self.view, attachments=attachments)

    def _update_biomes_view(self) -> dict[str, Any]:
        self.clear_items()
        self.add_item(ui.Section(
            f'## Biome: {self.current_biome.name}\n{self.current_biome.description}',
            accessory=ui.Thumbnail(f'attachment://{self.current_biome.key}.png'),
        ))
        self.add_item(BiomeActionRow(self))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        layers = ' '.join(layer.dirt.emoji for layer in self.current_biome.layers)
        possible_items = set(item for layer in self.current_biome.layers for item in layer.items if item)
        items = ' '.join(item.emoji for item in possible_items)
        info = f'- Layers: {layers}\n- Items: {items}'
        if price := self.current_biome.entry_price:
            info += f'\n- Entry Price: {Emojis.coin} **{price:,}** per session'
        if (multiplier := self.current_biome.ore_hp_multiplier) != 1:
            info += f'\n- Ores have {Emojis.hp} **{multiplier:g}x** HP here'
        self.add_item(ui.TextDisplay(info))

        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))
        if biome_record := self.biome_record:
            btn = StaticCommandButton(
                command=self.ctx.bot.get_command('dig start'),
                command_args=(self.current_biome,),
                style=discord.ButtonStyle.primary,
            )
            if biome_record.state:
                btn.label = 'Continue Session'
                bn, bd = biome_record.state.backpack_occupied, biome_record.state.backpack.capacity
                sn, sd = biome_record.state.stamina, biome_record.state.max_stamina
                self.add_item(ui.Section(
                    f'### Active Session\n-# Started {format_dt(biome_record.last_session_start, "R")}',
                    f'- \u23ec Current Depth: {biome_record.state.depth:,} meters\n'
                    f'- {Emojis.coin} {biome_record.state.collected.coins} + '
                    f'{sum(biome_record.state.collected.items.values())} items\n'
                    f'- {biome_record.state.backpack.emoji} {progress_bar(bn / bd)} {bn:,}/{bd:,}\n'
                    f'- {Emojis.bolt} {progress_bar(sn / sd)} {sn:,}/{sd:,}',
                    accessory=btn,
                ))
            else:
                btn.label = 'Start Session'
                self.add_item(ui.Section(
                    f'### Last Session\n-# Deepest Depth: {biome_record.deepest_dig:,} meters\n'
                    f'-# Session Count: {biome_record.session_count:,}\n'
                    f'-# Last Session: {format_dt(biome_record.last_session_start, "R")}'
                    if biome_record.last_session_start else f'### Begin Digging',
                    accessory=btn,
                ))
        else:
            level_mention = self.ctx.bot.tree.get_app_command('level').mention
            prestige_mention = self.ctx.bot.tree.get_app_command('prestige').mention
            req = self.current_biome.unlock_requirements

            lines = []
            if req.prestige:
                lines.append(_get_line(
                    Emojis.get_prestige_emoji(self.record.prestige), self.record.prestige, req.prestige,
                    f'**Prestige {req.prestige}** ({prestige_mention})'
                ))
            if req.level:
                lines.append(_get_line(
                    '\u2728', self.record.level, req.level,
                    f'**Level {req.level:,}** ({level_mention})'
                ))
            if req.coins:
                lines.append(_get_line(Emojis.coin, self.record.wallet, req.coins, f'**{req.coins:,} coins**'))
            if req.orbs:
                lines.append(_get_line(Emojis.orb, self.record.orbs, req.orbs, f'**{req.orbs:,} orbs**'))

            self.add_item(ui.TextDisplay('### Unlock Requirements'))
            for i, line in enumerate(lines):
                self.add_item(ui.Separator(visible=False))
                self.add_item(ui.TextDisplay(line))

            self.add_item(ui.Separator(visible=False))
            self.add_item(ui.ActionRow().add_item(UnlockBiomeButton(self, self.current_biome)))

        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))
        self.add_item(BiomeNavigationRow(self))

        return dict(attachments=[discord.File(self.current_biome.thumbnail_path)], view=self.view)

    def update(self) -> dict[str, Any]:
        if self.current_biome is None:
            return self._update_biomes_list()
        return self._update_biomes_view()

    async def refresh(self) -> dict[str, Any]:
        """Updates this container with the latest progress of all drills."""
        await self.digging.apply_drills()
        return self.update()


def _get_line(emoji: str, current: int, required: int, text: str) -> str:
    src = Emojis.GreenProgressBars if current >= required else Emojis.ProgressBars
    pbar = progress_bar(current / required, provider=src)
    return f'{emoji} {text}\n-#   {Emojis.Expansion.standalone} {pbar} {current:,}/{required:,}'


class BiomesView(UserLayoutView):
    def __init__(self, ctx: Context, record: UserRecord, *, browsing: Biome | None) -> None:
        super().__init__(ctx.author, timeout=240)
        self.add_item(container := BiomesContainer(ctx, record, browsing=browsing))
        self.container = container


class UnlockRailgunRow(ui.ActionRow['RailgunView']):
    PRICE: Final[int] = 50_000

    @ui.button(label=f'Unlock Railgun for {PRICE:,} coins', style=discord.ButtonStyle.success, emoji=Emojis.coin)
    async def unlock_railgun(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        record = self.view.ctx.author_record
        if record.wallet < self.PRICE:
            return await interaction.response.send_message(
                f'You need {Emojis.coin} **{self.PRICE:,}** to unlock the railgun, but you only have '
                f'{Emojis.coin} **{record.wallet:,}**.',
                ephemeral=True,
            )

        if not await check_transaction_lock(self.view.ctx):
            return

        original_id = interaction.message.id
        confirmed = await self.view.ctx.confirm(
            f'{Emojis.railgun} Are you sure you want to unlock the railgun for {Emojis.coin} **{self.PRICE:,}**?',
            interaction=interaction,
            replace_interaction='next_interaction',
            ephemeral=True,
            edit=False,
        )

        next_interaction = getattr(self.view.ctx, 'next_interaction', interaction)
        if not confirmed:
            return await next_interaction.response.edit_message(content='Cancelled.', view=None)

        async with get_transaction_lock(self.view.ctx, update_jump_url=True):
            if self.view.container.digging.railgun_unlocked:  # Bought from another message in the meantime
                return await next_interaction.response.edit_message(content='You already own the railgun.', view=None)
            async with self.view.ctx.db.transaction(record) as conn:
                await record.update(dig_railgun_power_orbs=0, dig_railgun_cooldown_orbs=0, connection=conn)
                await record.add(wallet=-self.PRICE, connection=conn)

        self.view.container.update()
        await next_interaction.response.edit_message(
            content=f'{Emojis.railgun} Unlocked the railgun for {Emojis.coin} **{self.PRICE:,}**.',
            view=None,
        )
        await interaction.followup.edit_message(original_id, view=self.view)


class RailgunContributionRow(ui.ActionRow['RailgunView']):
    POWER: Final[int] = 1
    COOLDOWN: Final[int] = 2

    def __init__(self, stat: Literal[1, 2], parent: RailgunContainer) -> None:
        super().__init__()
        self.stat: Literal[1, 2] = stat
        self.host: RailgunContainer = parent

    @property
    def level_data(self) -> tuple[int, int, int]:
        return (
            self.host.digging.railgun_power_level_data
            if self.stat == self.POWER
            else self.host.digging.railgun_cooldown_level_data
        )

    def compute(self, level: int) -> Any:
        digging = self.host.digging
        return (
            digging.compute_railgun_power(level)
            if self.stat == self.POWER
            else digging.compute_railgun_cooldown(level)
        )

    def update(self) -> None:
        self.clear_items()
        _, orbs_contributed, orbs_required = self.level_data
        remaining = orbs_required - orbs_contributed

        record = self.host.ctx.author_record
        if record.orbs <= 0:
            self.add_item(ui.Button(label='No orbs available', style=discord.ButtonStyle.secondary, disabled=True))
            return

        self.add_item(self.contribute_one)
        self.level_up.label = f'Level Up ({remaining:,} orbs)'
        self.level_up.disabled = remaining > record.orbs
        self.add_item(self.level_up)

    async def base_contribute(self, interaction: TypedInteraction, orbs: int) -> Any:
        record = self.host.record

        if orbs > record.orbs:
            return await interaction.response.send_message(
                f'You only have {Emojis.orb} **{record.orbs:,}** available to contribute.',
                ephemeral=True,
            )

        if not await check_transaction_lock(self.host.ctx):
            return

        stat = 'railgun power' if self.stat == self.POWER else 'railgun cooldown'
        previous, _, _ = self.level_data

        if self.stat == self.POWER:
            await record.add(dig_railgun_power_orbs=orbs, orbs=-orbs)
        else:
            await record.add(dig_railgun_cooldown_orbs=orbs, orbs=-orbs)

        extra = ''
        new, _, _ = self.level_data
        if new > previous:
            previous_stat, new_stat = self.compute(previous), self.compute(new)
            if self.stat == self.POWER:
                extra = f'\u23eb **Level up!** {Emojis.hp} {previous_stat:,} {Emojis.arrow} {new_stat:,} HP per use'
            else:
                extra = f'\u23eb **Level up!** \u23f1\ufe0f {humanize_duration(previous_stat, short=True)} ' \
                        f'{Emojis.arrow} {humanize_duration(new_stat, short=True)} railgun cooldown'

        self.host.update()
        await interaction.response.edit_message(view=self.view)
        await interaction.followup.send(
            f'Contributed {Emojis.orb} **{orbs:,}** towards **{stat}**.\n'
            f'You now have {Emojis.orb} **{record.orbs:,}** remaining.\n{extra}',
            ephemeral=True,
        )

    @ui.button(label='Contribute 1 orb', style=discord.ButtonStyle.secondary, emoji=Emojis.orb)
    async def contribute_one(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        await self.base_contribute(interaction, 1)

    @ui.button(style=discord.ButtonStyle.primary, emoji='\u23eb')
    async def level_up(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        _, orbs_contributed, orbs_required = self.level_data
        await self.base_contribute(interaction, orbs_required - orbs_contributed)


class RailgunContainer(ui.Container['RailgunView']):
    def __init__(self, ctx: Context) -> None:
        super().__init__()
        self.ctx: Context = ctx
        self.record: UserRecord = ctx.author_record
        self.digging: DiggingManager = self.record.digging_manager
        self._power_row = RailgunContributionRow(RailgunContributionRow.POWER, self)
        self._cooldown_row = RailgunContributionRow(RailgunContributionRow.COOLDOWN, self)

    def update(self) -> None:
        self.clear_items()
        if self.digging.railgun_unlocked:
            extra = (
                f'-# **Railgun is available!**'
                if self.digging.railgun_available
                else f'-# Railgun will be ready {format_dt(self.digging.railgun_cooldown_expires_at, "R")}.'
            )
        else:
            extra = ''
        self.add_item(ui.Section(
            f'## Railgun\n-# Instantly deal a large sum of HP to the dirt beneath you.\n{extra}',
            accessory=ui.Thumbnail(image_url_from_emoji(Emojis.railgun)),
        ))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        if not self.digging.railgun_unlocked:
            self.add_item(ui.TextDisplay('You have not yet unlocked the railgun.'))
            self.add_item(UnlockRailgunRow())
            return

        level, orbs_contributed, orbs_required = self.digging.railgun_power_level_data
        at_next_level = self.digging.compute_railgun_power(level + 1)
        difference = at_next_level - self.digging.railgun_power
        pbar = progress_bar(orbs_contributed / orbs_required)

        self.add_item(
            ui.TextDisplay(f'### Railgun Power {Emojis.hp}\n-# Upgrade Level {level:,}')
        ).add_item(ui.TextDisplay(
            f'- Current Power (lvl {level}): **{self.digging.railgun_power:,} HP** per use\n'
            f'- Next Level-up (lvl {level + 1}): **{at_next_level:,} HP** per use (+{difference:,})\n'
        )).add_item(ui.Separator(visible=False)).add_item(ui.TextDisplay(
            f'{Emojis.orb} {orbs_contributed:,}/{orbs_required:,} orbs contributed towards next level-up:\n'
            f'\u2002{Emojis.Expansion.standalone} {pbar} {Emojis.orb} {orbs_required - orbs_contributed:,} '
            f'remaining until power level {level + 1}\n'
        ))
        self._power_row.update()
        self.add_item(self._power_row)
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        level, orbs_contributed, orbs_required = self.digging.railgun_cooldown_level_data
        at_next_level = self.digging.compute_railgun_cooldown(level + 1)
        difference = abs(at_next_level - self.digging.railgun_cooldown)
        pbar = progress_bar(orbs_contributed / orbs_required)

        self.add_item(
            ui.TextDisplay(f'### Railgun Cooldown \u23f1\ufe0f\n-# Upgrade Level {level:,}')
        ).add_item(ui.TextDisplay(
            f'- Current Cooldown (lvl {level}): **{humanize_duration(self.digging.railgun_cooldown, depth=2)}**\n'
            f'- Next Level-up (lvl {level + 1}): **{humanize_duration(at_next_level, depth=2)}** (-{humanize_duration(difference, short=True)})\n'
        )).add_item(ui.Separator(visible=False)).add_item(ui.TextDisplay(
            f'{Emojis.orb} {orbs_contributed:,}/{orbs_required:,} orbs contributed towards next level-up:\n'
            f'\u2002{Emojis.Expansion.standalone} {pbar} {Emojis.orb} {orbs_required - orbs_contributed:,} '
            f'remaining until cooldown level {level + 1}\n'
        ))
        self._cooldown_row.update()
        self.add_item(self._cooldown_row)
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        self.add_item(ui.Section(
            f'You have {Emojis.orb} **{self.record.orbs:,}** available',
            accessory=SimpleRefreshButton(self.update),
        ))


class RailgunView(UserLayoutView):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx.author, timeout=60)
        self.ctx: Context = ctx
        self.add_item(container := RailgunContainer(ctx))
        self.container = container
        self.container.update()


class PurchaseDrillButton(ui.Button['DrillsContainer']):
    def __init__(self, parent: DrillsContainer) -> None:
        super().__init__(style=discord.ButtonStyle.success)
        self.host: DrillsContainer = parent

    @property
    def price(self) -> Price:
        return self.host.drills.drill_price

    async def callback(self, interaction: TypedInteraction) -> Any:
        record = self.host.record
        if not self.price.check(record):
            return await interaction.response.send_message(
                f'You need {self.price.principal_chunk} to buy a drill, but you don\'t have that many.',
                ephemeral=True,
            )

        if not await check_transaction_lock(self.host.ctx):
            return

        async with get_transaction_lock(self.host.ctx, update_jump_url=True):
            original_id = interaction.message.id
            confirmed = await self.host.ctx.confirm(
                f'{DrillSkins.standard.emoji} Are you sure you want to buy a **drill** for {self.price.principal_chunk}?',
                interaction=interaction,
                replace_interaction='next_interaction',
                ephemeral=True,
                edit=False,
            )
            next_interaction = getattr(self.host.ctx, 'next_interaction', interaction)
            if not confirmed:
                return await next_interaction.response.edit_message(content='Cancelled.', view=None)

            price = self.price
            async with record.db.transaction(record) as conn:
                await price.charge(record, connection=conn)
                await self.host.drills.add_drill(connection=conn)

        await self.host.update()
        dig_start_mention = '`.dig start`'  # self.host.ctx.bot.tree.get_app_command('dig start').mention
        await next_interaction.response.edit_message(
            content=(
                f'{DrillSkins.standard.emoji} Purchased a **drill** for {price.principal_chunk}.\n'
                f'-# Enter a digging session ({dig_start_mention}) to place your new drill!'
            ),
            view=None,
        )
        await interaction.followup.edit_message(original_id, view=self.host.view)


class DrillActionRow(ui.ActionRow['DrillsView']):
    def __init__(self, parent: DrillsContainer, drill: DiggingDrillRecord) -> None:
        super().__init__()
        self.host: DrillsContainer = parent
        self.drill: DiggingDrillRecord = drill

        if drill.state is DiggingDrillState.recharging:
            self.charge_drill.style = discord.ButtonStyle.secondary
            self.charge_drill.label = 'Discharge'
            self.charge_drill.emoji = None
        elif drill.battery_minutes_remaining >= drill.battery_capacity:
            self.charge_drill.disabled = True

    @property
    def drills(self) -> DiggingDrillsManager:
        return self.host.drills

    @ui.button(label='Charge', style=discord.ButtonStyle.primary, emoji=Emojis.bolt)
    async def charge_drill(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        await self.drill.set_state(
            DiggingDrillState.recharging
            if self.drill.state is not DiggingDrillState.recharging
            else DiggingDrillState.idle
        )
        await self.host.update()
        await interaction.response.edit_message(view=self.view)

    @ui.button(label='Upgrade', style=discord.ButtonStyle.secondary, emoji='\u23eb')
    async def upgrade_drill(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        self.host.upgrading = self.drill
        self.host.previewed_skin = self.drill.skin
        await self.host.update()
        await interaction.response.edit_message(view=self.view)


class DrillsPageRow(ui.ActionRow['DrillsView']):
    def __init__(self, parent: DrillsContainer) -> None:
        super().__init__()
        self.host: DrillsContainer = parent
        self.previous_page.disabled = parent.page <= 0
        self.next_page.disabled = parent.page >= parent.max_page

    async def _turn(self, interaction: TypedInteraction, offset: int) -> None:
        self.host.page += offset
        await self.host.update()
        await interaction.response.edit_message(view=self.view)

    @ui.button(label='Previous', style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        await self._turn(interaction, -1)

    @ui.button(label='Next', style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        await self._turn(interaction, 1)


class DrillStatUpgradeButton(ui.Button['DrillsView']):
    """Buys one upgrade of a stat. `price` returns None when the stat is maxed out."""

    def __init__(
        self, parent: DrillsContainer, *, price: Callable[[], Price | None], upgrade: Callable[..., Awaitable[None]],
    ) -> None:
        super().__init__(style=discord.ButtonStyle.success)
        self.host: DrillsContainer = parent
        self._price = price
        self._upgrade = upgrade

        if current := price():
            self.label = f'Upgrade ({current.principal_label})'
            self.emoji = current.principal_emoji
            self.disabled = not current.check(parent.record)
        else:
            self.label = 'Maxed out!'
            self.style = discord.ButtonStyle.secondary
            self.disabled = True

    async def callback(self, interaction: TypedInteraction) -> Any:
        await check_transaction_lock(self.host.ctx)
        async with get_transaction_lock(self.host.ctx, update_jump_url=True):
            price = self._price()
            if price is None or not price.check(self.host.record):
                await self.host.update()
                return await interaction.response.edit_message(view=self.host.view)

            async with self.host.ctx.db.transaction(self.host.record) as conn:
                await price.charge(self.host.record, connection=conn)
                await self._upgrade(connection=conn)

        await self.host.update()
        await interaction.response.edit_message(view=self.host.view)


class DrillSkinSelect(ui.Select['DrillsView']):
    def __init__(self, parent: DrillsContainer) -> None:
        drill = parent.upgrading
        super().__init__(placeholder='Browse drill skins', options=[
            discord.SelectOption(
                label=skin.name,
                value=skin.key,
                emoji=skin.emoji,
                description=(
                    'Equipped' if skin is drill.skin
                    else 'Unlocked' if drill.has_skin(skin)
                    else f'{skin.price.principal_label} \u2022 Requires drill level {skin.drill_level_required}'
                    if skin.drill_level_required else skin.price.principal_label
                ),
                default=skin is parent.previewed_skin,
            )
            for skin in DRILL_SKIN_ORDER
        ])
        self.host: DrillsContainer = parent

    async def callback(self, interaction: TypedInteraction) -> Any:
        self.host.previewed_skin = get_by_key(DrillSkins, self.values[0])
        await self.host.update()
        await interaction.response.edit_message(view=self.host.view)


class DrillSkinButton(ui.Button['DrillsView']):
    """Equips the previewed skin, buying it first if necessary."""

    def __init__(self, parent: DrillsContainer) -> None:
        super().__init__(style=discord.ButtonStyle.success)
        self.host: DrillsContainer = parent
        self.drill: DiggingDrillRecord = parent.upgrading
        self.skin: DrillSkin = parent.previewed_skin

        if self.skin is self.drill.skin:
            self.label = 'Equipped!'
            self.style = discord.ButtonStyle.secondary
            self.disabled = True
        elif self.drill.has_skin(self.skin):
            self.label = 'Equip'
            self.style = discord.ButtonStyle.primary
        elif self.drill.level < self.skin.drill_level_required:
            self.label = f'Drill level {self.skin.drill_level_required} required'
            self.style = discord.ButtonStyle.secondary
            self.disabled = True
        else:
            self.label = f'Buy ({self.skin.price.principal_label})'
            self.emoji = self.skin.price.principal_emoji
            self.disabled = not self.skin.price.check(parent.record)

    async def callback(self, interaction: TypedInteraction) -> Any:
        if self.drill.has_skin(self.skin):
            await self.drill.equip_skin(self.skin)
            await self.host.update()
            return await interaction.response.edit_message(view=self.host.view)

        ctx, record, price = self.host.ctx, self.host.record, self.skin.price
        await check_transaction_lock(ctx)
        async with get_transaction_lock(ctx, update_jump_url=True):
            original_id = interaction.message.id
            confirmed = await ctx.confirm(
                f'Are you sure you want to buy the {self.skin.emoji} **{self.skin.name}** skin for '
                f'{price.principal_chunk}?\n-# This only unlocks it for the drill you are upgrading.',
                interaction=interaction,
                replace_interaction='next_interaction',
                ephemeral=True,
                edit=False,
            )
            next_interaction = getattr(ctx, 'next_interaction', None)
            if next_interaction is None:  # Timed out
                return
            if not confirmed:
                return await next_interaction.response.edit_message(content='Cancelled.', view=None)
            if not price.check(record):
                return await next_interaction.response.edit_message(
                    content=f'You need {price.principal_chunk} to buy this skin.', view=None,
                )

            async with ctx.db.transaction(record) as conn:
                await price.charge(record, connection=conn)
                await self.drill.equip_skin(self.skin, connection=conn)

        await self.host.update()
        await next_interaction.response.edit_message(
            content=f'Bought and equipped {self.skin.emoji} **{self.skin.name}** for {price.principal_chunk}.', view=None,
        )
        await interaction.followup.edit_message(original_id, view=self.host.view)


class DrillUpgradeBackRow(ui.ActionRow['DrillsView']):
    def __init__(self, parent: DrillsContainer) -> None:
        super().__init__()
        self.host: DrillsContainer = parent

    @ui.button(label='Back to Drills', style=discord.ButtonStyle.secondary)
    async def back(self, interaction: TypedInteraction, _button: ui.Button) -> Any:
        self.host.upgrading = None
        await self.host.update()
        await interaction.response.edit_message(view=self.view)


class DrillsContainer(ui.Container['DrillsView']):
    PER_PAGE: Final[int] = 3  # Views are limited to 40 components, including nested ones

    def __init__(self, ctx: Context) -> None:
        super().__init__()
        self.ctx: Context = ctx
        self.record: UserRecord = ctx.author_record
        self.digging: DiggingManager = self.record.digging_manager
        self.drills: DiggingDrillsManager = self.digging.drills
        self.page: int = 0
        self.upgrading: DiggingDrillRecord | None = None
        self.previewed_skin: DrillSkin = DrillSkins.standard

    @property
    def max_page(self) -> int:
        return max(0, len(self.drills.cached) - 1) // self.PER_PAGE

    def _update_upgrades(self, drill: DiggingDrillRecord) -> None:
        level, xp, required = drill.level_data
        self.add_item(ui.Section(
            f'## Upgrade {drill.skin.name}\n-# Level {level} ({xp:,}/{required:,} XP)',
            f'You have {Emojis.orb} **{self.record.orbs:,}** and {Emojis.coin} **{self.record.wallet:,}**',
            accessory=ui.Thumbnail(image_url_from_emoji(drill.skin.emoji)),
        ))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        multiplier = drill.skin.hp_multiplier
        self.add_item(ui.Section(
            f'### {Emojis.hp} Power\n**{drill.hp_per_minute:,.1f} HP** per minute\n'
            f'-# +{drill.HP_UPGRADE_STEP * multiplier:g} HP per upgrade \u2022 '
            f'{drill.hp_upgrades}/{drill.MAX_UPGRADES} upgrades',
            accessory=DrillStatUpgradeButton(self, price=lambda: drill.hp_upgrade_price, upgrade=drill.upgrade_hp),
        ))
        multiplier = drill.skin.battery_capacity_multiplier
        self.add_item(ui.Section(
            f'### {Emojis.Battery.full} Battery\n**{round(drill.battery_capacity):,} minutes** of drilling\n'
            f'-# +{drill.BATTERY_UPGRADE_STEP * multiplier:g} minutes per upgrade \u2022 '
            f'{drill.battery_upgrades}/{drill.MAX_UPGRADES} upgrades',
            accessory=DrillStatUpgradeButton(
                self, price=lambda: drill.battery_upgrade_price, upgrade=drill.upgrade_battery,
            ),
        ))
        drills = self.drills
        self.add_item(ui.Section(
            f'### {Emojis.bolt} Charging (all drills)\n'
            f'**{drills.recharge_efficiency * 60:g} minutes** of drilling per hour of charging\n'
            f'-# +{drills.RECHARGE_EFFICIENCY_STEP * 60:g} minutes per upgrade \u2022 Shared between charging drills',
            accessory=DrillStatUpgradeButton(
                self, price=lambda: drills.recharge_upgrade_price, upgrade=drills.upgrade_recharge_efficiency,
            ),
        ))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        skin = self.previewed_skin
        self.add_item(ui.Section(
            f'### {skin.emoji} {skin.name}\n{skin.description}\n'
            f'-# {skin.hp_multiplier:g}x power \u2022 {skin.battery_capacity_multiplier:g}x battery',
            accessory=DrillSkinButton(self),
        ))
        self.add_item(ui.ActionRow().add_item(DrillSkinSelect(self)))
        self.add_item(DrillUpgradeBackRow(self))

    async def update(self) -> None:
        await self.drills.refresh_drill_states()

        self.clear_items()
        if self.upgrading is not None:
            return self._update_upgrades(self.upgrading)

        self.page = min(self.page, self.max_page)
        self.add_item(ui.Section(
            f'## {self.ctx.author}\'s Drills',
            '-# Drills will automatically dig for you in the background, even while you are away.',
            accessory=SimpleRefreshButton(self.update),
        ))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))
        if count := self.drills.recharging_count:
            recharging = ' '.join(record.skin.emoji for record in self.drills.recharging_drills)
            s = '' if count == 1 else 's'
            efficiency = (
                f'{humanize_duration(60 * count / self.drills.recharge_efficiency, short=True)} of charge {Emojis.arrow} 1 minute of drilling'
            )
            self.add_item(ui.TextDisplay(
                f'>>> -# {count} drill{s} currently recharging: {recharging}\n'
                f'-# {Emojis.Expansion.standalone} Charging efficiency: {efficiency}'
            ))

        start = self.page * self.PER_PAGE
        for i, record in enumerate(list(self.drills.cached.values())[start:start + self.PER_PAGE]):
            if i != 0 or count:
                self.add_item(ui.Separator(visible=False))

            level, xp, required = record.level_data
            battery_ratio = record.battery_minutes_remaining / record.battery_capacity
            battery_pbar_style = Emojis.GreenProgressBars if battery_ratio > 0.3 else Emojis.RedProgressBars
            battery_text = (
                f'{Emojis.Battery.from_ratio(battery_ratio)} {progress_bar(battery_ratio, provider=battery_pbar_style)}  {battery_ratio:.0%} battery'
            )
            if record.battery_expires_at is not None and record.battery_expires_at > discord.utils.utcnow():
                verb = 'runs out' if record.state is DiggingDrillState.drilling else '100%'
                battery_text += f'\n{Emojis.Expansion.standalone} {verb} {format_dt(record.battery_expires_at, "R")}'
                if record.state is DiggingDrillState.recharging:
                    percent_remaining = 100 - battery_ratio * 100
                    minutes_remaining = (record.battery_expires_at - discord.utils.utcnow()).total_seconds() / 60
                    percent_per_minute = percent_remaining / minutes_remaining
                    battery_text += f' ({percent_per_minute:+.2f}% per minute)'

            status = {
                DiggingDrillState.idle: f'{Emojis.disabled} **Inactive**',
                DiggingDrillState.drilling: f'{Emojis.enabled} **Active**',
                DiggingDrillState.recharging: f'{Emojis.bolt} **Charging**',
            }[record.state]

            if record.state is DiggingDrillState.drilling and record.battery_minutes_remaining < 0.01:
                status = f'{Emojis.warning} **Out of Battery**'

            if record.state is not DiggingDrillState.idle:
                status += f' since {format_dt(record.state_changed_at, "R")}'

            if record.state is DiggingDrillState.drilling:
                status += (
                    f'\n{Emojis.Expansion.first} **{record.biome.display}** at {record.current_biome.state.get_drill_depth(record.drill_id)}m'
                    f'\n{Emojis.Expansion.last} {Emojis.hp} **{record.hp_dealt_since_state_changed:,} HP** dealt this session'
                )

            self.add_item(ui.Section(
                f'### {record.skin.name}\n-# Level {level} ({xp:,}/{required:,} XP)\n'
                f'-# {round(record.hp_per_minute):,} HP per minute  \u2022  {round(record.battery_capacity)} minutes of battery capacity\n',
                f'{status}\n{battery_text}',
                accessory=ui.Thumbnail(image_url_from_emoji(record.skin.emoji)),
            ))
            self.add_item(DrillActionRow(self, record))

        if self.max_page:
            self.add_item(DrillsPageRow(self))
        if self.drills.cached:
            self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        btn = PurchaseDrillButton(self)
        if len(self.drills.cached) >= self.drills.max_drills:
            btn.label = 'Max drills reached'
            btn.style = discord.ButtonStyle.secondary
            btn.disabled = True
        else:
            btn.label = (
                ('Buy new drill for ' if self.drills.cached else 'Unlock drill for ')
                + self.drills.drill_price.principal_label
            )
            btn.style = discord.ButtonStyle.success
            btn.emoji = self.drills.drill_price.principal_emoji
        self.add_item(ui.Section(
            f'You own {len(self.drills.cached)} out of {self.drills.max_drills:,} drills.\n'
            f'-# You can gain more drill slots by prestiging.'
            if self.drills.cached else "You haven't unlocked drilling yet.",
            accessory=btn,
        ))


class DrillsView(UserLayoutView):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx.author, timeout=300)
        self.ctx: Context = ctx
        self.add_item(container := DrillsContainer(ctx))
        self.container = container

    async def prepare(self) -> None:
        await self.container.update()


setup = DiggingCog.simple_setup
