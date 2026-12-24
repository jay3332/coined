from __future__ import annotations

import json
import re
from typing import Any

import discord

ID_REGEX: re.Pattern[str] = re.compile(r'\d{17,20}')


def use_staging_emojis() -> None:
    """Replaces the IDs of production's application emojis in everything which is sent to Discord.

    Application emojis can only be used by the application that owns them, so staging has its own copies of them.
    """
    with open('assets/staging_emojis.json') as fp:
        emojis: dict[str, str] = json.load(fp)

    to_json = discord.utils._to_json

    def _to_json(obj: Any) -> str:
        return ID_REGEX.sub(lambda match: emojis.get(match[0], match[0]), to_json(obj))

    discord.utils._to_json = _to_json
