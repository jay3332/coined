from __future__ import annotations

from asyncio import gather
from functools import cache, lru_cache
from io import BytesIO
from typing import Any, ClassVar, Final, TYPE_CHECKING

import discord
from discord import ui
from discord.utils import format_dt
from PIL import Image, ImageDraw, ImageFont

from app.database import CropInfo
from app.util.common import executor_function, image_url_from_emoji
from app.util.views import StaticCommandButton, UserLayoutView
from config import Colors, Emojis

if TYPE_CHECKING:
    from app.core import Context
    from app.database import CropManager, UserRecord
    from app.util.types import TypedInteraction

FARM_SIZE: Final[int] = 64  # cells in each direction
VIEW_SIZE: Final[int] = 8


def get_land_buy_price(x: int, y: int) -> int:
    return round(25 * 1.225 ** max(x, y)) * 100


def _shorten_price(price: int) -> str:
    for size, suffix in ((1_000_000_000, 'B'), (1_000_000, 'M'), (1_000, 'K')):
        if price >= size:
            value = price / size
            return f'{value:.1f}'.removesuffix('.0') + suffix if value < 100 else f'{value:.0f}{suffix}'
    return str(price)


class FarmRenderer:
    """Draws a section of a farm.

    Every possible look of a cell is only drawn once and reused by all farms, so that rendering is nothing but copying
    opaque tiles. JPEG is used because encoding a PNG would take several times longer than everything else combined.
    """

    CELL: Final[ClassVar[int]] = 56
    STEP: Final[ClassVar[int]] = CELL + 3
    LEFT: Final[ClassVar[int]] = 34
    TOP: Final[ClassVar[int]] = 30
    WIDTH: Final[ClassVar[int]] = LEFT + VIEW_SIZE * STEP + 5
    HEIGHT: Final[ClassVar[int]] = TOP + VIEW_SIZE * STEP + 5

    BAR_START: Final[ClassVar[int]] = 8
    BAR_WIDTH: Final[ClassVar[int]] = CELL - 2 * BAR_START

    BACKGROUND: Final[ClassVar[tuple[int, int, int]]] = (62, 84, 31)
    LABEL_COLOR: Final[ClassVar[tuple[int, int, int]]] = (238, 243, 205)
    BAR_BACKGROUND: Final[ClassVar[tuple[int, int, int]]] = (92, 58, 28)
    BAR_COLOR: Final[ClassVar[tuple[int, int, int]]] = (139, 207, 72)

    crop_images: ClassVar[dict[str, Image.Image]] = {}  # emoji -> image

    @classmethod
    async def prepare(cls, ctx: Context, emojis: set[str]) -> None:
        async def load(emoji: str) -> None:
            async with ctx.bot.session.get(image_url_from_emoji(emoji)) as response:
                response.raise_for_status()
                data = await response.read()
            cls.crop_images[emoji] = Image.open(BytesIO(data)).convert('RGBA')

        if missing := emojis - cls.crop_images.keys():
            await gather(*map(load, missing))

    @staticmethod
    @cache
    def _font(size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.load_default(size)

    @classmethod
    @lru_cache(maxsize=8)  # most farms only have land in the first few sections
    def _base(cls, left: int, top: int) -> Image.Image:
        """The labels and locked land of a section. This is shared, so it must not be modified."""
        image = Image.new('RGB', (cls.WIDTH, cls.HEIGHT), cls.BACKGROUND)
        draw = ImageDraw.Draw(image)
        label = dict(
            font=cls._font(19), fill=cls.LABEL_COLOR, stroke_width=0.5, stroke_fill=cls.LABEL_COLOR, anchor='mm',
        )
        locked = cls._land('locked')

        for i in range(VIEW_SIZE):
            center = i * cls.STEP + cls.CELL // 2
            draw.text((cls.LEFT + center, cls.TOP // 2), CropInfo.get_letters(left + i), **label)
            draw.text((cls.LEFT // 2, cls.TOP + center), str(top + i + 1), **label)
            for j in range(VIEW_SIZE):
                image.paste(locked, (cls.LEFT + i * cls.STEP, cls.TOP + j * cls.STEP))
        return image

    @classmethod
    @cache
    def _land(cls, name: str) -> Image.Image:
        tile = Image.new('RGB', (cls.CELL, cls.CELL), cls.BACKGROUND)
        overlay = Image.open(f'assets/farming/{name}.png').convert('RGBA')
        tile.paste(overlay, (0, 0), overlay)
        return tile

    @classmethod
    @cache
    def _buyable(cls, price: int) -> Image.Image:
        tile = cls._land('buyable').copy()
        ImageDraw.Draw(tile).text(
            (cls.CELL // 2, cls.CELL // 2), _shorten_price(price),
            font=cls._font(15), fill=(255, 255, 255), stroke_width=2, stroke_fill=(70, 88, 25), anchor='mm',
        )
        return tile

    @classmethod
    @cache
    def _crop(cls, emoji: str, bar: int) -> Image.Image:
        """Draws a crop which has grown by the given number of pixels of its progress bar."""
        tile = cls._land('soil').copy()
        if bar >= cls.BAR_WIDTH:
            overlay = Image.open('assets/farming/ready.png').convert('RGBA')
            tile.paste(overlay, (0, 0), overlay)
            size = 42
            y = (cls.CELL - size) // 2
        else:
            size = 20 + 16 * bar // cls.BAR_WIDTH
            y = 42 - size

            draw = ImageDraw.Draw(tile)
            x = cls.BAR_START
            draw.rounded_rectangle((x, 44, x + cls.BAR_WIDTH - 1, 49), radius=2, fill=cls.BAR_BACKGROUND)
            if bar >= 4:
                draw.rounded_rectangle((x, 44, x + bar - 1, 49), radius=2, fill=cls.BAR_COLOR)

        crop = cls.crop_images[emoji].resize((size, size), Image.LANCZOS)
        tile.paste(crop, ((cls.CELL - size) // 2, y), crop)
        return tile

    @classmethod
    def _compose(cls, left: int, top: int, cells: dict[tuple[int, int], tuple[str | None, float]]) -> Image.Image:
        image = cls._base(left, top).copy()
        for y in range(top, top + VIEW_SIZE):
            for x in range(left, left + VIEW_SIZE):
                if cell := cells.get((x, y)):
                    emoji, progress = cell
                    tile = cls._crop(emoji, int(progress * cls.BAR_WIDTH)) if emoji else cls._land('soil')
                elif (x - 1, y) in cells or (x + 1, y) in cells or (x, y - 1) in cells or (x, y + 1) in cells:
                    tile = cls._buyable(get_land_buy_price(x, y))
                else:
                    continue
                image.paste(tile, (cls.LEFT + (x - left) * cls.STEP, cls.TOP + (y - top) * cls.STEP))
        return image

    @classmethod
    @executor_function
    def render(cls, left: int, top: int, cells: dict[tuple[int, int], tuple[str | None, float]]) -> BytesIO:
        """Renders all cells from the given corner.

        ``cells`` maps all land which is owned to the emoji of its crop and how much of it has grown, from 0 to 1.
        """
        buffer = BytesIO()
        cls._compose(left, top, cells).save(buffer, 'JPEG', quality=92, subsampling=0)
        buffer.seek(0)
        return buffer


class FarmMoveButton(ui.Button['FarmView']):
    def __init__(self, view: FarmView, emoji: str, dx: int, dy: int) -> None:
        self.target: tuple[int, int] = view.left + dx * VIEW_SIZE, view.top + dy * VIEW_SIZE
        super().__init__(
            emoji=emoji,
            style=discord.ButtonStyle.primary,
            disabled=not all(0 <= value <= FARM_SIZE - VIEW_SIZE for value in self.target),
        )

    async def callback(self, interaction: TypedInteraction) -> None:
        view = self.view
        view.left, view.top = self.target
        await view.refresh(interaction)


class FarmPlaceholderButton(ui.Button['FarmView']):
    """Does nothing, but puts the button for moving up right above the one for moving down."""

    def __init__(self) -> None:
        super().__init__(label='\u200b', style=discord.ButtonStyle.secondary, disabled=True)


class FarmRefreshButton(ui.Button['FarmView']):
    def __init__(self) -> None:
        super().__init__(emoji=Emojis.refresh, style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: TypedInteraction) -> None:
        await self.view.refresh(interaction)


class FarmView(UserLayoutView):
    def __init__(self, ctx: Context, record: UserRecord) -> None:
        super().__init__(ctx.author, timeout=600)
        self.ctx: Context = ctx
        self.record: UserRecord = record
        self.left: int = 0
        self.top: int = 0

    @property
    def manager(self) -> CropManager:
        return self.record.crop_manager

    async def update(self) -> discord.File:
        """Updates all components. Returns the image, which has to be sent along with them."""
        now = discord.utils.utcnow()
        cells: dict[tuple[int, int], tuple[str | None, float]] = {}
        harvest_times: dict[str, float] = {}  # these depend on pets, which makes them slow to calculate for every cell
        ready = 0

        for position, info in self.manager.cached.items():
            if (crop := info.crop) is None:
                cells[position] = None, 0
                continue

            if (duration := harvest_times.get(crop.key)) is None:
                duration = harvest_times[crop.key] = self.manager.get_harvest_time(crop)
            progress = (now - info.last_harvest).total_seconds() / duration
            ready += progress >= 1
            cells[position] = crop.emoji, max(0, min(1, progress))

        await FarmRenderer.prepare(self.ctx, {
            cell[0]
            for x in range(self.left, self.left + VIEW_SIZE)
            for y in range(self.top, self.top + VIEW_SIZE)
            if (cell := cells.get((x, y))) and cell[0]
        })
        file = discord.File(await FarmRenderer.render(self.left, self.top, cells), filename='farm.jpg')
        self._build(ready)
        return file

    def _build(self, ready: int) -> None:
        self.clear_items()
        container: ui.Container[Any] = ui.Container(accent_colour=Colors.primary)
        container.add_item(ui.Section(
            f'### {discord.utils.escape_markdown(self.ctx.author.display_name)}\'s Farm',
            accessory=FarmRefreshButton(),
        ))
        container.add_item(ui.MediaGallery(discord.MediaGalleryItem('attachment://farm.jpg')))
        container.add_item(ui.ActionRow(
            FarmPlaceholderButton(),
            FarmMoveButton(self, '\u2b06', 0, -1),
            FarmPlaceholderButton(),
        ))
        container.add_item(ui.ActionRow(
            FarmMoveButton(self, '\u2b05', -1, 0),
            FarmMoveButton(self, '\u2b07', 0, 1),
            FarmMoveButton(self, '\u27a1', 1, 0),
        ))
        container.add_item(ui.ActionRow(StaticCommandButton(
            label=f'Harvest All ({ready:,} {"crop" if ready == 1 else "crops"} ready)',
            style=discord.ButtonStyle.success,
            emoji='\U0001f33e',
            command=self.ctx.bot.get_command('harvest'),
        )))
        buy_mention = self.ctx.bot.tree.get_app_command('farm buy').mention
        container.add_item(ui.TextDisplay(f'-# Use {buy_mention} to buy a patch of land.'))
        self.add_item(container)

    async def refresh(self, interaction: TypedInteraction) -> None:
        file = await self.update()
        await interaction.response.edit_message(view=self, attachments=[file])
