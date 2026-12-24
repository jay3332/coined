from __future__ import annotations

import random
from bisect import bisect_left
from typing import NamedTuple, TYPE_CHECKING

from PIL import Image, ImageDraw

from app.data.items import Item, Items, Price
from app.util.common import executor_function, weighted_choices

if TYPE_CHECKING:
    from app.features.digging import RGB


class Layer(NamedTuple):
    depth: int
    items: dict[Item, float]
    dirt: Item
    dirt_color: RGB
    grain_color: RGB | list[RGB] | dict[RGB, float]
    grain_density: int = 7

    def __hash__(self) -> int:
        return hash(self.dirt.key)

    @executor_function
    def generate_dirt_sample(self, cell_width: int, grain_width: int) -> Image.Image:
        """Generate a list of dirt samples for the digging session."""
        image = Image.new('RGBA', (cell_width, cell_width), self.dirt_color)
        draw = ImageDraw.Draw(image)

        grain_color = self.grain_color
        if isinstance(grain_color, tuple):
            grain_color = [grain_color]  # type: ignore
        if isinstance(grain_color, list):
            grain_color = {color: 1 for color in grain_color}

        xy = []
        tolerance = grain_width * 3
        while len(xy) < self.grain_density:
            x = random.randint(grain_width, cell_width - grain_width * 2)
            y = random.randint(grain_width, cell_width - grain_width * 2)
            if any(abs(x - px) < tolerance and abs(y - py) < tolerance for px, py in xy):
                continue
            xy.append((x, y))

        for (x, y), color in zip(xy, weighted_choices(grain_color, k=self.grain_density)):
            draw.rectangle((x, y, x + grain_width, y + grain_width), fill=color)

        return image


class UnlockRequirements(NamedTuple):
    level: int
    prestige: int = 0
    coins: int = 0
    orbs: int = 0

    @property
    def price(self) -> Price:
        return Price(coins=self.coins, orbs=self.orbs)


class Biome(NamedTuple):
    key: str
    name: str
    emoji: str
    description: str
    unlock_requirements: UnlockRequirements
    entry_price: int  # Price to enter the biome to dig, charged every time!
    layers: list[Layer]
    ore_hp_multiplier: float = 1.0
    orb_multiplier: float = 1.0  # Affects both the chance and the quantity of orbs

    def __repr__(self) -> str:
        return f'<Biome key={self.key!r} name={self.name!r}>'

    @property
    def display(self) -> str:
        return f'{self.emoji} {self.name}'

    @property
    def backdrop_path(self) -> str:
        return f'assets/digging/backdrops/{self.key}.png'

    @property
    def thumbnail_path(self) -> str:
        return f'assets/digging/thumbnails/{self.key}.png'

    def get_layer(self, y: int) -> Layer:
        """Returns the layer for the given GRID y coordinate."""
        if y < 1:
            return self.layers[0]
        return self.layers[bisect_left(self.layers, y, key=lambda layer: layer.depth) - 1]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Biome):
            return False
        return self.key == other.key

    def __hash__(self) -> int:
        return hash(self.key)


class Biomes:
    backyard = Biome(
        key='backyard',
        name='Backyard',
        emoji='\U0001f3e1',
        description='A familiar place, which you can return to every time',
        unlock_requirements=UnlockRequirements(level=0),
        entry_price=0,
        layers=[
            Layer(
                depth=0,
                items={
                    None: 2,
                    # shovel-based:
                    Items.worm: 0.25,
                    Items.gummy_worm: 0.08,
                    Items.earthworm: 0.03,
                    Items.hook_worm: 0.0075,
                    Items.poly_worm: 0.0025,
                    Items.ancient_relic: 0.00005,  # 0.005%
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.17,
                    Items.silver: 0.075,
                    Items.gold: 0.015,
                    Items.obsidian: 0.005,
                    Items.emerald: 0.0015,
                    Items.diamond: 0.0003,
                },
                dirt=Items.dirt,
                dirt_color=(139, 93, 43),
                grain_color=(88, 53, 16),
            ),
            Layer(
                depth=20,
                items={
                    None: 1.8,
                    # shovel-based:
                    Items.worm: 0.3,
                    Items.gummy_worm: 0.2,
                    Items.earthworm: 0.07,
                    Items.hook_worm: 0.02,
                    Items.poly_worm: 0.007,
                    Items.ancient_relic: 0.0001,  # 0.01%
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.25,
                    Items.silver: 0.1,
                    Items.gold: 0.03,
                    Items.obsidian: 0.0075,
                    Items.emerald: 0.003,
                    Items.diamond: 0.00075,
                },
                dirt=Items.clay,
                dirt_color=(149, 124, 107),
                grain_color=(115, 91, 75),
            ),
            Layer(
                depth=40,
                items={
                    None: 1.5,
                    # shovel-based:
                    Items.worm: 0.4,
                    Items.gummy_worm: 0.3,
                    Items.earthworm: 0.15,
                    Items.hook_worm: 0.05,
                    Items.poly_worm: 0.02,
                    Items.ancient_relic: 0.0004,  # 0.04%
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.3,
                    Items.silver: 0.15,
                    Items.gold: 0.05,
                    Items.obsidian: 0.015,
                    Items.emerald: 0.0075,
                    Items.diamond: 0.002,
                },
                dirt=Items.gravel,
                dirt_color=(149, 124, 107),
                grain_color=[(88, 38, 38), (62, 59, 59), (173, 182, 184)],
            ),
            Layer(
                depth=60,
                items={
                    None: 1.2,
                    # shovel-based:
                    Items.worm: 0.3,
                    Items.gummy_worm: 0.3,
                    Items.earthworm: 0.25,
                    Items.hook_worm: 0.08,
                    Items.poly_worm: 0.04,
                    Items.ancient_relic: 0.001,  # 0.1%
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.4,
                    Items.silver: 0.25,
                    Items.gold: 0.15,
                    Items.obsidian: 0.03,
                    Items.emerald: 0.015,
                    Items.diamond: 0.005,
                },
                dirt=Items.limestone,
                dirt_color=(229, 205, 177),
                grain_color=[(194, 166, 126), (208, 179, 143)],
            ),
            Layer(
                depth=80,
                items={
                    None: 1.0,
                    # shovel-based:
                    Items.worm: 0.3,
                    Items.gummy_worm: 0.3,
                    Items.earthworm: 0.3,
                    Items.hook_worm: 0.10,
                    Items.poly_worm: 0.06,
                    Items.ancient_relic: 0.003,  # 0.3%
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.4,
                    Items.gold: 0.3,
                    Items.obsidian: 0.1,
                    Items.emerald: 0.04,
                    Items.diamond: 0.02,
                },
                dirt=Items.granite,
                dirt_color=(161, 142, 126),
                grain_color=(114, 98, 84),
                grain_density=10,
            ),
            Layer(
                depth=100,
                items={
                    None: 0.8,
                    # shovel-based:
                    Items.worm: 0.3,
                    Items.gummy_worm: 0.3,
                    Items.earthworm: 0.3,
                    Items.hook_worm: 0.2,
                    Items.poly_worm: 0.1,
                    Items.ancient_relic: 0.006,  # 0.6%
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.4,
                    Items.gold: 0.4,
                    Items.obsidian: 0.4,
                    Items.emerald: 0.1,
                    Items.diamond: 0.05,
                },
                dirt=Items.magma,
                dirt_color=(102, 65, 47),
                grain_color=(255, 95, 35),
                grain_density=12,
            ),
        ]
    )

    desert = Biome(
        key='desert',
        name='Desert',
        emoji='\U0001f3dc\ufe0f',
        description='Hot and dry but full of treasures',
        unlock_requirements=UnlockRequirements(level=10, coins=300_000),
        entry_price=1_000,
        layers=[
            Layer(
                depth=0,
                items={
                    None: 1.2,
                    # shovel-based:
                    Items.dust_mite: 0.25,
                    Items.cactus_worm: 0.08,
                    Items.cricket: 0.03,
                    Items.beetle: 0.01,
                    Items.ancient_relic: 0.005,
                    Items.fossil: 0.005,
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.4,
                    Items.gold: 0.3,
                    Items.obsidian: 0.1,
                    Items.emerald: 0.04,
                    Items.ruby: 0.04,
                    Items.diamond: 0.02,
                },
                dirt=Items.sand,
                dirt_color=(241, 193, 107),
                grain_color=(231, 172, 71),
            ),
            Layer(
                depth=20,
                items={
                    None: 1.0,
                    # shovel-based:
                    Items.dust_mite: 0.3,
                    Items.cactus_worm: 0.15,
                    Items.cricket: 0.07,
                    Items.beetle: 0.03,
                    Items.fossil: 0.02,
                    Items.ancient_relic: 0.01,
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.4,
                    Items.gold: 0.4,
                    Items.obsidian: 0.2,
                    Items.emerald: 0.1,
                    Items.ruby: 0.1,
                    Items.diamond: 0.05,
                },
                dirt=Items.sand_clay,
                dirt_color=(219, 155, 43),
                grain_color=(141, 96, 18),
                grain_density=9,
            ),
            Layer(
                depth=40,
                items={
                    None: 0.8,
                    # shovel-based:
                    Items.dust_mite: 0.4,
                    Items.cactus_worm: 0.3,
                    Items.cricket: 0.15,
                    Items.beetle: 0.05,
                    Items.fossil: 0.03,
                    Items.ancient_relic: 0.02,
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.5,
                    Items.gold: 0.5,
                    Items.obsidian: 0.3,
                    Items.emerald: 0.2,
                    Items.ruby: 0.2,
                    Items.diamond: 0.1,
                },
                dirt=Items.sandstone,
                dirt_color=(252, 172, 0),
                grain_color={(255, 143, 0): 3, (166, 93, 0): 2},
                grain_density=8,
            ),
            Layer(
                depth=60,
                items={
                    None: 0.6,
                    # shovel-based:
                    Items.dust_mite: 0.5,
                    Items.cactus_worm: 0.4,
                    Items.cricket: 0.25,
                    Items.beetle: 0.1,
                    Items.fossil: 0.05,
                    Items.ancient_relic: 0.03,
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.5,
                    Items.gold: 0.6,
                    Items.obsidian: 0.4,
                    Items.emerald: 0.3,
                    Items.ruby: 0.3,
                    Items.diamond: 0.15,
                },
                dirt=Items.fossil_rock,
                dirt_color=(215, 188, 142),
                grain_color=[(137, 120, 91), (228, 232, 173)],
                grain_density=10,
            ),
            Layer(
                depth=80,
                items={
                    None: 0.4,
                    # shovel-based:
                    Items.dust_mite: 0.5,
                    Items.cactus_worm: 0.5,
                    Items.cricket: 0.4,
                    Items.beetle: 0.2,
                    Items.fossil: 0.1,
                    Items.ancient_relic: 0.05,
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.6,
                    Items.gold: 0.7,
                    Items.obsidian: 0.5,
                    Items.emerald: 0.4,
                    Items.ruby: 0.4,
                    Items.diamond: 0.2,
                },
                dirt=Items.quartzite,
                dirt_color=(243, 222, 186),
                grain_color=(255, 255, 255),
                grain_density=8,
            ),
            Layer(
                depth=100,
                items={
                    None: 0.2,
                    # shovel-based:
                    Items.dust_mite: 0.5,
                    Items.cactus_worm: 0.5,
                    Items.cricket: 0.5,
                    Items.beetle: 0.3,
                    Items.fossil: 0.2,
                    Items.ancient_relic: 0.1,
                    # pickaxe-based:
                    Items.iron: 0.5,
                    Items.copper: 0.5,
                    Items.silver: 0.7,
                    Items.gold: 0.8,
                    Items.obsidian: 0.6,
                    Items.emerald: 0.5,
                    Items.ruby: 0.5,
                    Items.diamond: 0.3,
                },
                dirt=Items.sunstone,
                dirt_color=(242, 108, 37),
                grain_color={(255, 200, 0): 2, (255, 252, 93): 2, (175, 82, 9): 1},
                grain_density=10,
            ),
        ],
        ore_hp_multiplier=3,
        orb_multiplier=1.5,
    )

    tundra = Biome(
        key='tundra',
        name='Tundra',
        emoji='\U0001f3d4\ufe0f',
        description='Freezing cold and tough to dig through, but worth it',
        unlock_requirements=UnlockRequirements(level=20, orbs=250),
        entry_price=5_000,
        layers=[
            Layer(
                depth=0,
                items={
                    None: 1.0,
                    # shovel-based:
                    Items.snow_flea: 0.3,
                    Items.ice_worm: 0.12,
                    Items.woolly_bear: 0.04,
                    Items.lemming: 0.015,
                    Items.mammoth_tusk: 0.004,
                    Items.ancient_relic: 0.006,
                    # pickaxe-based:
                    Items.silver: 0.5,
                    Items.gold: 0.4,
                    Items.obsidian: 0.2,
                    Items.emerald: 0.08,
                    Items.ruby: 0.08,
                    Items.amethyst: 0.06,
                    Items.diamond: 0.04,
                },
                dirt=Items.snow,
                dirt_color=(238, 246, 251),
                grain_color=(195, 218, 232),
            ),
            Layer(
                depth=20,
                items={
                    None: 0.85,
                    # shovel-based:
                    Items.snow_flea: 0.4,
                    Items.ice_worm: 0.2,
                    Items.woolly_bear: 0.08,
                    Items.lemming: 0.03,
                    Items.mammoth_tusk: 0.01,
                    Items.ancient_relic: 0.012,
                    # pickaxe-based:
                    Items.silver: 0.5,
                    Items.gold: 0.5,
                    Items.obsidian: 0.3,
                    Items.emerald: 0.15,
                    Items.ruby: 0.15,
                    Items.amethyst: 0.12,
                    Items.diamond: 0.07,
                },
                dirt=Items.packed_snow,
                dirt_color=(211, 229, 240),
                grain_color=[(157, 189, 210), (237, 246, 251)],
                grain_density=8,
            ),
            Layer(
                depth=40,
                items={
                    None: 0.7,
                    # shovel-based:
                    Items.snow_flea: 0.5,
                    Items.ice_worm: 0.3,
                    Items.woolly_bear: 0.15,
                    Items.lemming: 0.06,
                    Items.mammoth_tusk: 0.02,
                    Items.ancient_relic: 0.02,
                    # pickaxe-based:
                    Items.silver: 0.5,
                    Items.gold: 0.6,
                    Items.obsidian: 0.4,
                    Items.emerald: 0.25,
                    Items.ruby: 0.25,
                    Items.amethyst: 0.2,
                    Items.diamond: 0.12,
                },
                dirt=Items.permafrost,
                dirt_color=(111, 116, 128),
                grain_color=[(82, 88, 100), (169, 216, 236), (141, 154, 166)],
                grain_density=10,
            ),
            Layer(
                depth=60,
                items={
                    None: 0.55,
                    # shovel-based:
                    Items.snow_flea: 0.5,
                    Items.ice_worm: 0.4,
                    Items.woolly_bear: 0.25,
                    Items.lemming: 0.1,
                    Items.mammoth_tusk: 0.05,
                    Items.ancient_relic: 0.03,
                    # pickaxe-based:
                    Items.silver: 0.5,
                    Items.gold: 0.7,
                    Items.obsidian: 0.5,
                    Items.emerald: 0.35,
                    Items.ruby: 0.35,
                    Items.amethyst: 0.3,
                    Items.diamond: 0.18,
                },
                dirt=Items.frozen_fossil,
                dirt_color=(168, 195, 210),
                grain_color=[(134, 168, 187), (230, 241, 245)],
                grain_density=10,
            ),
            Layer(
                depth=80,
                items={
                    None: 0.4,
                    # shovel-based:
                    Items.snow_flea: 0.5,
                    Items.ice_worm: 0.5,
                    Items.woolly_bear: 0.35,
                    Items.lemming: 0.18,
                    Items.mammoth_tusk: 0.08,
                    Items.ancient_relic: 0.05,
                    # pickaxe-based:
                    Items.silver: 0.5,
                    Items.gold: 0.7,
                    Items.obsidian: 0.6,
                    Items.emerald: 0.45,
                    Items.ruby: 0.45,
                    Items.amethyst: 0.4,
                    Items.diamond: 0.25,
                },
                dirt=Items.blue_ice,
                dirt_color=(111, 191, 230),
                grain_color={(217, 243, 253): 2, (63, 143, 189): 1},
                grain_density=9,
            ),
            Layer(
                depth=100,
                items={
                    None: 0.3,
                    # shovel-based:
                    Items.snow_flea: 0.4,
                    Items.ice_worm: 0.5,
                    Items.woolly_bear: 0.45,
                    Items.lemming: 0.3,
                    Items.mammoth_tusk: 0.12,
                    Items.ancient_relic: 0.07,
                    # pickaxe-based:
                    Items.silver: 0.5,
                    Items.gold: 0.7,
                    Items.obsidian: 0.7,
                    Items.emerald: 0.55,
                    Items.ruby: 0.55,
                    Items.amethyst: 0.5,
                    Items.diamond: 0.35,
                },
                dirt=Items.aurorite,
                dirt_color=(45, 74, 120),
                grain_color={(89, 223, 180): 2, (138, 116, 220): 2, (214, 255, 233): 1},
                grain_density=11,
            ),
        ],
        ore_hp_multiplier=5,
        orb_multiplier=2,
    )


class Backpack(NamedTuple):
    name: str
    key: str
    emoji: str
    description: str
    capacity: int  # storage units
    price: Price
    min_prestige: int = 0

    @property
    def display(self) -> str:
        return f'{self.emoji} {self.name}'
    
    def __hash__(self) -> int:
        return hash(self.key)
    
    def __repr__(self) -> str:
        return f'<Backpack key={self.key!r} name={self.name!r} capacity={self.capacity}>'


class Backpacks:
    standard_backpack = Backpack(
        name='Standard Backpack',
        key='standard_backpack',
        emoji='<:standard_backpack:1375671517039558706>',
        description='A standard backpack, good for most things.',
        capacity=50,
        price=Price(),
    )

    suitcase = Backpack(
        name='Suitcase',
        key='suitcase',
        emoji='<:suitcase:1375671685914562560>',
        description='The standard glossy blue suitcase',
        capacity=100,
        price=Price(coins=100_000),
    )

    duffel_bag = Backpack(
        name='Duffel Bag',
        key='duffel_bag',
        emoji='<:duffel_bag:1375674850248757388>',
        description='A reinforced duffel bag made designed for large capacities.',
        capacity=200,
        price=Price(coins=500_000),
    )
    
    rucksack = Backpack(
        name='Rucksack',
        key='rucksack',
        emoji='<:rucksack:1387686441710260285>',
        description='A sturdy rucksack with a lot of space for your items.',
        capacity=300,
        price=Price(orbs=50),
        min_prestige=1,
    )
    
    void_backpack = Backpack(
        name='Void Backpack',
        key='void_backpack',
        emoji='<:void_backpack:1387686432495239268>',
        description='Sends items to the void to help you carry more on your back.',
        capacity=500,
        price=Price(orbs=200),
        min_prestige=1,
    )
    
    sack_of_holding = Backpack(
        name='Sack of Holding',
        key='sack_of_holding',
        emoji='<:bag_of_holding:1387686449691885668>',
        description='A magical sack that can hold a crazy amount of items.',
        capacity=1_000,
        price=Price(orbs=500),
        min_prestige=2,
    )


class DrillSkin(NamedTuple):
    name: str
    key: str
    emoji: str
    description: str
    price: Price = Price()
    drill_level_required: int = 0
    hp_multiplier: float = 1.0
    battery_capacity_multiplier: float = 1.0
    
    def __repr__(self) -> str:
        return f'<DrillSkin key={self.key!r} name={self.name!r}>'


class DrillSkins:
    standard = DrillSkin(
        name='Standard Drill',
        key='default',
        emoji='<:drill:1386594758520082432>',
        description='The default drill skin.',
    )
    
    red = DrillSkin(
        name='Red Drill',
        key='red',
        emoji='<:red_drill:1389475014666883084>',
        description='Slightly more powerful than standard drills.',
        price=Price(coins=250_000),
        hp_multiplier=1.2,
        battery_capacity_multiplier=1.2,
    )
    
    blue = DrillSkin(
        name='Blue Drill',
        key='blue',
        emoji='<:blue_drill:1389475590108741654>',
        description='A royal blue drill with a sleek design.',
        drill_level_required=5,
        price=Price(orbs=100),
        hp_multiplier=1.4,
        battery_capacity_multiplier=1.4,
    )
    
    silver = DrillSkin(
        name='Silver Drill',
        key='silver',
        emoji='<:silver_drill:1389476203483762748>',
        description='A strong, powerful, and shiny drill made of silver.',
        drill_level_required=10,
        price=Price(orbs=200),
        hp_multiplier=1.7,
        battery_capacity_multiplier=1.7,
    )
    
    gold = DrillSkin(
        name='Gold Drill',
        key='gold',
        emoji='<:gold_drill:1389476214468513894>',
        description='Everything is better in gold, right?',
        drill_level_required=15,
        price=Price(orbs=300),
        hp_multiplier=2.0,
        battery_capacity_multiplier=2.0,
    )
    
    diamond = DrillSkin(
        name='Diamond Drill',
        key='diamond',
        emoji='<:diamond_drill:1389475579438567435>',
        description='A drill made out of the hardest material on Earth.',
        drill_level_required=20,
        price=Price(orbs=500),
        hp_multiplier=2.5,
        battery_capacity_multiplier=2.5,
    )
    
    plasma = DrillSkin(
        name='Plasma Drill',
        key='plasma',
        emoji='<:plasma_drill:1389476228716822548>',
        description='A drill that glows bright purple and ionizes anything beneath it.',
        drill_level_required=25,
        price=Price(orbs=1000),
        hp_multiplier=3.0,
        battery_capacity_multiplier=3.0,
    )
