from __future__ import annotations

import random
import struct
import zlib
from asyncio import gather, sleep
from base64 import b64decode, b64encode, urlsafe_b64encode
from collections import defaultdict
from enum import Enum
from itertools import product
from math import ceil, hypot
from io import BytesIO
from logging import getLogger
from typing import ClassVar, Literal, NamedTuple, TypeAlias, Self, TYPE_CHECKING

import ormsgpack
from discord import ButtonStyle, Embed, File, HTTPException, MediaGalleryItem, Message, SelectOption, ui
from discord.utils import MISSING, format_dt, utcnow
from PIL import Image, ImageChops, ImageDraw

from app.data.digging import Backpack, Backpacks, Biome, Biomes, DrillSkins
from app.data.pets import Pets
from app.data.quests import QuestTemplates
from app.data.items import ItemRarity, ItemType, Items, Item, Reward, ToolMetadata
from app.util.common import (
    executor_function,
    get_by_key,
    humanize_duration,
    image_url_from_emoji,
    progress_bar,
    weighted_choice,
)
from app.util.types import TypedInteraction
from app.util.views import AnyUser, UserLayoutView
from config import Colors, Emojis

if TYPE_CHECKING:
    from app.core import Bot, Context
    from app.database import (
        DiggingBiome, DiggingDrillRecord, DiggingManager,
        InventoryManager, PetManager, QuestManager, UserRecord,
    )

log = getLogger(__name__)

RGB: TypeAlias = tuple[int, int, int]

SAVE_SHORTHANDS_K2V = dict(
    # ores
    iron='I',
    copper='C',
    silver='S',
    gold='G',
    obsidian='O',
    emerald='E',
    ruby='R',
    diamond='D',
    # worms
    worm='W',
    gummy_worm='U',
    hook_worm='H',
    earthworm='A',
    poly_worm='P',
    dust_mite='M',
)
SAVE_SHORTHANDS_V2K = {v: k for k, v in SAVE_SHORTHANDS_K2V.items()}
SAVE_SHORTHANDS_V2K['dust_mte'] = 'dust_mite'  # The key used to be misspelled


class DiggingTarget(Enum):
    down = 0
    left = 1
    right = 2


class Cell:
    @property
    def is_untouched_dirt(self) -> bool:
        return False

    @property
    def is_empty(self) -> bool:
        return isinstance(self, EmptyCell)

    @property
    def is_vacant(self) -> bool:  # whether we can move into this cell
        return True

    @property
    def hp(self) -> float:
        return 0.0

    @hp.setter
    def hp(self, value: float) -> None:
        pass

    @property
    def emoji(self) -> str | None:
        raise NotImplementedError

    def to_reward(self) -> Reward:
        raise NotImplementedError

    def to_bytes(self) -> bytes:
        raise NotImplementedError


class EmptyCell(Cell):
    @property
    def emoji(self) -> str | None:
        return None

    def to_reward(self) -> Reward:
        return Reward()

    def to_bytes(self) -> bytes:
        return _GridParser.OP_EMPTY.to_bytes()


class CoinsCell(Cell):
    def __init__(self, coins: int) -> None:
        self.coins: int = coins

    @property
    def emoji(self) -> str:
        return Emojis.coin

    def to_reward(self) -> Reward:
        return Reward(coins=self.coins)

    def to_bytes(self) -> bytes:
        return _GridParser.OP_COINS.to_bytes() + self.coins.to_bytes(3, 'big')


class OrbsCell(Cell):
    def __init__(self, orbs: int) -> None:
        self.orbs: int = orbs

    @property
    def emoji(self) -> str:
        return Emojis.orb

    def to_reward(self) -> Reward:
        return Reward(orbs=self.orbs)

    def to_bytes(self) -> bytes:
        return _GridParser.OP_ORBS.to_bytes() + self.orbs.to_bytes()


class ItemCell(Cell):
    def __init__(self, item: Item, hp: float = MISSING, *, biome: Biome) -> None:
        self.item: Item = item
        self.max_hp: float = item.hp * (biome.ore_hp_multiplier if item.type is ItemType.ore else 1)
        self._hp: float = hp if hp is not MISSING else self.max_hp

    @property
    def is_untouched_dirt(self) -> bool:
        return self.item.type is ItemType.dirt and self.hp >= self.max_hp

    @property
    def is_vacant(self) -> bool:
        return self.hp <= 0

    @property
    def hp(self) -> float:
        return self._hp

    @hp.setter
    def hp(self, value: float) -> None:
        self._hp = value

    @property
    def emoji(self) -> str | None:
        return self.item.emoji if self.item.type is not ItemType.dirt else None

    def to_reward(self) -> Reward:
        return Reward(items={self.item: 1})

    def to_bytes(self) -> bytes:
        hp_bytes = max(0, round(self.hp * 10)).to_bytes(2, "big")
        if self.item.type is ItemType.dirt:
            if self.hp >= self.max_hp:
                return _GridParser.OP_DIRT.to_bytes()
            return _GridParser.OP_DIRT_HP.to_bytes() + hp_bytes

        key = self.item.key
        if key in SAVE_SHORTHANDS_K2V:
            key = SAVE_SHORTHANDS_K2V[key]

        key_bytes = key.encode('ascii')
        length_bytes = len(key).to_bytes()
        if self.hp >= self.max_hp:
            return _GridParser.OP_ITEM.to_bytes() + length_bytes + key_bytes
        return _GridParser.OP_ITEM_HP.to_bytes() + length_bytes + key_bytes + hp_bytes


class _GridParser:
    OP_EMPTY = 0x00  # \x00
    OP_DIRT = 0x01  # \x01
    OP_DIRT_HP = 0x02  # \x02 ++ (dirt_hp*10 as u16)
    OP_COINS = 0x03  # \x03 ++ (coins as u24)
    OP_ORBS = 0x04  # \x04 ++ (orbs as u8)
    OP_ITEM = 0x05  # \x05 ++ (length of key as u8) ++ (key)
    OP_ITEM_HP = 0x06  # \x06 ++ (length of key as u8) ++ (key) ++ (item_hp*10 as u16)

    OP_DIRT_FULL_ROW = 0x10  # \x10
    OP_DIRT_FULL_ROW_MINUS_EMPTY = 0x11  # \x11 ++ (index of empty cell as u8)
    OP_DIRT_FULL_ROW_MINUS_CELL = 0x12  # \x12 ++ (index of cell as u8) ++ (cell)
    OP_DIRT_FULL_ROW_MINUS_EMPTY_AND_CELL = 0x13  # \x13 ++ (index of empty cell as u8) + (index of cell as u8) ++ (cell)
    # \x14 ++ (index of empty cell as u8) ++ (index of first cell as u8) ++ (index of second cell as u8) ++ (first cell) ++ (second cell)
    OP_DIRT_FULL_ROW_MINUS_EMPTY_AND_TWO_CELLS = 0x14
    OP_LOSSY_ROWS = 0x20  # \x20 ++ (nrows as u8), where these rows were discarded and are not in the data

    def __init__(self, biome: Biome, raw: bytes, width: int) -> None:
        self.biome: Biome = biome
        self.raw = raw
        self.width = width
        self.cursor = 0

    def peek_byte(self) -> int:
        if self.cursor < len(self.raw):
            return self.raw[self.cursor]
        raise EOFError

    def consume_byte(self) -> int:
        if self.cursor >= len(self.raw):
            raise EOFError
        byte = self.raw[self.cursor]
        self.cursor += 1
        return byte

    def consume_int(self, bytelength: int) -> int:
        value = int.from_bytes(self.raw[self.cursor:self.cursor + bytelength], 'big')
        self.cursor += bytelength
        return value

    def consume_u16(self) -> int:
        return self.consume_int(2)

    def consume_u24(self) -> int:
        return self.consume_int(3)

    def consume_hp(self) -> float:
        return self.consume_u16() / 10.0

    def consume_item(self) -> Item:
        length = self.consume_byte()
        key_bytes = self.raw[self.cursor:self.cursor + length]
        self.cursor += length
        try:
            key = key_bytes.decode('ascii')
        except UnicodeDecodeError:
            raise ValueError(f'Invalid item key: {key_bytes.decode(errors="ignore")}')
        if key in SAVE_SHORTHANDS_V2K:
            key = SAVE_SHORTHANDS_V2K[key]

        item = get_by_key(Items, key)
        if item is None:
            raise ValueError(f'Unknown item key: {key}')
        return item

    def parse_cell(self, op: int, dirt: Item) -> Cell:
        match op:
            case self.OP_EMPTY:
                return EmptyCell()
            case self.OP_DIRT:
                return ItemCell(dirt, biome=self.biome)
            case self.OP_DIRT_HP:
                return ItemCell(dirt, self.consume_hp(), biome=self.biome)
            case self.OP_COINS:
                return CoinsCell(self.consume_u24())
            case self.OP_ORBS:
                return OrbsCell(self.consume_byte())
            case self.OP_ITEM:
                return ItemCell(self.consume_item(), biome=self.biome)
            case self.OP_ITEM_HP:
                return ItemCell(self.consume_item(), self.consume_hp(), biome=self.biome)
            case _:
                raise ValueError(f'Unknown cell opcode: {op}')

    def _parse_row_op(self, op: int, dirt: Item) -> list[Cell]:
        row = [ItemCell(dirt, biome=self.biome) for _ in range(self.width)]
        match op:
            case self.OP_DIRT_FULL_ROW:
                pass
            case self.OP_DIRT_FULL_ROW_MINUS_EMPTY:
                row[self.consume_byte()] = EmptyCell()
            case self.OP_DIRT_FULL_ROW_MINUS_CELL:
                idx = self.consume_byte()
                row[idx] = self.parse_cell(self.consume_byte(), dirt)
            case self.OP_DIRT_FULL_ROW_MINUS_EMPTY_AND_CELL:
                empty_idx = self.consume_byte()
                cell_idx = self.consume_byte()
                row[empty_idx] = EmptyCell()
                row[cell_idx] = self.parse_cell(self.consume_byte(), dirt)
            case self.OP_DIRT_FULL_ROW_MINUS_EMPTY_AND_TWO_CELLS:
                empty_idx = self.consume_byte()
                first_idx = self.consume_byte()
                second_idx = self.consume_byte()
                row[empty_idx] = EmptyCell()
                row[first_idx] = self.parse_cell(self.consume_byte(), dirt)
                row[second_idx] = self.parse_cell(self.consume_byte(), dirt)
            case _:
                raise ValueError(f'Unknown row opcode: {op}')

        return row

    def parse_row(self, dirt: Item) -> list[Cell]:
        op = self.peek_byte()  # is this a row operation?
        if op >= 0x10:  # row opcodes
            self.consume_byte()  # consume the opcode
            return self._parse_row_op(op, dirt)

        row = []
        while self.cursor < len(self.raw) and len(row) < self.width:
            row.append(self.parse_cell(self.consume_byte(), dirt))
        return row

    def parse(self) -> list[list[Cell]]:
        grid = []
        while self.cursor < len(self.raw):
            op = self.peek_byte()

            if op == self.OP_LOSSY_ROWS:
                self.consume_byte()  # consume the opcode
                for _ in range(self.consume_byte()):
                    dirt = self.biome.get_layer(len(grid)).dirt
                    grid.append([ItemCell(dirt, biome=self.biome) for _ in range(self.width)])
                continue

            dirt = self.biome.get_layer(len(grid)).dirt
            grid.append(self.parse_row(dirt))

        return grid


def decode_grid(biome: Biome, raw: bytes, *, width: int = MISSING) -> list[list[Cell]]:
    if width is MISSING:
        width = DiggingState.GRID_WIDTH
    return _GridParser(biome, raw, width).parse()


class NavigationRow(ui.ActionRow['DiggingSession']):
    async def _go(self, itx: TypedInteraction, target: DiggingTarget, dx: int) -> None:
        state = self.view.state
        x, y = state.position
        if 0 <= x + dx < state.GRID_WIDTH:  # the button could be outdated, e.g. if it was clicked twice
            if y < 0 or state.grid[y][x + dx].is_empty:
                state.position = (x + dx, y)
                state.normalize()
            else:
                state.target = target
        self.view.container.update()

        image = await self.view.generate_image()
        await itx.response.edit_message(view=self.view, attachments=[image])

    @ui.button(style=ButtonStyle.secondary, emoji='\u2b05')
    async def left(self, itx: TypedInteraction, _button: ui.Button) -> None:
        await self._go(itx, DiggingTarget.left, -1)

    @ui.button(style=ButtonStyle.secondary, emoji='\u23ec')
    async def down(self, itx: TypedInteraction, _button: ui.Button) -> None:
        self.view.state.target = DiggingTarget.down
        if self.view.state.target_cell.is_empty:
            self.view.state.move()
            self.view.state.cleanup_explored()
        self.view.container.update()

        image = await self.view.generate_image()
        await itx.response.edit_message(view=self.view, attachments=[image])

    @ui.button(style=ButtonStyle.secondary, emoji='\u27a1')
    async def right(self, itx: TypedInteraction, _button: ui.Button) -> None:
        await self._go(itx, DiggingTarget.right, 1)


class TargetActionRow(ui.ActionRow['DiggingSession']):
    @ui.button(style=ButtonStyle.secondary)
    async def dig(self, itx: TypedInteraction, _button: ui.Button) -> None:
        state = self.view.state
        cell = state.target_cell

        if state.stamina <= 0:
            return await itx.response.send_message(
                f'{Emojis.bolt} You are too tired to dig! Your stamina refills over time, and will be full '
                f'{format_dt(state.digging.stamina_full_at, "R")}.',
                ephemeral=True,
            )
        if not state.can_dig_target:  # the button could be outdated, e.g. if drills filled the backpack
            self.view.container.update()
            return await itx.response.edit_message(view=self.view, attachments=[await self.view.generate_image()])

        tool = state.pickaxe if isinstance(cell, ItemCell) and cell.item.type is ItemType.ore else state.shovel
        hp_dealt = min(
            (tool.metadata.strength if tool else 1) * state.hp_multiplier,
            cell.hp,
        )
        cell.hp -= hp_dealt
        state.use_stamina()

        # All of these changes have to be made before waiting for anything, because the user can surface in the meantime
        if random.random() < 0.7:
            self.view.xp_earned += random.randint(2, 4)
            self.view.bank_space_earned += random.randint(1, 3)

        if cell.is_vacant:
            if state.target is DiggingTarget.down:
                state.move()
                while state.target_cell.is_empty:
                    state.move()
            else:
                state.collect_target()
            state.cleanup_explored()
        self.view.container.update()

        if quest := state.quests.get_active_quest(QuestTemplates.dig_hp):
            await quest.add_progress(int(hp_dealt))

        attachments = [await self.view.generate_image()]
        await itx.response.edit_message(view=self.view, attachments=attachments)


class HeaderRow(ui.ActionRow['DiggingSession']):
    def __init__(self, *, parent: DiggingContainer) -> None:
        self.host: DiggingContainer = parent
        super().__init__()

    def update(self) -> None:
        item_count = sum(self.host.state.collected.items.values())
        s = '' if item_count == 1 else 's'

        self.show_collected_coins.label = format(self.host.state.collected.coins, ',')
        self.show_collected_orbs.label = format(self.host.state.collected.orbs, ',')
        self.show_collected_items.emoji = self.host.state.backpack.emoji
        self.show_collected_items.label = f'{item_count} item{s}'
        self.show_collected_items.disabled = not self.host.state.collected.items

        if self.view and self.view.is_finished():
            self.show_collected_coins.disabled = True
            self.show_collected_orbs.disabled = True
            self.show_collected_items.disabled = True

    @ui.button(style=ButtonStyle.secondary, emoji=Emojis.coin)
    async def show_collected_coins(self, itx: TypedInteraction, _) -> None:
        base = self.host.state.collected.coins
        multiplier = self.host.state.record.coin_multiplier_in_ctx(self.view.ctx)
        multipliers_mention = self.host.ctx.bot.tree.get_app_command('multiplier').mention
        extra = '' if multiplier <= 1 else (
            f'\n{Emojis.Expansion.standalone} You will receive {Emojis.coin} **{round(base * multiplier):,}** because '
            f'you have a **+{multiplier - 1:.1%} coin multiplier** ({multipliers_mention})'
        )
        await itx.response.send_message(
            content=f'You have collected {Emojis.coin} **{base:,}**' + extra,
            ephemeral=True,
        )

    @ui.button(style=ButtonStyle.secondary, emoji=Emojis.orb)
    async def show_collected_orbs(self, itx: TypedInteraction, _) -> None:
        await itx.response.send_message(
            content=f'You have collected {Emojis.orb} **{self.host.state.collected.orbs:,}**',
            ephemeral=True,
        )

    @ui.button(style=ButtonStyle.secondary)
    async def show_collected_items(self, itx: TypedInteraction, _) -> None:
        display = self.host.state.collected_display
        display = f'### You have collected:\n{display}' if display else 'No items collected yet.'
        await itx.response.send_message(
            content=display + f'\n-# Using **{self.host.state.backpack.display}**',
            ephemeral=True,
        )


class DiggingContainer(ui.Container['DiggingSession']):
    def __init__(self, session: DiggingSession) -> None:
        self.host: DiggingSession = session
        self._header: ui.Section = ui.Section(accessory=ui.Thumbnail(
            media=self.ctx.author.display_avatar.with_size(64).url
        ))
        self._header_items_display = ui.TextDisplay('')
        self._header_row = HeaderRow(parent=self)
        self._navigation_row: NavigationRow = NavigationRow()
        self._target_info: list[ui.Item] = []
        self._target_row: TargetActionRow = TargetActionRow()
        self._action_row = DiggingActionRow()

        super().__init__()
        self.add_item(self._action_row)  # stage for update

    @property
    def state(self) -> DiggingState:
        return self.host.state

    @property
    def ctx(self) -> Context:
        return self.host.ctx

    def update_header(self) -> None:
        state = self.state
        stamina_pbar = progress_bar(state.stamina / state.max_stamina)
        backpack_pbar = progress_bar(state.backpack_occupied / state.backpack.capacity)

        self._header.clear_items()
        entries = list(state.collected.items.items())
        condensed = '\n'.join(
            '-# ' + ' '.join(f'{item.emoji} x{quantity:,}' for item, quantity in entries[i:i + 5])
            for i in range(0, len(entries), 5)
        )
        condensed = f'\n{condensed}' if condensed else ''
        title = f'## {self.ctx.author.display_name}\'s Digging Session'

        items = (
            title,
            f'{Emojis.bolt} {state.stamina:,}/{state.max_stamina:,} \u2002 '
            f'{state.backpack.emoji} {state.backpack_occupied:,}/{state.backpack.capacity:,} \u2002 '
            f'\u23ec {state.depth:,}m',
        ) if self.ctx.author_record.compact_digging else (
            title,
            f'{Emojis.bolt} {stamina_pbar} {state.stamina:,}/{state.max_stamina:,}',
            f'{state.backpack.emoji} {backpack_pbar} {state.backpack_occupied:,}/{state.backpack.capacity:,}'
            + condensed,
        )
        for item in items:
            self._header.add_item(item)

        self._header_row.update()

    def update_navigation_row(self) -> None:
        row = self._navigation_row
        grid = self.state.grid
        x, y = self.state.position

        row.left.disabled = self.state.x == 0
        row.right.disabled = self.state.x == self.state.GRID_WIDTH - 1

        left_cell = grid[y][x - 1] if x > 0 else None
        right_cell = grid[y][x + 1] if x < self.state.GRID_WIDTH - 1 else None

        if self.state.target is DiggingTarget.down:
            row.down.emoji = '\u23ec'  # "See below"
            row.down.disabled = True
        else:
            row.down.emoji = '\u2b07'  # "View bottom"
            row.down.disabled = False

        if y >= 0:
            # view if .. else move. There is no cell beyond the edges, where these buttons are disabled anyway
            row.left.emoji = '\u23ea' if left_cell and left_cell.is_empty else '\u2b05'
            row.right.emoji = '\u23e9' if right_cell and right_cell.is_empty else '\u27a1'
        else:
            row.left.emoji = '\u23ea'  # 'Move Left'
            row.right.emoji = '\u23e9'  # 'Move Right'

    def update_target_info(self) -> None:
        cell = self.state.target_cell
        if cell.is_empty:
            self._target_info = []
            return

        lines = []

        formatted_hp = f'{cell.hp:.1f}'.removesuffix('.0')
        if compact_view := self.ctx.author_record.compact_digging:
            content = ''
            if isinstance(cell, ItemCell):
                content = cell.item.get_display_name(bold=True)
            if cell.hp > 0:
                pbar = progress_bar(cell.hp / cell.max_hp, length=6)
                content += f' \u2002 {Emojis.hp} {formatted_hp}/{cell.max_hp:,g} {pbar}'
            if content:
                lines.append(content)
        else:
            if isinstance(cell, ItemCell):
                lines.append('## ' + f'{cell.item.name} {cell.item.rarity.emoji}')
            if cell.hp > 0:
                s = 's' if cell.item.volume > 1 else ''
                lines.append(
                    f'{Emojis.hp} {progress_bar(cell.hp / cell.max_hp)} {formatted_hp}/{cell.max_hp:,g}\n'
                    f'-# Occupies {cell.item.volume:,} storage unit{s}'
                )

        if isinstance(cell, ItemCell) and not compact_view:
            thumbnail = ui.Thumbnail(media=image_url_from_emoji(cell.item.emoji))
            self._target_info = [ui.Section(*lines, accessory=thumbnail)]
        else:
            self._target_info = [ui.TextDisplay(line) for line in lines]

        btn = self._target_row.dig
        if isinstance(cell, ItemCell) and cell.item.type is ItemType.ore:
            tool = self.state.pickaxe
            if tool is None:
                btn.disabled = True
                btn.label = 'You need a pickaxe to mine this ore!'
                btn.emoji = None
                return
            verb = 'Mine'
        else:
            tool = self.state.shovel
            verb = 'Dig'

        btn.disabled = False
        if self.state.stamina <= 0:
            btn.label = 'You are too tired to dig!'  # Kept enabled, since stamina refills over time
            btn.emoji = Emojis.bolt
        elif isinstance(cell, CoinsCell):
            btn.label = f'Collect {cell.coins:,} coins'
            btn.emoji = Emojis.coin
        elif isinstance(cell, OrbsCell):
            btn.label = f'Collect {cell.orbs:,} orbs' if cell.orbs != 1 else 'Collect orb'
            btn.emoji = Emojis.orb
        elif not self.state.can_carry(cell):
            btn.label = 'Your backpack is too full!'
            btn.disabled = True
            btn.emoji = None
        else:
            btn.label = f'{verb} with {tool.name if tool else "bare hands"}'
            btn.emoji = tool and tool.emoji

    def update(self) -> None:
        self.clear_items()
        self.update_header()

        if compact := self.view.ctx.author_record.compact_digging:
            for item in self._header.children:
                self.add_item(item)
        else:
            self.add_item(self._header)
        self.add_item(self._header_row).add_item(ui.Separator())
        self.add_item(ui.MediaGallery(MediaGalleryItem(media='attachment://digging.png')))

        if not compact:
            s = '' if self.state.depth == 1 else 's'
            self.add_item(ui.TextDisplay(
                f'-# \U0001f5bc\ufe0f Biome: **{self.state.biome.name}** \u2022 '
                f'Depth: {self.state.depth:,} meter{s}'
            ))

        if not self.view.is_finished():
            self.update_navigation_row()
            self.add_item(self._navigation_row).add_item(ui.Separator())
            self.update_target_info()

            if self.state.target_cell.is_empty:
                self.add_item(ui.TextDisplay('No target selected! (Focus on an occupied cell)'))
            else:
                for item in self._target_info:
                    self.add_item(item)
                self.add_item(self._target_row)
                self._action_row.update()
                self.add_item(ui.Separator())

            self.add_item(self._action_row)
        else:
            elapsed = utcnow() - self.state.biome_record.last_session_start
            self.add_item(ui.TextDisplay(f'-# \N{STOPWATCH}\ufe0f {humanize_duration(elapsed)}'))

        self.view.action_row.update()


class PlaceDrillSelect(ui.Select['ActiveDrillsView']):
    def __init__(self, parent: DiggingContainer) -> None:
        super().__init__()
        self.host: DiggingContainer = parent

    @property
    def state(self) -> DiggingState:
        return self.host.state

    def update(self) -> None:
        self.available = [
            drill for drill in self.state.digging.drills.cached.values()
            if not drill.state.is_drilling and drill.battery_minutes_remaining > 0
        ]
        if not self.available:
            self.disabled = True
            self.placeholder = 'No drills available'
            return

        self.disabled = False
        self.placeholder = 'Select a drill to place'

        options = [
            SelectOption(
                label=f'Level {drill.level} {drill.skin.name}',
                description=(
                    f'{round(drill.battery_minutes_remaining)}m battery remaining '
                    f'({drill.battery_minutes_remaining / drill.battery_capacity:.0%})'
                ),
                emoji=drill.skin.emoji,
                value=str(drill.drill_id),
            )
            for drill in self.available
        ]
        if len(options) < 3:
            options.extend(SelectOption(label='\u200b', value=str(-i)) for i in range(1, 4 - len(options)))

        self.options = options

    async def callback(self, itx: TypedInteraction) -> None:
        view = self.view  # Removing this item from the view would unset it
        if self.state.surfaced:  # This menu stays open when the session ends
            return await DiggingSession.send_ended(itx)

        drill_id = int(self.values[0])
        if drill_id < 0:
            return await itx.response.defer()

        drill = self.state.digging.drills.cached.get(drill_id)
        if not drill or drill.state.is_drilling or drill.battery_minutes_remaining <= 0:
            return await itx.response.send_message('That drill is no longer available.', ephemeral=True)

        if any(manifest.x == self.state.x for manifest in self.state.drills):
            return await itx.response.send_message('You already have a drill placed here.', ephemeral=True)

        if not await self.state.place_drill(drill):
            return await DiggingSession.send_ended(itx)
        self.host.update()
        view.update()
        await itx.response.edit_message(view=view)
        await view.interaction.followup.edit_message(
            view.interaction.message.id,
            view=self.host.view,
            attachments=[await self.host.view.generate_image()],
        )


class ActiveDrillsView(ui.LayoutView):
    def __init__(self, parent_interaction: TypedInteraction, parent: DiggingContainer) -> None:
        self.interaction: TypedInteraction = parent_interaction

        super().__init__(timeout=300)
        self._place_drill_select: PlaceDrillSelect = PlaceDrillSelect(parent)
        self.update()

    def update(self) -> None:
        self.clear_items()
        self.add_item(ui.TextDisplay('## Drills'))
        self._place_drill_select.update()
        if available := self._place_drill_select.available:
            s = '' if len(available) == 1 else 's'
            self.add_item(ui.TextDisplay(f'You have {len(available)} available drill{s} to place.'))
            self.add_item(ui.ActionRow().add_item(self._place_drill_select))
        else:
            self.add_item(ui.TextDisplay(
                'You have no drills available to place. Buy, charge, and upgrade your drills with `/dig drills`.'
            ))


class DiggingActionRow(ui.ActionRow['DiggingSession']):
    @property
    def state(self) -> DiggingState:
        return self.view.state

    @ui.button(label='Railgun', style=ButtonStyle.secondary, emoji=Emojis.railgun)
    async def railgun(self, itx: TypedInteraction, _btn: ui.Button):
        if not self.state.digging.railgun_unlocked:
            return await itx.response.send_message('You haven\'t unlocked the railgun yet.', ephemeral=True)
        expiry = self.state.digging.railgun_cooldown_expires_at
        if self.state.railgun_busy:
            return await itx.response.defer()
        if expiry and utcnow() < expiry:
            return await itx.response.send_message(f'Cooldown active (come back {format_dt(expiry, "R")})', ephemeral=True)

        self.state.railgun_busy = True
        try:
            await self.state.record.update(
                dig_railgun_cooldown_expires_at=utcnow() + self.state.digging.railgun_cooldown,
            )
            if self.state.surfaced:
                await self.state.record.update(dig_railgun_cooldown_expires_at=None)
                return await self.view.send_ended(itx)
        finally:
            self.state.railgun_busy = False

        _, added = self.state.cascading_dig(self.state.digging.railgun_power)
        self.state.cleanup_explored()

        display = self.state.get_collected_display(added)
        display += f'\n-# You can use this again {format_dt(self.state.digging.railgun_cooldown_expires_at, "R")}'

        embed = Embed(timestamp=utcnow(), color=Colors.success)
        embed.set_author(name='Used Railgun!')
        embed.set_thumbnail(url=image_url_from_emoji(Emojis.railgun))
        embed.add_field(name='You collected:', value=display, inline=False)

        self.view.container.update()
        await itx.response.edit_message(view=self.view, attachments=[await self.view.generate_image()])
        await self.view.edit_or_send(itx, embed=embed)

    @ui.button(style=ButtonStyle.secondary, label='Drills', emoji=DrillSkins.standard.emoji)
    async def view_drills(self, itx: TypedInteraction, _btn: ui.Button):
        view = ActiveDrillsView(itx, self)
        await itx.response.send_message(view=view, ephemeral=True)

    @ui.button(style=ButtonStyle.danger, label='Remove Drill')
    async def remove_drill(self, itx: TypedInteraction, _btn: ui.Button):
        try:
            manifest = next(m for m in self.state.drills if m.x == self.state.x)
        except StopIteration:
            return await itx.response.send_message('You have no drill placed here.', ephemeral=True)

        async with self.view.ctx.db.acquire() as conn:
            await manifest.drill.set_idle(connection=conn)

        self.view.container.update()
        await itx.response.edit_message(view=self.view, attachments=[await self.view.generate_image()])

    @ui.button(style=ButtonStyle.secondary, emoji=Items.dynamite.emoji)
    async def dynamite(self, itx: TypedInteraction, _btn: ui.Button):
        inventory = self.state.inventory
        if inventory.cached.quantity_of(Items.dynamite) <= 0:
            await itx.response.send_message('You have no dynamite left!', ephemeral=True)
            return

        await inventory.add_item(Items.dynamite, -1)
        if self.state.surfaced:  # The session ended while we were taking the dynamite, so give it back
            await inventory.add_item(Items.dynamite, 1)
            return await self.view.send_ended(itx)

        total_hp, added = self.state.surrounding_dig(self.state.digging.dynamite_power)

        display = self.state.get_collected_display(added) or 'Nothing this time.'
        embed = Embed(timestamp=utcnow(), color=Colors.success)
        embed.description = f'\U0001f4a5 Dealt **{round(total_hp)} HP** to surrounding blocks!'
        embed.set_author(name='Used Dynamite!')
        embed.set_thumbnail(url=image_url_from_emoji(Items.dynamite.emoji))
        embed.add_field(name='You collected:', value=display, inline=False)

        self.view.container.update()
        await itx.response.edit_message(view=self.view, attachments=[await self.view.generate_image()])
        await self.view.edit_or_send(itx, embed=embed)

    def update(self) -> None:
        self.clear_items()
        if self.state.digging.railgun_unlocked:
            self.add_item(self.railgun)
            down = self.state.grid[self.state.y + 1][self.state.x]
            self.railgun.disabled = (
                not self.state.digging.railgun_available or not self.state.can_carry(down)
            )

        dynamite = self.state.inventory.cached.quantity_of(Items.dynamite)
        self.add_item(self.dynamite)
        self.dynamite.label = str(dynamite) if dynamite > 0 else None
        self.dynamite.disabled = dynamite <= 0 or self.state.backpack_occupied == self.state.backpack.capacity

        self.add_item(
            self.remove_drill if any(m.x == self.state.x for m in self.state.drills)
            else self.view_drills
        )


class DiggingExitRow(ui.ActionRow['DiggingSession']):
    def __init__(self, state: DiggingState) -> None:
        super().__init__()
        self.state: DiggingState = state  # self.view is unset once the session ends

    async def base_exit(self, *, is_timeout: bool = False) -> dict:
        view = self.view  # Removing this item from the view would unset it
        await view.state.biome_record.save()
        view.stop()
        view.remove_item(self)
        view.container.update()
        view.container.accent_color = Colors.secondary

        try:
            dig_start_mention = view.ctx.bot.tree.get_app_command('dig start').mention
        except AttributeError:
            dig_start_mention = '`/dig start`'
        view.add_item(ui.Container(
            ui.TextDisplay(
                ('### Exited Digging Session' if not is_timeout else '### Session Timed Out')
                + f'\n-# Resume your digging session by running {dig_start_mention}'
            ),
            accent_color=Colors.secondary,
        ))
        return dict(view=view, attachments=[await view.generate_image()])

    async def base_surface(self) -> dict | None:
        """Ends the session and gives everything collected to the user. Returns ``None`` if it has already ended."""
        view = self.view  # Removing this item from the view would unset it
        if self.state.surfaced:
            return None

        self.state.surfaced = True
        try:
            async with view.ctx.db.acquire() as conn:
                await self.state.recall_drills(conn)  # They can still collect items, so do this before giving rewards
            await self._give_collected()
        except BaseException:
            self.state.surfaced = False  # Nothing was given, so allow trying again
            raise

        view.stop()
        view.remove_item(self)
        view.container.update()
        if self.state.collected:
            view.container.accent_colour = Colors.success

        self.state.position = (self.state.x, -1)
        return dict(view=view, attachments=[await view.generate_image()])

    async def _give_collected(self) -> None:
        depth = self.state.depth
        record = self.state.record
        collected = self.state.collected

        async with self.view.ctx.db.transaction(record) as conn:
            coins = await record.add_coins(collected.coins, ctx=self.view.ctx, connection=conn)
            await collected._replace(coins=0).apply(record, connection=conn)

            if depth > record.deepest_dig:
                await record.update(deepest_dig=depth, connection=conn)

            if quest := self.state.quests.get_active_quest(QuestTemplates.dig_to_depth):
                if depth > quest.progress:
                    await quest.set_progress(depth, connection=conn)

            if quest := self.state.quests.get_active_quest(QuestTemplates.dig_coins):
                await quest.add_progress(self.state.collected.coins, connection=conn)
            if quest := self.state.quests.get_active_quest(QuestTemplates.dig_items):  # non-dirt
                await quest.add_progress(
                    sum(
                        quantity
                        for item, quantity in self.state.collected.items.items()
                        if item.type is not ItemType.dirt
                    ),
                    connection=conn,
                )
            # if quest := self.state.quests.get_active_quest(QuestTemplates.dig_single_item):
            #     await quest.add_progress(kwargs.get(quest.quest.extra, 0), connection=conn)
            if quest := self.state.quests.get_active_quest(QuestTemplates.dig_ores):
                await quest.add_progress(
                    sum(
                        quantity
                        for item, quantity in self.state.collected.items.items()
                        if item.type is ItemType.ore
                    ),
                    connection=conn,
                )
            if quest := self.state.quests.get_active_quest(QuestTemplates.dig_stamina):
                await quest.add_progress(self.state.stamina_used, connection=conn)

            await self.state.biome_record.finish_session(connection=conn)

        self.state.collected = collected._replace(coins=coins)

    @ui.button(style=ButtonStyle.secondary, label='Exit')
    async def exit(self, itx: TypedInteraction, _btn: ui.Button) -> None:
        view = self.view  # Removing this item from the view would unset it
        if not await view.ctx.confirm(
            'Are you sure you want to exit your digging session? You can resume it later.',
            true='Yes, exit my digging session.',
            false='No, I want to keep digging.',
            interaction=itx,
            delete_after=True,
            ephemeral=True,
        ):
            return

        if self.state.surfaced:
            return await view.send_ended(itx)

        meth = itx.message.edit if itx.response.is_done() else itx.response.edit_message
        await meth(**await self.base_exit())

    @ui.button(label='Surface', style=ButtonStyle.secondary, emoji='\u23eb')
    async def surface(self, itx: TypedInteraction, _btn):
        view = self.view  # Removing this item from the view would unset it
        if (
            self.state.stamina / self.state.max_stamina > 0.5
            and self.state.backpack_occupied / self.state.backpack.capacity < 0.5
        ) and not await view.ctx.confirm(
            'Are you sure you want to surface now? You still have stamina left and space in your backpack.\n'
            '-# You can exit instead to continue later. Your stamina refills over time either way.',
            true='Yes, end my digging session and surface!',
            false='No, I want to keep digging.',
            interaction=itx,
            delete_after=True,
            ephemeral=True,
        ):
            return

        if (kwargs := await self.base_surface()) is None:
            return await view.send_ended(itx)

        if itx.response.is_done():
            try:
                await itx.message.edit(**kwargs)
            except HTTPException:  # The message could be gone by now, but we can still show what was earned
                pass
        else:
            await itx.response.edit_message(**kwargs)

        display = self.state.collected_display
        embed = Embed(timestamp=utcnow(), color=Colors.success)
        if display:
            embed.description = '### You earned:\n' + display
            embed.set_author(name='Successful digging session')
        else:
            embed.description = 'You surfaced empty-handed.'
            embed.colour = Colors.warning
        embed.set_footer(
            text=f'Session lasted for {humanize_duration(utcnow() - self.state.biome_record.last_session_start, depth=2)}'
        )
        await view.edit_or_send(itx, embed=embed)

    def update(self) -> None:
        self.clear_items()
        if self.view is None:  # Already removed
            return
        if self.view.is_finished():
            self.view.remove_item(self)
            return

        backpack_full = not self.state.can_carry(self.state.target_cell)
        should_surface = self.state.stamina <= 0 or backpack_full
        self.surface.style = ButtonStyle.success if should_surface else ButtonStyle.secondary
        self.surface.emoji = '\u23eb' if should_surface else None
        if not backpack_full:
            self.add_item(self.exit)
        self.add_item(self.surface)


class DiggingSession(UserLayoutView):
    def __init__(self, ctx: Context, state: DiggingState) -> None:
        super().__init__(ctx.author, timeout=120)
        self.ctx: Context = ctx
        self.state: DiggingState = state
        self.container: DiggingContainer = DiggingContainer(self)

        self.xp_earned: int = 0
        self.bank_space_earned: int = 0

        self.add_item(self.container)
        self.add_item(row := DiggingExitRow(state))
        self.action_row = row

        self._message: Message | None = None

    async def prepare(self) -> None:
        """Prepares the digging session and its assets."""
        await self.state.prepare()
        await self.state.prepare_static_assets(self.ctx.author)
        self.state.normalize()
        await self.state.apply_drills()
        self.container.update()

        self._update_task = self.ctx.bot.loop.create_task(self.state.start_update_loop(self))

    async def generate_image(self, *, draw_hp: bool = True) -> File:
        """Generates the digging session image."""
        return await self.state.generate_image(active=self.state.biome_record.is_active, draw_hp=draw_hp)

    def stop(self) -> None:
        """Stops the digging session and cleans up resources."""
        if hasattr(self, '_update_task') and not self._update_task.done():
            self._update_task.cancel()
        super().stop()

    async def edit_or_send(self, itx: TypedInteraction, **kwargs):
        if msg := self._message:
            try:
                await itx.followup.edit_message(msg.id, **kwargs)
            except HTTPException:
                pass
            else:
                return
        self._message = await itx.followup.send(**kwargs, ephemeral=True, wait=True)

    @staticmethod
    async def send_ended(itx: TypedInteraction) -> None:
        send = itx.followup.send if itx.response.is_done() else itx.response.send_message
        await send('This digging session has already ended.', ephemeral=True)

    async def interaction_check(self, itx: TypedInteraction) -> bool:
        if not await super().interaction_check(itx):
            return False
        if self.state.surfaced:
            await self.send_ended(itx)
            return False
        return True

    async def on_timeout(self) -> None:
        if self.state.surfaced or self.action_row.view is None:  # Already ended
            return

        # Backpack full? Surface automatically
        if self.state.backpack_occupied >= self.state.backpack.capacity:
            kwargs = await self.action_row.base_surface()
        else:
            kwargs = await self.action_row.base_exit(is_timeout=True)

        if kwargs is None:
            return
        if not self.ctx.interaction:
            await self.ctx.maybe_edit(**kwargs)
            return
        try:
            await self.ctx.interaction.edit_original_response(**kwargs)
        except HTTPException:  # Interactions can only be edited for 15 minutes
            pass


class DrillRenderManifest:
    """Locally mutable storage of drill position for rendering"""
    __slots__ = ('x', 'y', '_drill')

    def __init__(self, x: int, y: int, drill: DiggingDrillRecord) -> None:
        self.x = x
        self.y = y
        self._drill = drill

    @property
    def drill(self) -> DiggingDrillRecord:
        return self._drill

    @property
    def position(self) -> tuple[int, int]:
        return self.x, self.y

    def __iter__(self):
        return iter((self.position, self.drill))


def encode_png(image: Image.Image) -> bytes:
    """Encodes an RGBA image as a PNG.

    Pillow tries every filter on each row, which takes much longer than drawing the image and barely makes it smaller.
    This uses no filters and fast compression instead, and other threads can run while zlib is compressing.
    """
    width, height = image.size
    raw, stride = image.tobytes(), width * 4
    rows = b''.join(b'\0' + raw[i:i + stride] for i in range(0, len(raw), stride))

    def chunk(name: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + name + data + struct.pack('>I', zlib.crc32(name + data))

    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))  # 8 bits per channel, RGBA
        + chunk(b'IDAT', zlib.compress(rows, 1))
        + chunk(b'IEND', b'')
    )


class DiggingState:
    DUG_COLOR: RGB = (88, 50, 15)
    BG_COLOR: RGB = (72, 48, 13, 150)  # Transparent background

    GRID_WIDTH: int = 9
    CELL_WIDTH: int = 40
    IMAGE_WIDTH: int = GRID_WIDTH * CELL_WIDTH
    IMAGE_HEIGHT: int = IMAGE_WIDTH
    GRAIN_WIDTH: int = CELL_WIDTH // 16
    Y_OFFSET: int = IMAGE_HEIGHT // 2 - CELL_WIDTH // 2  # ...of current position

    OVERLAY_WIDTH: int = CELL_WIDTH * 8 // 10
    OVERLAY_PADDING: int = (CELL_WIDTH - OVERLAY_WIDTH) // 2
    BG_OFFSET: int = CELL_WIDTH // 2

    AVATAR_MASK: Image.Image = Image.open('assets/digging/avatar_rounded_mask.png').convert('L').resize(
        (OVERLAY_WIDTH, OVERLAY_WIDTH),
        Image.NEAREST,
    )
    VISIBILITY: int = 2
    VISIBLE_OFFSETS: ClassVar[list[tuple[int, int]]] = [
        (dx, dy)
        for dx, dy in product(range(-VISIBILITY, VISIBILITY + 1), repeat=2)
        if hypot(dx, dy) <= 2  # class variables are not accessible here
    ]
    GEN_IMAGES_PER_DIRT: int = 8

    # Cache for generated images
    coin_image: ClassVar[Image.Image] = Image.open('assets/digging/padded_coin.png').convert('RGBA').resize(
        (OVERLAY_WIDTH, OVERLAY_WIDTH),
        Image.NEAREST,
    )
    backdrops: ClassVar[dict[Biome, Image.Image]] = {}
    image_cache: ClassVar[dict[str, Image.Image]] = {Emojis.coin: coin_image}  # emoji -> Image
    dirt_images: ClassVar[dict[Item, list[Image.Image]]] = {}
    tile_cache: ClassVar[dict[tuple[Item, int, str], Image.Image]] = {}  # dirt, dirt index, emoji -> Image

    def __init__(self, record: UserRecord, biome: Biome = Biomes.backyard) -> None:
        self.record: UserRecord = record
        self.biome: Biome = biome

        self.position: tuple[int, int] = (self.GRID_WIDTH // 2, -1)
        self.target: DiggingTarget = DiggingTarget.down
        self.grid: list[list[Cell | None]] = []
        self.explored: set[tuple[int, int]] = set()
        self.collected: Reward = Reward()

        self.stamina_used: int = 0
        self.surfaced: bool = False  # whether the user has already received (or is receiving) what they collected
        self.railgun_busy: bool = False

        self._is_from_raw: bool = False
        self.__prepared: bool = False

    @property
    def bot(self) -> Bot:
        return self.record.db.bot

    @property
    def backpack_occupied(self) -> int:
        """Returns the number of storage units occupied in the backpack."""
        return sum(quantity * item.volume for item, quantity in self.collected.items.items())

    def can_carry(self, cell: Cell) -> bool:
        """Returns whether the contents of the cell fit into the backpack."""
        return (
            not isinstance(cell, ItemCell)
            or self.backpack_occupied + cell.item.volume <= self.backpack.capacity
        )

    @property
    def stamina(self) -> int:
        return self.digging.stamina

    @property
    def max_stamina(self) -> int:
        return self.digging.max_stamina

    @property
    def can_dig_target(self) -> bool:
        """Whether the user is able to dig the target cell with what they have right now."""
        cell = self.target_cell
        if cell.is_empty or self.stamina <= 0:
            return False
        if isinstance(cell, ItemCell) and cell.item.type is ItemType.ore and self.pickaxe is None:
            return False
        return self.can_carry(cell)

    def use_stamina(self) -> None:
        self.digging.use_stamina()
        self.stamina_used += 1

    @executor_function
    def open_sized(self, fp: BytesIO, size: tuple[int, int]) -> Image.Image:
        """Open an image from a file-like object with a specific size."""
        image = Image.open(fp).convert('RGBA')
        return image.resize(size, Image.NEAREST)

    async def fetch_bytes(self, url: str) -> BytesIO:
        async with self.bot.session.get(url) as response:
            if response.status != 200:
                raise Exception(f'Failed to fetch image from {url}, status: {response.status}')
            return BytesIO(await response.read())

    async def prepare(self) -> None:
        """Prepares the digging session."""
        if self._is_from_raw or self.__prepared:
            return
        self.__prepared = True

        self.inventory: InventoryManager = await self.record.inventory_manager.wait()
        self.pets: PetManager = await self.record.pet_manager.wait()
        self.quests: QuestManager = await self.record.quest_manager.wait()
        self.digging: DiggingManager = await self.record.digging_manager.wait()

        self.backpack: Backpack = self.record.equipped_backpack
        self.shovel: Item[ToolMetadata] | None = next(
            filter(self.inventory.cached.quantity_of, Items.__shovels__), None
        )
        self.pickaxe: Item[ToolMetadata] | None = next(
            filter(self.inventory.cached.quantity_of, Items.__pickaxes__), None
        )

        self.coin_multiplier: float = 1.0
        self.hp_multiplier: float = 1.0

        if hamster := self.pets.get_active_pet(Pets.hamster):
            self.coin_multiplier += 0.02 + hamster.level * 0.002
        if jaguar := self.pets.get_active_pet(Pets.jaguar):
            self.hp_multiplier += 0.05 + jaguar.level * 0.01
        if tiger := self.pets.get_active_pet(Pets.tiger):
            self.hp_multiplier += 0.1 + tiger.level * 0.02

        self.grid: list[list[Cell]] = [self.generate_row(y) for y in self.y_range if y >= 0]
        self.drills: list[DrillRenderManifest] = []

    @property
    def biome_record(self) -> DiggingBiome:
        return self.digging.biomes[self.biome]

    SPAWN_COUNT: ClassVar[dict[int, float]] = {
        0: 4,
        1: 6,
        2: 4,
        3: 2,
        4: 1,
    }

    def get_drill_depth(self, drill_id: int) -> int:
        for (x, y), drill in self.drills:
            if drill.drill_id == drill_id:
                return y + 1

    def generate_row(self, y: int) -> list[Cell]:
        layer = self.biome.get_layer(y)
        base = [ItemCell(layer.dirt, biome=self.biome) for _ in range(self.GRID_WIDTH)]
        if y == 0:
            return base

        # Add some items to the row
        spawns = weighted_choice(self.SPAWN_COUNT)
        positions = random.sample(range(self.GRID_WIDTH), spawns)

        for pos in positions:
            item = weighted_choice(layer.items)
            if item is None:
                multiplier = self.biome.orb_multiplier
                orb_chance = 0.0 if y <= 1 else min(0.8, multiplier * max(0.0, 0.7 - 1 / (y - 1) ** 0.4))
                max_orbs = min(255, max(1, round(multiplier * (1 + y / 100))))

                base[pos] = OrbsCell(random.randint(1, max_orbs)) if random.random() < orb_chance else CoinsCell(
                    round(random.uniform(10 * y, 20 * y) * self.coin_multiplier)
                )
            else:
                base[pos] = ItemCell(item, biome=self.biome)

        return base

    @property
    def current(self) -> Cell:
        return self.grid[self.y][self.x]

    @property
    def target_xy(self) -> tuple[int, int]:
        """GRID coordinates of the target cell."""
        match self.target:
            case DiggingTarget.down:
                return self.x, self.y + 1
            case DiggingTarget.left:
                return self.x - 1, self.y
            case DiggingTarget.right:
                return self.x + 1, self.y

    @property
    def target_cell(self) -> Cell:
        x, y = self.target_xy
        return self.grid[y][x]

    @property
    def x(self) -> int:
        """GRID x coordinate of the current position."""
        return self.position[0]

    @property
    def y(self) -> int:
        """GRID y coordinate of the current position."""
        return self.position[1]

    @property
    def depth(self) -> int:
        """Current deepest depth of the digging session.

        For now, this is just ``y + 1`` since we can't "go up"
        """
        return self.y + 1

    @property
    def y_range(self) -> range:
        """Min and max GRID y values we can actually see within view."""
        # Remember, each cell is CELL_WIDTH pixels tall and the full image is self.IMAGE_HEIGHT pixels tall
        effective_y = max(0, self.y)
        available_above = ceil(self.Y_OFFSET / self.CELL_WIDTH)  # exclude current position
        available_below = ceil((self.IMAGE_HEIGHT - self.Y_OFFSET) / self.CELL_WIDTH)  # include current position
        return range(effective_y - available_above, effective_y + available_below)

    @property
    def greatest_visible_y(self) -> int:
        """The greatest GRID y value we can see."""
        return self.y_range.stop - 1

    @property
    def collected_display(self) -> str:
        return self.get_collected_display(self.collected)

    @staticmethod
    def get_collected_display(reward: Reward) -> str:
        out = '\n'.join(
            f'- **{item.display_name}** x{quantity}'
            for item, quantity in reward.items.items() if quantity > 0
        )
        if reward.orbs:
            out = f'- {Emojis.orb} **{reward.orbs:,}**\n' + out
        if reward.coins:
            out = f'- {Emojis.coin} **{reward.coins:,}**\n' + out

        return out

    @executor_function
    def prepare_backdrop(self) -> None:
        if self.biome in self.backdrops:
            self._backdrop = self.backdrops[self.biome]
            return

        w = self.IMAGE_WIDTH
        backdrop = Image.open(self.biome.backdrop_path).convert('RGBA')
        self.backdrops[self.biome] = backdrop.resize((w, backdrop.height * w // backdrop.width), Image.NEAREST)
        self._backdrop: Image.Image = self.backdrops[self.biome]

    async def fetch_avatar(self, user: AnyUser) -> Image.Image:
        """Fetches the user's avatar. Cached avatars might not exist anymore, so this falls back to the default one."""
        size = self.OVERLAY_WIDTH, self.OVERLAY_WIDTH
        for avatar in (user.display_avatar, user.default_avatar):
            try:
                fp = await self.fetch_bytes(avatar.with_size(64).with_format('png').url)
                return await self.open_sized(fp, size)
            except Exception as exc:
                log.warning(f'Could not fetch avatar of user {user.id}: {exc!r}')

        return Image.new('RGBA', size)

    async def prepare_avatar_asset(self, user: AnyUser) -> None:
        self.avatar_image: Image.Image = await self.fetch_avatar(user)

        self.avatar_image.putalpha(ImageChops.darker(self.avatar_image.getchannel('A'), self.AVATAR_MASK))

    async def prepare_assets(self) -> None:
        for layer in set(self.biome.get_layer(y) for y in (self.y_range.start, self.greatest_visible_y)):
            if layer.dirt not in self.dirt_images:
                tasks = [
                    layer.generate_dirt_sample(self.CELL_WIDTH, self.GRAIN_WIDTH)
                    for _ in range(self.GEN_IMAGES_PER_DIRT)
                ]
                self.dirt_images[layer.dirt] = list(await gather(*tasks))

        emojis = set()
        for row in self.grid[max(0, self.y_range.start):self.y_range.stop]:
            for cell in row:
                if cell.emoji is not None and cell.emoji not in self.image_cache:
                    emojis.add(cell.emoji)

        for _, drill in self.drills:
            emoji = drill.skin.emoji
            if emoji not in self.image_cache:
                emojis.add(emoji)

        if emojis:
            await gather(*map(self._cache_emoji, emojis))

    async def _cache_emoji(self, emoji: str) -> None:
        fp = await self.fetch_bytes(image_url_from_emoji(emoji))
        self.image_cache[emoji] = await self.open_sized(fp, (self.OVERLAY_WIDTH, self.OVERLAY_WIDTH))

    async def prepare_static_assets(self, user: AnyUser) -> None:
        if not hasattr(self, 'avatar_image'):
            await self.prepare_avatar_asset(user)

        await self.prepare_backdrop()
        await self.prepare_assets()

    def grid_to_image_coords(self, x: int, y: int) -> tuple[int, int]:
        """Convert GRID coordinates to pixel coordinates in the image."""
        px = x * self.CELL_WIDTH
        py = (y - self.y_range.start) * self.CELL_WIDTH
        return px, py

    def is_coordinates_visible(self, x: int, y: int) -> bool:
        if y < 2:
            return True

        return any((x + dx, y + dy) in self.explored for dx, dy in self.VISIBLE_OFFSETS)

    def get_tile(self, dirt: Item, dirt_index: int, emoji: str | None) -> Image.Image:
        """Returns the image of an undamaged cell. This is shared, so it must not be modified."""
        if emoji is None:
            return self.dirt_images[dirt][dirt_index]

        key = dirt, dirt_index, emoji
        if key not in self.tile_cache:
            tile = self.dirt_images[dirt][dirt_index].copy()
            overlay = self.image_cache[emoji]
            tile.paste(overlay, (self.OVERLAY_PADDING, self.OVERLAY_PADDING), overlay)
            self.tile_cache[key] = tile
        return self.tile_cache[key]

    @executor_function
    def _generate_image(self, *, active: bool = True, draw_hp: bool = False) -> BytesIO:
        image = Image.new('RGBA', (self.IMAGE_WIDTH, self.IMAGE_HEIGHT), self.BG_COLOR)
        draw = ImageDraw.Draw(image)

        for y in self.y_range:
            if y < 0:
                continue
            for x in range(self.GRID_WIDTH):
                cell = self.grid[y][x]
                px, py = self.grid_to_image_coords(x, y)

                if cell.is_empty:
                    draw.rectangle(
                        (px, py, px + self.CELL_WIDTH, py + self.CELL_WIDTH),
                        fill=self.DUG_COLOR,
                    )
                    continue

                # Not visible (in the future, add visibility upgrade)
                if active and y >= self.y and not self.is_coordinates_visible(x, y):
                    continue

                dirt_index = hash((x, y)) % self.GEN_IMAGES_PER_DIRT
                tile = self.get_tile(self.biome.get_layer(y).dirt, dirt_index, cell.emoji)

                if draw_hp and isinstance(cell, ItemCell):
                    alpha = int(255 * max(0.0, cell.hp / cell.max_hp + 0.2))
                    if alpha <= 255:
                        tile = tile.copy()
                        tile.putalpha(alpha)
                image.paste(tile, (px, py))

        # Draw the background ONLY if there is space up top
        true_origin = self.Y_OFFSET - max(0, self.y) * self.CELL_WIDTH
        if true_origin > -self.BG_OFFSET:
            image.paste(self._backdrop, (0, true_origin - self._backdrop.height + self.BG_OFFSET), self._backdrop)

        # Draw avatar
        ax, ay = self.grid_to_image_coords(self.x, self.y)
        image.paste(
            self.avatar_image,
            (ax + self.OVERLAY_PADDING, ay + self.OVERLAY_PADDING),
            self.avatar_image,
        )

        # Draw drills
        for (dx, dy), drill in self.drills:
            if dy not in self.y_range:
                continue

            px, py = self.grid_to_image_coords(dx, dy)
            drill_image = self.image_cache[drill.skin.emoji]
            if drill.battery_minutes_remaining < 0.1:
                drill_image = drill_image.convert('LA').convert('RGBA')
                drill_image.putalpha(drill_image.getchannel('A').point(lambda a: a // 2))
            image.paste(
                drill_image,
                (px + self.OVERLAY_PADDING, py + self.OVERLAY_PADDING),
                drill_image,
            )

        # Draw box around target
        tx, ty = self.grid_to_image_coords(*self.target_xy)
        draw.rectangle(
            (tx, ty, tx + self.CELL_WIDTH, ty + self.CELL_WIDTH),
            outline=(255, 0, 0),  # Red outline for target?
            width=2,
        )

        return BytesIO(encode_png(image))

    async def generate_image(self, *, active: bool = True, draw_hp: bool = False) -> File:
        """Generates the digging session image."""
        await self.prepare_assets()
        return File(await self._generate_image(active=active, draw_hp=draw_hp), filename='digging.png')

    # We can either simply "dig/mine" left/right targets, or OPTIONALLY move into the space after we have dug it.
    # However, after digging/mining a down target, we MUST move into that space (we "fall").

    def cleanup_explored(self) -> None:
        self.explored = {(x, y) for x, y in self.explored if y >= self.y_range.start}

    def collect(self, x: int, y: int) -> Reward:
        cell = self.grid[y][x]
        self.grid[y][x] = EmptyCell()

        reward = cell.to_reward()
        self.collected += reward
        self.explored.add((x, y))
        return reward

    def collect_target(self) -> Reward:
        x, y = self.target_xy
        if y < 0 or x < 0 or x >= self.GRID_WIDTH:
            return None

        return self.collect(x, y)

    def move(self) -> Reward:
        """Moves into the target cell. Typically called after the target has successfully been "dug"."""
        x, y = self.target_xy
        out = self.collect_target() if y >= 0 else Reward()

        if self.target is DiggingTarget.down:
            self.grid.append(self.generate_row(len(self.grid)))

        self.position = self.target_xy
        self.normalize()
        return out

    def normalize(self) -> None:
        target = self.target
        self.target = DiggingTarget.down
        while self.target_cell.is_empty:
            self.move()
        # if we are digging with a drill, normalize it too
        for manifest in self.drills:
            if manifest.x == self.x:
                while manifest.y <= self.y and self.grid[manifest.y + 1][manifest.x].is_empty:
                    manifest.y += 1
        self.target = target
        self._reset_target_at_edge()

    def _reset_target_at_edge(self) -> None:
        """Targets the cell below if the current target is outside of the grid."""
        x, _ = self.target_xy
        if not 0 <= x < self.GRID_WIDTH:
            self.target = DiggingTarget.down

    def cascading_dig(self, total_hp: int) -> tuple[int, Reward]:
        # keep digging down and collecting until total_hp is 0.
        remaining = total_hp
        added = Reward()
        self.target = DiggingTarget.down

        while remaining > 0:
            cell = self.target_cell
            if remaining >= cell.hp:
                if not self.can_carry(cell):
                    break
                remaining -= self.target_cell.hp
                added += self.move()
            else:
                self.target_cell.hp -= remaining
                remaining = 0

        hp = total_hp - remaining
        if quest := self.quests.get_active_quest(QuestTemplates.dig_hp):
            self.bot.loop.create_task(quest.add_progress(int(hp)))

        return hp, added

    async def apply_drills(self, conn=None, /) -> tuple[int, Reward]:
        """Applies the work which drills have done since the last update."""
        total_hp = 0
        added = Reward()
        old_position = self.position
        old_target = self.target

        # Our position is temporarily changed here, so nothing in here can be awaited.
        # Otherwise, someone could dig with the position of their drill.
        worked = []
        for manifest in self.drills:
            drill = manifest.drill
            if not (missed_hp := drill.take_missed_hp()):
                continue

            self.position = manifest.position
            hp_dealt, reward = self.cascading_dig(missed_hp)
            manifest.x, manifest.y = self.position
            total_hp += hp_dealt
            added += reward

            # +1 XP per 3 HP dealt (base)
            # +1 XP per 500 coins
            # +3 XP per orb
            # +5 XP per normal item, +15 XP per legendary item, +30 XP per mythic item (non-dirt only)
            xp = int(hp_dealt) // 3 + reward.coins // 500 + reward.orbs * 3
            for item, quantity in reward.items.items():
                if item.type is ItemType.dirt:
                    continue
                if item.rarity is ItemRarity.legendary:
                    xp += quantity * 15
                elif item.rarity is ItemRarity.mythic:
                    xp += quantity * 30
                else:
                    xp += quantity * 5

            drill.total_exp += xp
            worked.append(drill)

        self.position = old_position
        self.target = old_target
        if worked:
            self.cleanup_explored()
            self.normalize()

        for drill in worked:
            await drill.save_progress(connection=conn)
        return total_hp, added

    async def recall_drills(self, conn=None, /) -> None:
        """Removes all drills from this session and starts recharging them."""
        for manifest in list(self.drills):
            await manifest.drill.recharge(connection=conn)

    async def start_update_loop(self, monitor: DiggingSession) -> None:
        while not monitor.is_finished():
            await sleep(5)
            if self.surfaced:
                continue
            try:
                async with self.record.db.acquire() as conn:
                    await self.apply_drills(conn)
                    await self.biome_record.save(connection=conn)
            except Exception:  # Any error would otherwise stop all future updates
                log.exception('Failed to update digging session of user %s', self.record.user_id)

    def surrounding_dig(self, base_hp: int, *, radius: int = 2) -> tuple[int, Reward]:
        """Deals damage to all cells within the radius, collecting coins and items if possible.

        Note that `base_hp` damage is dealt to cells that are neighboring the target cell (distance 1), then
        HP dealt is multiplied by (1 / R^2) for cells that are further away, where R is the distance from the current
        position.
        """
        total_hp = 0
        added = Reward()

        for y in range(self.y - radius, self.y + radius + 1):
            if y < 0 or y >= len(self.grid):
                continue
            for x in range(self.x - radius, self.x + radius + 1):
                if x < 0 or x >= self.GRID_WIDTH:
                    continue

                distance = (x - self.x) ** 2 + (y - self.y) ** 2
                if distance == 0 or distance > radius ** 2:
                    continue

                cell = self.grid[y][x]
                if cell.is_empty or not self.can_carry(cell):
                    continue

                damage = base_hp / distance
                total_hp += min(cell.hp, damage)
                cell.hp -= damage
                if cell.hp <= 0:
                    added += self.collect(x, y)

        # Normalize
        self.target = DiggingTarget.down
        while self.target_cell.is_empty:
            self.move()

        if quest := self.quests.get_active_quest(QuestTemplates.dig_hp):
            self.bot.loop.create_task(quest.add_progress(int(total_hp)))

        return total_hp, added

    async def place_drill(self, drill: DiggingDrillRecord, *, position: tuple[int, int] | None = None) -> bool:
        """Places a drill in this session. Returns ``False`` if the session has already ended."""
        assert drill.battery_minutes_remaining > 0
        if self.surfaced:
            return False

        async with self.record.db.acquire() as conn:
            await drill.place(self.biome, connection=conn)
            if self.surfaced:  # The session ended in the meantime, so nothing else will ever recall this drill
                await drill.recharge(connection=conn)
                return False

            position = self.position if position is None else position
            self.drills.append(DrillRenderManifest(*position, drill))
            await self.biome_record.save(connection=conn)
        return True

    def _flatten_coordinate(self, x: int, y: int) -> int:
        return y * self.GRID_WIDTH + x

    @staticmethod
    def parse_collected(raw: bytes) -> Reward:
        # (coins as u32) ++ (orbs as u16) ++ (length of items as u8) ++ [ (length of key as u8) ++ (key) ++ (quantity as u16) ... ]
        coins = int.from_bytes(raw[:4], 'big')
        orbs = int.from_bytes(raw[4:6], 'big')
        items_length = raw[6]

        items = defaultdict(int)
        offset = 7
        for _ in range(items_length):
            key_length = raw[offset]
            key = raw[offset + 1:offset + 1 + key_length].decode('ascii')
            quantity = int.from_bytes(raw[offset + 1 + key_length:offset + 3 + key_length], 'big')
            items[get_by_key(Items, SAVE_SHORTHANDS_V2K.get(key, key))] += quantity
            offset += 3 + key_length

        return Reward(coins=coins, orbs=orbs, items=items)

    @classmethod
    def from_raw(cls, record: UserRecord, biome: Biome = Biomes.backyard, *, data: RawDiggingState) -> Self:
        self = cls(record, biome=biome)
        self._is_from_raw = True

        self.inventory = self.record.inventory_manager
        self.pets = self.record.pet_manager
        self.quests = self.record.quest_manager
        self.digging = self.record.digging_manager

        width = data.grid_width
        self.position = data.position % width, data.position // width
        self.target = DiggingTarget(data.target)
        self.collected = cls.parse_collected(data.collected)

        raw = b64decode(data.explored)
        explored = (int.from_bytes(raw[i:i + 2], 'big') for i in range(0, len(raw), 2))
        self.explored |= {(coord % width, coord // width) for coord in explored}
        self.stamina_used = data.stamina_used
        self.backpack = get_by_key(Backpacks, data.backpack)
        self.shovel = get_by_key(Items, data.shovel) if data.shovel else None
        self.pickaxe = get_by_key(Items, data.pickaxe) if data.pickaxe else None
        self.coin_multiplier = data.coin_multiplier
        self.hp_multiplier = data.hp_multiplier
        self.grid = decode_grid(biome, data.grid, width=width)

        cached_drills = self.digging.drills.cached
        self.drills = [
            DrillRenderManifest(coord % width, coord // width, cached_drills[drill_id])
            for coord, drill_id in data.drills
            if drill_id in cached_drills and cached_drills[drill_id].is_drilling_in(biome)
        ]
        self._reset_target_at_edge()
        return self

    @classmethod
    def _serialize_row(cls, row: list[Cell]) -> bytes:
        entropy = [(i, cell) for i, cell in enumerate(row) if not cell.is_untouched_dirt]
        if not entropy:
            return _GridParser.OP_DIRT_FULL_ROW.to_bytes()
        elif len(entropy) == 1:
            idx, cell = entropy[0]
            if cell.is_empty:
                return _GridParser.OP_DIRT_FULL_ROW_MINUS_EMPTY.to_bytes() + idx.to_bytes()
            return _GridParser.OP_DIRT_FULL_ROW_MINUS_CELL.to_bytes() + idx.to_bytes() + cell.to_bytes()
        elif len(entropy) == 2:
            first_idx, first_cell = entropy[0]
            second_idx, second_cell = entropy[1]
            if second_cell.is_empty:
                first_idx, second_idx = second_idx, first_idx
                first_cell, second_cell = second_cell, first_cell

            if first_cell.is_empty:
                return (
                    _GridParser.OP_DIRT_FULL_ROW_MINUS_EMPTY_AND_CELL.to_bytes()
                    + first_idx.to_bytes() + second_idx.to_bytes() + second_cell.to_bytes()
                )
        elif len(entropy) == 3:
            try:
                pop_idx, empty_idx = next((i, idx) for i, (idx, cell) in enumerate(entropy) if cell.is_empty)
            except StopIteration:
                pass
            else:
                entropy.pop(pop_idx)
                (first_idx, first_cell), (second_idx, second_cell) = entropy
                return (
                    _GridParser.OP_DIRT_FULL_ROW_MINUS_EMPTY_AND_TWO_CELLS.to_bytes()
                    + empty_idx.to_bytes() + first_idx.to_bytes() + second_idx.to_bytes()
                    + first_cell.to_bytes() + second_cell.to_bytes()
                )

        return b''.join(cell.to_bytes() for cell in row)

    def serialize_grid(self, *, lossy: bool = False) -> bytes:
        if not lossy:
            return b''.join(map(self._serialize_row, self.grid))

        # only serialize first few visible rows + everything starting from what is currently visible (or being drilled)
        surface_bottom = ceil((self.IMAGE_HEIGHT - self.Y_OFFSET) / self.CELL_WIDTH)
        surface_rows = self.grid[:surface_bottom]
        start = min([self.y_range.start, *(manifest.y for manifest in self.drills)])
        remaining_rows = self.grid[max(0, start):]

        missing = start - surface_bottom
        if missing <= 2:  # not worth it
            return self.serialize_grid(lossy=False)
        lossy_rows = b''
        while missing > 0:
            batch = min(missing, 255)
            lossy_rows += _GridParser.OP_LOSSY_ROWS.to_bytes() + batch.to_bytes()
            missing -= batch

        return (
            b''.join(map(self._serialize_row, surface_rows))
            + lossy_rows
            + b''.join(map(self._serialize_row, remaining_rows))
        )

    def serialize(self, *, lossy_grid: bool = False) -> RawDiggingState:
        self.cleanup_explored()
        explored = b''.join(
            self._flatten_coordinate(x, y).to_bytes(2, 'big')
            for x, y in self.explored
        )

        collected_items = [
            (SAVE_SHORTHANDS_K2V.get(k, k).encode(), v) for k, v in self.collected.items_by_key.items() if v
        ]
        collected = (
            self.collected.coins.to_bytes(4, 'big')
            + self.collected.orbs.to_bytes(2, 'big')
            + len(collected_items).to_bytes()
            + b''.join(
                len(key).to_bytes() + key + quantity.to_bytes(2, 'big')
                for key, quantity in collected_items
            )
        )
        return RawDiggingState(
            position=self._flatten_coordinate(*self.position),
            target=self.target.value,  # type: ignore
            collected=collected,
            explored=b64encode(explored).decode('ascii'),
            grid=self.serialize_grid(lossy=lossy_grid),
            grid_width=self.GRID_WIDTH,
            stamina_used=self.stamina_used,
            backpack=self.backpack.key,
            shovel=self.shovel.key if self.shovel else None,
            pickaxe=self.pickaxe.key if self.pickaxe else None,
            drills=[(self._flatten_coordinate(*coord), drill.drill_id) for coord, drill in self.drills],
            coin_multiplier=self.coin_multiplier,
            hp_multiplier=self.hp_multiplier,
        )

    def capture_grid(self) -> str:
        """Return the following bytes gzipped and base64-encoded:

        (flattened position as i24) ++ (grid width as u8) ++ (serialized grid)
        """
        serialized = zlib.compress(
            self._flatten_coordinate(*self.position).to_bytes(3, 'big', signed=True)
            + self.GRID_WIDTH.to_bytes()
            + self.serialize_grid(lossy=False)
        )
        return urlsafe_b64encode(serialized).decode('ascii')

    async def session(self, ctx: Context) -> DiggingSession:
        """Creates a new digging session with the current state."""
        session = DiggingSession(ctx, self)
        await session.prepare()
        return session


class RawDiggingState(NamedTuple):
    position: int  # flattened
    target: Literal[0, 1, 2]
    collected: bytes  # (coins as u32) ++ (orbs as u16) ++ (length of items as u8) ++ [ (length of key as u8) ++ (key) ++ (quantity as u16) ... ]
    explored: str  # b64-encoded sequence of flattened coordinates as u16's
    grid: bytes
    grid_width: int

    stamina_used: int
    backpack: str
    shovel: str | None
    pickaxe: str | None
    drills: list[tuple[int, int]]  # (flattened coordinate, drill_id)
    coin_multiplier: float
    hp_multiplier: float

    @classmethod
    def from_bytes(cls, raw: bytes | bytearray, *, decompress: bool = True) -> Self:
        if decompress:
            raw = zlib.decompress(raw)
        values = ormsgpack.unpackb(raw)
        if len(values) == 14:  # Legacy format, where stamina and max stamina were stored per session
            values[6:8] = [0]
        return cls(*values)

    def to_bytes(self, *, compress: bool = True) -> bytes:
        out = ormsgpack.packb(list(self))
        if compress:
            return zlib.compress(out)
        return out

    def upgrade(self, record: UserRecord, *, biome: Biome) -> DiggingState:
        return DiggingState.from_raw(record, biome=biome, data=self)
