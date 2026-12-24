from __future__ import annotations

import asyncio
import random
from asyncio import sleep
from datetime import timedelta
from math import cos, degrees, pi, sin
from io import BytesIO
from logging import getLogger
from typing import Any, ClassVar, TypeVar, TYPE_CHECKING

import discord
from PIL import Image
from aiohttp import ClientSession
from discord import ui
from discord.utils import format_dt, utcnow

from app.data.items import Item, Items, Reward
from app.util.common import executor_function, image_url_from_emoji, weighted_choice
from app.util.types import TypedInteraction
from app.util.views import UserLayoutView
from config import Emojis

if TYPE_CHECKING:
    from app.core import Context
    from app.database import UserRecord

    T = TypeVar('T')

log = getLogger(__name__)

WHEEL_RESET_INTERVAL: timedelta = timedelta(hours=6)
COIN_REWARDS: dict[int, int] = {
    500: 80,
    1000: 80,
    5000: 80,
    10000: 40,
    15000: 20,
    20000: 10,
    50000: 4,
    100000: 2,
}
ORB_REWARDS: dict[int, int] = {
    2: 60,
    3: 70,
    4: 60,
    5: 50,
    6: 30,
    7: 20,
    8: 10,
    9: 5,
    10: 3,
    20: 2,
}
CRATE_REWARDS: dict[Item, int] = {
    Items.common_crate: 80,
    Items.uncommon_crate: 80,
    Items.rare_crate: 50,
    Items.epic_crate: 20,
    Items.legendary_crate: 7,
    Items.mythic_crate: 2,
}
ITEM_REWARDS: dict[Item, int | float] = {
    Items.key: 80,
    Items.banknote: 80,
    Items.dynamite: 80,
    Items.cheese: 70,
    Items.fishing_pole: 40,
    Items.jar_of_honey: 40,
    Items.shovel: 40,
    Items.pickaxe: 40,
    Items.net: 40,
    Items.golden_net: 5,
    Items.golden_shovel: 5,
    Items.golden_fishing_pole: 5,
    Items.diamond_fishing_pole: 1,
    Items.diamond_pickaxe: 1,
    Items.diamond_shovel: 1,
    Items.spinning_coin: 1,
    Items.plasma_shovel: 0.2,
    Items.meth: 0.01,
}


class Wheel:
    WHEEL_IMAGE: ClassVar[Image.Image] = Image.open('assets/wheel.png').convert('RGBA')
    WHEEL_POINTER: ClassVar[Image.Image] = Image.open('assets/wheel_ptr.png').convert('RGBA')
    WHEEL_POINTER_POSITION: ClassVar[tuple[int, int]] = 185, 0
    ASSET_WIDTH: ClassVar[int] = 53

    dt: ClassVar[float] = 0.10
    initial_angular_velocity: ClassVar[float] = -12.0  # rad s^-1
    angular_acceleration: ClassVar[float] = 2.0  # rad s^-2

    def __init__(self) -> None:
        self.theta_0: float = 0.0
        self.spins: int = 0

    def theta(self, t: float) -> float:
        if t == 0 or t < self.stall_duration:
            return self.theta_0 + self.initial_angular_velocity * t
        t -= self.stall_duration
        return self.true_theta_0 + self.initial_angular_velocity * t + 0.5 * self.angular_acceleration * t * t

    def angular_velocity(self, t: float) -> float:
        if t == 0 or t < self.stall_duration:
            return self.initial_angular_velocity
        t -= self.stall_duration
        return self.initial_angular_velocity + self.angular_acceleration * t

    @property
    def true_theta_0(self) -> float:
        return self.theta_0 + self.initial_angular_velocity * self.stall_duration

    @property
    def total_t(self) -> float:
        return self.stall_duration - self.initial_angular_velocity / self.angular_acceleration

    @property
    def theta_final(self) -> float:
        return self.true_theta_0 - self.initial_angular_velocity ** 2 / self.angular_acceleration / 2.0

    @property
    def choice(self) -> int:
        effective = pi / 2 - self.theta_final
        return int(effective / (pi / 4) % 8)

    @executor_function
    def paste_asset(self, fp: BytesIO, *, angle: float) -> None:
        paste_radius = round(self.WHEEL_IMAGE.width / 2 * 0.65)
        x = round(paste_radius * cos(angle) - self.ASSET_WIDTH / 2) + self.WHEEL_IMAGE.width // 2
        y = round(paste_radius * sin(-angle) - self.ASSET_WIDTH / 2) + self.WHEEL_IMAGE.height // 2

        asset = Image.open(fp).convert('RGBA')
        asset = asset.resize((self.ASSET_WIDTH, self.ASSET_WIDTH), Image.Resampling.NEAREST)
        asset = asset.rotate(degrees(angle - pi / 2), expand=False, resample=Image.NEAREST)
        self.base_image.paste(asset, (x, y), asset)
        asset.close()

    async def prepare(self, rewards: list[Reward], session: ClientSession) -> None:
        centers = (k * pi / 8 for k in range(1, 16, 2))
        self.base_image: Image.Image = self.WHEEL_IMAGE.copy()

        for angle, reward in zip(centers, rewards):
            async with session.get(image_url_from_emoji(reward.principal_emoji, static=True)) as response:
                response.raise_for_status()
                await self.paste_asset(BytesIO(await response.read()), angle=angle)

    def spin(self) -> None:
        period = self.initial_angular_velocity / pi / 2.0
        self.stall_duration: float = random.uniform(0.0, period)
        self.spins += 1

    def render_frame(self, t: float) -> Image.Image:
        frame = self.base_image.copy().rotate(degrees(self.theta(t)), resample=Image.NEAREST, expand=False)
        pointer = self.WHEEL_POINTER.copy()
        frame.paste(pointer, self.WHEEL_POINTER_POSITION, pointer)
        return frame

    @executor_function
    def render_preview(self, t: float = 0.0) -> discord.File:
        with self.render_frame(t) as preview:
            preview.save(buffer := BytesIO(), format='gif')
            buffer.seek(0)
            return discord.File(buffer, filename='wheel.gif')

    @executor_function
    def render(self) -> discord.File:
        frames = []
        durations = []

        t = 0.0
        while t < self.total_t:
            frames.append(self.render_frame(t))
            durations.append(int(self.dt * 100))
            t += self.dt

        frames.append(self.render_frame(self.total_t))
        durations.append(30_000)  # 30 seconds

        frames[0].save(
            buffer := BytesIO(),
            format='GIF',
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            disposal=2,
            loop=1,
        )
        buffer.seek(0)

        for frame in frames:
            frame.close()

        return discord.File(buffer, filename='wheel.gif')


class WheelActionRow(ui.ActionRow['WheelView']):
    # spins this cycle -> (price in coins, price in orbs), where None means that it can't be bought with that currency
    PRICES: ClassVar[dict[int, tuple[int | None, int | None]]] = {
        0: (0, None),
        1: (5_000, None),
        2: (50_000, 10),
        3: (500_000, 40),
        4: (5_000_000, 80),
        5: (None, 120),
    }

    def __init__(self, parent: WheelContainer) -> None:
        super().__init__()
        self.host: WheelContainer = parent
        self.wheel: Wheel = parent.wheel
        self.price_to_spin: int | None = 0
        self.orbs_to_spin: int | None = None
        self.expected_spins: int = 0  # how many spins the price is based on
        self.is_spinning: bool = False

    def update(self) -> None:
        self.clear_items()
        # If a reset was postponed, then the free spin is already available
        total_spins = 0 if self.view.is_reset_due else self.view.record.wheel_spins_this_cycle
        if total_spins and self.host.has_free_vote_spin:
            self.add_item(self.vote_spin)
            return

        self.expected_spins = total_spins
        self.price_to_spin, self.orbs_to_spin = self.PRICES.get(total_spins, (None, None))

        self.spin.disabled = False
        self.spin.emoji = Emojis.coin
        if self.price_to_spin:
            self.spin.label = f'Spin for {self.price_to_spin:,} coins'
        elif self.price_to_spin == 0:
            self.spin.emoji = None
            self.spin.label = 'Spin!'
        elif self.orbs_to_spin is None:
            self.spin.disabled = True
            self.spin.emoji = None
            self.spin.label = 'Max spins reached'

        if self.price_to_spin is not None or self.orbs_to_spin is None:
            self.add_item(self.spin)
        if self.orbs_to_spin:
            self.spin_for_orbs.label = f'Spin for {self.orbs_to_spin:,} orbs'
            self.spin_for_orbs.disabled = False
            self.add_item(self.spin_for_orbs)

    def set_disabled(self, disabled: bool) -> None:
        for btn in self.children:
            if isinstance(btn, ui.Button):
                btn.disabled = disabled
        self.host.refresh_button.disabled = disabled

    async def _claim_spin(self, *, voted: bool, price: int, orbs: int, expected_spins: int) -> Reward | None:
        """Takes the price of a spin and gives its reward. Returns ``None`` if this spin is not available anymore."""
        record = self.view.record
        await record.inventory_manager.wait()

        async with record.db.transaction(record) as conn:
            # The wheel could have been spun from another message, so check what is actually stored
            record.data.update(
                await conn.fetchrow('SELECT * FROM users WHERE user_id = $1 FOR UPDATE', record.user_id),
            )
            if voted:
                if not self.host.has_free_vote_spin or self.view.is_reset_due:
                    return None
                await record.update(redeemed_vote_wheel_spin=True, connection=conn)
            else:
                # If the wheel has reset in the meantime, then its prices and rewards aren't valid anymore
                if self.view.is_reset_due or record.wheel_spins_this_cycle != expected_spins:
                    return None
                if record.orbs < orbs:
                    return None
                await record.add(wallet=-price, orbs=-orbs, wheel_spins_this_cycle=1, connection=conn)

            self.wheel.spin()
            reward = self.view.rewards[self.wheel.choice]
            await reward.apply(record, connection=conn)
            return reward

    async def _spin(self, interaction: TypedInteraction, *, voted: bool = False, use_orbs: bool = False) -> bool:
        """Returns whether the wheel was spun."""
        # Use the price which was shown when the button was clicked, as it can change while we are waiting
        price, orbs = (0, self.orbs_to_spin) if use_orbs else (self.price_to_spin, 0)
        expected_spins = self.expected_spins
        await interaction.response.defer()
        reward = await self._claim_spin(voted=voted, price=price or 0, orbs=orbs or 0, expected_spins=expected_spins)
        if reward is None:
            await interaction.edit_original_response(**await self.host.refresh())
            await interaction.followup.send('This wheel was outdated, so I\'ve refreshed it.', ephemeral=True)
            return False

        # At this point, the reward was already given, so it doesn't matter if any of this fails
        self.view.total_reward += reward
        self.set_disabled(True)
        try:
            await interaction.edit_original_response(
                view=self.view,
                attachments=[await self.wheel.render()],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            log.warning(f'Could not send wheel animation: {exc}')
        else:
            await sleep(self.wheel.total_t + 0.1)
        finally:
            self.set_disabled(False)

        # This never resets the wheel, or else it would show something different than what was just won
        self.host.update()
        try:
            await interaction.edit_original_response(
                view=self.view,
                attachments=[await self.wheel.render_preview(self.wheel.total_t)],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            await interaction.followup.send(f'You spun {reward.short}!', ephemeral=True)
        return True

    @ui.button(label='Spin!', style=discord.ButtonStyle.primary)
    async def spin(self, interaction: TypedInteraction, btn: ui.Button):
        if self.is_spinning or btn.disabled:
            return await interaction.response.defer()

        price = self.price_to_spin or 0
        if self.view.record.wallet < price:
            return await interaction.response.send_message(
                f'You need {Emojis.coin} **{price:,}** to spin the wheel, but you only have'
                f' {Emojis.coin} **{self.view.record.wallet:,}**.',
                ephemeral=True,
            )

        self.is_spinning = True
        try:
            spun = await self._spin(interaction)
        finally:
            self.is_spinning = False

        if spun and price:
            await interaction.followup.send(
                f'Spent {Emojis.coin} **{price:,}** to spin the wheel.\n'
                f'{Emojis.Expansion.standalone} You now have {Emojis.coin} **{self.view.record.wallet:,}**',
                ephemeral=True,
            )

    @ui.button(label='Spin for Orbs!', emoji=Emojis.orb, style=discord.ButtonStyle.primary)
    async def spin_for_orbs(self, interaction: TypedInteraction, _btn: ui.Button):
        if self.is_spinning or not self.orbs_to_spin:
            return await interaction.response.defer()

        orbs_required = self.orbs_to_spin
        if self.view.record.orbs < orbs_required:
            return await interaction.response.send_message(
                f'You need {Emojis.orb} **{orbs_required:,}** to spin the wheel, but you only have'
                f' {Emojis.orb} **{self.view.record.orbs:,}**.',
                ephemeral=True,
            )

        self.is_spinning = True
        try:
            spun = await self._spin(interaction, use_orbs=True)
        finally:
            self.is_spinning = False

        if spun:
            await interaction.followup.send(
                f'Spent {Emojis.orb} **{orbs_required:,}** to spin the wheel.\n'
                f'{Emojis.Expansion.standalone} You now have {Emojis.orb} **{self.view.record.orbs:,}**',
                ephemeral=True,
            )

    @ui.button(label='Spin again (Thanks for voting!)', style=discord.ButtonStyle.primary)
    async def vote_spin(self, interaction: TypedInteraction, _btn: ui.Button):
        if self.is_spinning:
            return await interaction.response.defer()

        self.is_spinning = True
        try:
            await self._spin(interaction, voted=True)
        finally:
            self.is_spinning = False


class RefreshButton(ui.Button['WheelView']):
    def __init__(self, parent: WheelContainer) -> None:
        super().__init__(emoji=Emojis.refresh, style=discord.ButtonStyle.secondary)
        self.host: WheelContainer = parent

    async def callback(self, interaction: TypedInteraction) -> None:
        await interaction.response.defer()  # Images have to be downloaded if the wheel resets
        await interaction.edit_original_response(**await self.host.refresh())


class WheelContainer(ui.Container['WheelView']):
    COLORS: ClassVar[list[int]] = [
        0xe6b58f,
        0x8fa0e6,
        0x8fe6d9,
        0xe6dd8f,
        0xc88fe6,
        0x8eb8e6,
        0xa8e68f,
        0xe68f8f,
    ]

    def __init__(self, wheel: Wheel) -> None:
        super().__init__()
        self.wheel: Wheel = wheel
        self.refresh_button = RefreshButton(self)
        self.action_row = WheelActionRow(self)
        self.media_gallery = ui.MediaGallery(discord.MediaGalleryItem(media='attachment://wheel.gif'))
        self.add_item(self.action_row)  # just to make it aware of the view
        self._spin_lock: asyncio.Lock = asyncio.Lock()

    @property
    def has_free_vote_spin(self) -> bool:
        if not self.view.record.last_dbl_vote:
            return False
        elapsed_since_vote = utcnow() - self.view.record.last_dbl_vote
        if elapsed_since_vote > timedelta(hours=12):
            return False
        if self.view.record.redeemed_vote_wheel_spin and elapsed_since_vote < timedelta(hours=12):
            return False
        return True

    @property
    def can_vote_for_spin(self) -> bool:
        if not self.view.record.last_dbl_vote:
            return True
        elapsed_since_vote = utcnow() - self.view.record.last_dbl_vote
        if elapsed_since_vote > timedelta(hours=12):
            return True
        return False

    async def refresh(self) -> dict[str, Any]:
        """Resets the wheel if it is time to do so, then returns what to edit the message with."""
        view = self.view
        kwargs = {}
        if view.is_reset_due:
            await view.reset()
            kwargs['attachments'] = [await self.wheel.render_preview()]
        self.update()
        return dict(view=view, **kwargs)

    def update(self) -> None:
        self.clear_items()
        self.accent_colour = self.COLORS[self.wheel.choice] if self.wheel.spins else None

        self.add_item(ui.Section(
            f'## {self.view.ctx.author.display_name}\'s Wheel\n'
            f'-# Resets {format_dt(self.view.record.wheel_resets_at, "R")}',
            accessory=self.refresh_button,
        ))
        self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))

        self.add_item(self.media_gallery)
        if self.wheel.spins:
            self.add_item(ui.TextDisplay(f'### You spun {self.view.rewards[self.wheel.choice].short}!'))
        self.action_row.update()
        self.add_item(self.action_row)
        if self.action_row.price_to_spin and self.can_vote_for_spin:
            self.add_item(ui.ActionRow().add_item(ui.Button(
                label='Vote for Coined and get a free spin!',
                style=discord.ButtonStyle.link,
                url=f'https://top.gg/bot/{self.view.ctx.bot.user.id}/vote',
            )))

        if self.view.total_reward:
            self.add_item(ui.Separator(spacing=discord.SeparatorSpacing.large))
            self.add_item(ui.TextDisplay(f'### You have received:\n{self.view.total_reward}'))


def weighted_sample(k: int, src: dict[T, int | float]) -> list[T]:
    src = src.copy()
    choices = []
    for _ in range(k):
        r = random.uniform(0, sum(src.values()))
        cumulative_weight = 0.0
        for item, weight in src.items():
            cumulative_weight += weight
            if r < cumulative_weight:
                choices.append(item)
                src.pop(item)
                break

    return choices


class WheelView(UserLayoutView):
    def __init__(self, ctx: Context, record: UserRecord) -> None:
        super().__init__(ctx.author, timeout=300)
        self.ctx: Context = ctx
        self.record: UserRecord = record
        self.wheel: Wheel = Wheel()
        self.total_reward: Reward = Reward()
        self.container = WheelContainer(self.wheel)
        self.add_item(self.container)

    def roll_rewards(self) -> None:
        self.rewards: list[Reward] = []
        multiplier = self.record.coin_multiplier_in_ctx(self.ctx)
        self.rewards.extend(Reward(coins=round(coins * multiplier)) for coins in weighted_sample(2, COIN_REWARDS))
        if random.random() < 0.4:
            self.rewards[-1] = Reward(orbs=weighted_choice(ORB_REWARDS))
        self.rewards.extend(Reward(items={crate: 1}) for crate in weighted_sample(2, CRATE_REWARDS))
        self.rewards.extend(Reward(items={item: 1}) for item in weighted_sample(4, ITEM_REWARDS))
        random.shuffle(self.rewards)

    @property
    def is_reset_due(self) -> bool:
        return utcnow() >= self.record.wheel_resets_at

    async def reset(self) -> None:
        """Starts a new cycle, which has different rewards and another free spin."""
        expiry = self.record.wheel_resets_at + WHEEL_RESET_INTERVAL
        while utcnow() >= expiry:
            expiry += WHEEL_RESET_INTERVAL
        await self.record.update(
            wheel_resets_at=expiry,
            wheel_spins_this_cycle=0,
            redeemed_vote_wheel_spin=False,
        )
        await self.reroll()

    async def reroll(self) -> None:
        self.wheel.spins = 0  # whatever was won before isn't on the wheel anymore
        self.roll_rewards()
        await self.record.set_wheel_rewards(self.rewards)
        await self.wheel.prepare(self.rewards, self.ctx.bot.session)

    async def prepare(self) -> None:
        if self.record.wheel_resets_at is None:
            await self.record.update(wheel_resets_at=self.ctx.now + WHEEL_RESET_INTERVAL)
            await self.reroll()
        elif self.is_reset_due:
            await self.reset()
        elif not self.record.wheel_rewards:
            await self.reroll()
        else:
            self.rewards = self.record.wheel_rewards
            await self.wheel.prepare(self.rewards, self.ctx.bot.session)

        self.container.update()
