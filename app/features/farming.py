from __future__ import annotations

from asyncio import gather
from datetime import datetime, timedelta
from functools import cache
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
    """Draws a section of a farm. Everything which doesn't depend on the farm itself is only loaded once."""

    CELL: Final[ClassVar[int]] = 80
    GAP: Final[ClassVar[int]] = 4
    LEFT: Final[ClassVar[int]] = 46
    TOP: Final[ClassVar[int]] = 40
    PADDING: Final[ClassVar[int]] = 10

    BACKGROUND: Final[ClassVar[tuple[int, int, int]]] = (62, 84, 31)
    LABEL_COLOR: Final[ClassVar[tuple[int, int, int]]] = (238, 243, 205)
    BAR_BACKGROUND: Final[ClassVar[tuple[int, int, int]]] = (92, 58, 28)
    BAR_COLOR: Final[ClassVar[tuple[int, int, int]]] = (139, 207, 72)

    crop_images: ClassVar[dict[str, Image.Image]] = {}  # emoji -> image

    @staticmethod
    @cache
    def tile(name: str) -> Image.Image:
        return Image.open(f'assets/farming/{name}.png').convert('RGBA')

    @staticmethod
    @cache
    def font(size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.load_default(size)

    @classmethod
    @cache
    def sized_crop(cls, emoji: str, size: int) -> Image.Image:
        return cls.crop_images[emoji].resize((size, size), Image.LANCZOS)

    @classmethod
    async def prepare(cls, ctx: Context, emojis: set[str]) -> None:
        async def load(emoji: str) -> None:
            async with ctx.bot.session.get(image_url_from_emoji(emoji)) as response:
                response.raise_for_status()
                data = await response.read()
            cls.crop_images[emoji] = Image.open(BytesIO(data)).convert('RGBA')

        await gather(*map(load, emojis - cls.crop_images.keys()))

    @classmethod
    @executor_function
    def render(cls, left: int, top: int, cells: dict[tuple[int, int], tuple[str | None, float]]) -> BytesIO:
        """Renders all cells from the given corner.

        ``cells`` maps all land which is owned to the emoji of its crop and how much of it has grown, from 0 to 1.
        """
        step = cls.CELL + cls.GAP
        size = VIEW_SIZE * step - cls.GAP + cls.PADDING
        image = Image.new('RGB', (cls.LEFT + size, cls.TOP + size), cls.BACKGROUND)
        draw = ImageDraw.Draw(image)
        label = dict(font=cls.font(26), fill=cls.LABEL_COLOR, stroke_width=1, stroke_fill=cls.LABEL_COLOR, anchor='mm')

        for i in range(VIEW_SIZE):
            center = i * step + cls.CELL // 2
            draw.text((cls.LEFT + center, cls.TOP // 2), CropInfo.get_letters(left + i), **label)
            draw.text((cls.LEFT // 2, cls.TOP + center), str(top + i + 1), **label)

        for row in range(VIEW_SIZE):
            for column in range(VIEW_SIZE):
                x, y = left + column, top + row
                position = cls.LEFT + column * step, cls.TOP + row * step
                if (x, y) in cells:
                    cls._draw_land(image, draw, position, *cells[x, y])
                elif any(neighbor in cells for neighbor in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1))):
                    cls._draw_buyable(image, draw, position, get_land_buy_price(x, y))
                else:
                    cls._paste(image, cls.tile('locked'), position)

        buffer = BytesIO()
        image.save(buffer, 'PNG', compress_level=3)
        buffer.seek(0)
        return buffer

    @staticmethod
    def _paste(image: Image.Image, overlay: Image.Image, position: tuple[int, int]) -> None:
        image.paste(overlay, position, overlay)

    @classmethod
    def _draw_buyable(
        cls, image: Image.Image, draw: ImageDraw.ImageDraw, position: tuple[int, int], price: int,
    ) -> None:
        cls._paste(image, cls.tile('buyable'), position)
        draw.text(
            (position[0] + cls.CELL // 2, position[1] + cls.CELL // 2), _shorten_price(price),
            font=cls.font(20), fill=(255, 255, 255), stroke_width=3, stroke_fill=(70, 88, 25), anchor='mm',
        )

    @classmethod
    def _draw_land(
        cls,
        image: Image.Image,
        draw: ImageDraw.ImageDraw,
        position: tuple[int, int],
        emoji: str | None,
        progress: float,
    ) -> None:
        cls._paste(image, cls.tile('soil'), position)
        if emoji is None:
            return

        px, py = position
        if progress >= 1:
            cls._paste(image, cls.tile('ready'), position)
            size = 58
            cls._paste(image, cls.sized_crop(emoji, size), (px + (cls.CELL - size) // 2, py + (cls.CELL - size) // 2))
            return

        # Crops become bigger as they grow, in steps so that only a few sizes have to be cached
        size = 28 + 5 * int(progress * 6)
        cls._paste(image, cls.sized_crop(emoji, size), (px + (cls.CELL - size) // 2, py + 60 - size))

        x1, x2, y1, y2 = px + 12, px + cls.CELL - 13, py + 63, py + 70
        draw.rounded_rectangle((x1, y1, x2, y2), radius=3, fill=cls.BAR_BACKGROUND)
        if (end := x1 + round((x2 - x1) * progress)) >= x1 + 6:
            draw.rounded_rectangle((x1, y1, end, y2), radius=3, fill=cls.BAR_COLOR)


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

    def _ready_at(self, info: CropInfo) -> datetime:
        return info.last_harvest + timedelta(seconds=self.manager.get_harvest_time(info.crop))

    async def update(self) -> discord.File:
        """Updates all components. Returns the image, which has to be sent along with them."""
        now = discord.utils.utcnow()
        cells: dict[tuple[int, int], tuple[str | None, float]] = {}
        upcoming: list[datetime] = []
        ready = 0

        for position, info in self.manager.cached.items():
            if info.crop is None:
                cells[position] = None, 0
                continue

            ready_at = self._ready_at(info)
            if ready_at <= now:
                ready += 1
                progress = 1
            else:
                upcoming.append(ready_at)
                total = (ready_at - info.last_harvest).total_seconds()
                progress = min(0.99, max(0, (now - info.last_harvest).total_seconds() / total))
            cells[position] = info.crop.emoji, progress

        await FarmRenderer.prepare(self.ctx, {
            emoji for (x, y), (emoji, _) in cells.items()
            if emoji and 0 <= x - self.left < VIEW_SIZE and 0 <= y - self.top < VIEW_SIZE
        })
        file = discord.File(await FarmRenderer.render(self.left, self.top, cells), filename='farm.png')

        empty = len(cells) - ready - len(upcoming)
        status = f'**{ready:,}** ready \u2022 **{len(upcoming):,}** growing \u2022 **{empty:,}** empty'
        if upcoming:
            status += f'\n-# Next crop is ready {format_dt(min(upcoming), "R")}'
        self._build(status)
        return file

    def _build(self, status: str) -> None:
        self.clear_items()
        container: ui.Container[Any] = ui.Container(accent_colour=Colors.primary)
        container.add_item(ui.Section(
            f'### {discord.utils.escape_markdown(self.ctx.author.display_name)}\'s Farm\n{status}',
            accessory=FarmRefreshButton(),
        ))
        container.add_item(ui.MediaGallery(discord.MediaGalleryItem('attachment://farm.png')))
        container.add_item(ui.ActionRow(
            FarmMoveButton(self, '\u2b05', -1, 0),
            FarmMoveButton(self, '\u2b06', 0, -1),
            FarmMoveButton(self, '\u2b07', 0, 1),
            FarmMoveButton(self, '\u27a1', 1, 0),
        ))
        container.add_item(ui.ActionRow(StaticCommandButton(
            label='Harvest All',
            style=discord.ButtonStyle.success,
            emoji='\U0001f33e',
            command=self.ctx.bot.get_command('harvest'),
        )))
        buy_mention = self.ctx.bot.tree.get_app_command('farm buy').mention
        container.add_item(ui.TextDisplay(f'-# Buy the land with a price on it using {buy_mention}.'))
        self.add_item(container)

    async def refresh(self, interaction: TypedInteraction) -> None:
        file = await self.update()
        await interaction.response.edit_message(view=self, attachments=[file])
