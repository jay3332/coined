from __future__ import annotations

import asyncio
import datetime
import functools
import json
import random
import re
from collections import defaultdict
from logging import getLogger
from typing import Any, Awaitable, Callable

import better_exceptions
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ext.ipc import ClientPayload, Server
from discord.utils import format_dt

from app.core import Cog, Command, Context
from app.core.flags import FlagMeta
from app.core.helpers import ActiveTransactionLock, CURRENCY_COGS, GenericError
from app.data.events import EVENT_RARITY_WEIGHTS, Event, Events
from app.data.items import Items, VOTE_REWARDS
from app.data.quests import QuestTemplates
from app.database import NotificationData
from app.util.ansi import AnsiColor, AnsiStringBuilder
from app.util.common import cutoff, humanize_duration, pluralize, walk_collection
from app.util.converters import BadItemArgument, IncompatibleItemType
from app.util.views import StaticCommandButton
from config import Colors, DiscordSKUs, beta, dbl_token, errors_channel, guilds_channel, support_server, votes_channel

log = getLogger(__name__)
EVERY_HALF_HOUR: list[datetime.time] = [datetime.time(hour, minute) for hour in range(0, 24) for minute in (0, 30)]


class EventsCog(Cog, name='Events'):
    __hidden__ = True

    def __setup__(self) -> None:
        self._channel_event_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._global_stats: dict[str, int] | None = None
        self._global_stats_expiry: datetime.datetime | None = None

    def cog_load(self) -> None:
        self.update_topgg_server_count.start()

    def cog_unload(self) -> None:
        self.update_topgg_server_count.cancel()

    @discord.utils.cached_property
    def _cooldowns_remind_command(self) -> Any:
        return self.bot.get_command('cooldowns remind')

    @staticmethod
    async def _report_error(ctx: Context, error: Exception) -> None:
        generate = lambda f: "".join(f.format_exception(type(error), error, error.__traceback__))

        exception = (
            generate(better_exceptions.ExceptionFormatter(colored=True))
            .replace('\x1b[m', '\x1b[0m')  # hack for platform-specific color codes
        )
        if len(exception) > 1800:
            entry = await ctx.bot.cdn.paste(
                generate(better_exceptions.ExceptionFormatter(colored=False, pipe_char='|', cap_char='\\')),
                directory='coined_error_tracebacks',
            )
            exception = f'*Exception traceback was uploaded to {entry.paste_url}*'
        else:
            exception = f'```ansi\n{exception}\n```'

        report = (
            f'Uncaught error in command **{ctx.command.qualified_name}** ({format_dt(ctx.now, "R")}):\n{exception}'
        )
        embed = discord.Embed(
            color=Colors.error,
            description=f'User ID: {ctx.author.id} (account created {format_dt(ctx.author.created_at, "R")})',
            timestamp=ctx.now,
        )
        embed.set_author(name=ctx.author, icon_url=ctx.author.display_avatar)
        if itx := ctx.interaction:
            if not itx.command:
                app_command_display = 'N/A (invoked via component)'
            elif app_command := ctx.bot.tree.get_app_command(itx.command.qualified_name):
                app_command_display = app_command.mention
            else:  # It was synced after the bot started
                app_command_display = f'`/{itx.command.qualified_name}`'
            embed.add_field(
                name='Invoked via interaction',
                value=f'Interaction ID: {itx.id}\nApplication Command: {app_command_display}',
                inline=False,
            )
        else:
            embed.add_field(
                name=f'Invoked via prefix: `{discord.utils.escape_markdown(ctx.clean_prefix)}`',
                value=cutoff(ctx.message.content, 512),
                inline=False,
            )

        jump = f'Message ID: {ctx.message.id} ([Jump!]({ctx.message.jump_url}))'
        if ctx.guild:
            embed.add_field(
                name='Context',
                value=(
                    f'Guild: {ctx.guild.name} ({ctx.guild.id})\n'
                    f'Channel: {ctx.channel.mention} ({ctx.channel.id})\n{jump}'
                ),
                inline=False,
            )
        else:
            embed.add_field(name='Context', value=f'DM Channel ID: {ctx.channel.id}\n{jump}', inline=False)

        if ctx.args:
            args = '\n'.join(f'- {i}: `{arg!r}`' for i, arg in enumerate(ctx.args))
            embed.add_field(name='Command Args', value=cutoff(args, 512), inline=False)

        if ctx.kwargs:
            kwargs = '\n'.join(f'- `{k}`: `{v!r}`' for k, v in ctx.kwargs.items())
            embed.add_field(name='Command Kwargs', value=cutoff(kwargs, 256), inline=False)

        channel = ctx.bot.get_partial_messageable(errors_channel)
        heading = (
            f'\N{WARNING SIGN}\ufe0f **Error!** ({error})\n'
            'This was likely a bug on our end and usually it\'s not your fault.'
        )
        try:
            await channel.send(report, embed=embed)
        except BaseException as exc:
            await ctx.reply(
                f'{heading}\n\n**Note that an error occurred while trying to report this exception!** ({exc})\n'
                f'Since no one could be notified of this error, please join our **support server** ({support_server}) '
                'and report this error **with extra context**.',
            )
        else:
            await ctx.reply(
                f'{heading}\n\n**This error has been automatically reported to the developers.**\n'
                f'*If this error persists, please join our **support server** ({support_server}) and report this error '
                '**with extra context**!*',
            )

    @staticmethod
    async def _handle_http_error(
        ctx: Context, error: discord.HTTPException, respond: Callable[..., Awaitable[Any]],
    ) -> bool:
        """Handles errors from Discord which aren't bugs. Returns whether the error was handled."""
        if isinstance(error, discord.NotFound) and error.code in (10062, 10015):
            # The interaction expired before we could respond, so there is no way to respond to it now
            log.warning(f'Interaction for {ctx.command} expired before it could be responded to')
            return True

        if error.code in (200000, 200001):
            message = 'This server\'s AutoMod blocked my response to this command. Try using it in another channel.'
        elif isinstance(error, discord.Forbidden):
            message = 'I don\'t have permission to respond to this command here. Try using it in another channel.'
        else:
            return False

        log.warning(f'Could not respond to {ctx.command} in channel {ctx.channel.id}: {error}')
        try:
            await respond(message)
        except discord.HTTPException:
            pass
        return True

    ERROR_PRIORITY = (IncompatibleItemType, BadItemArgument)

    @Cog.listener()
    async def on_command_error(self, ctx: Context, error: Exception) -> Any:
        # sourcery no-metrics
        # Errors in hybrid commands are wrapped more than once
        while original := getattr(error, 'original', None):
            error = original

        if isinstance(error, commands.BadUnionArgument):
            for err in error.errors:
                if isinstance(err, self.ERROR_PRIORITY):
                    error = err
                    break
            else:
                error = error.errors[0]

        respond = functools.partial(ctx.send, reference=ctx.message, delete_after=30, ephemeral=True)

        if isinstance(error, (commands.MissingPermissions, commands.BotMissingPermissions, commands.NoPrivateMessage)):
            return await respond(error)

        if isinstance(error, app_commands.TransformerError):
            return await respond(f'I could not understand `{error.value}` as an input for this command.')

        blacklist = (
            commands.CommandNotFound,
            commands.CheckFailure,
        )
        if isinstance(error, blacklist):
            return

        if isinstance(error, commands.BadArgument):
            view = None
            if isinstance(error, ActiveTransactionLock) and error.lock.jump_url is not None:
                view = discord.ui.View().add_item(
                    discord.ui.Button(label='Jump to Transaction', url=error.lock.jump_url),
                )

            # Transaction locks are checked before cooldowns, so there would be nothing to give back
            if not isinstance(error, ActiveTransactionLock):
                ctx.command.reset_cooldown(ctx)
            if isinstance(error, GenericError):
                error.kwargs.setdefault('view', view)
                return await respond(**error.kwargs)

            return await respond(error, view=view)

        if isinstance(error, commands.MaxConcurrencyReached):
            # noinspection PyUnresolvedReferences
            return await respond(
                pluralize(f'Calm down there! This command can only be used {error.number} time(s) at once per {error.per.name}.'),
            )

        if isinstance(error, discord.HTTPException) and await self._handle_http_error(ctx, error, respond):
            return

        if isinstance(error, commands.CommandOnCooldown):
            command = ctx.command

            embed = discord.Embed(color=Colors.error, timestamp=ctx.now)
            embed.set_author(name='Command on cooldown!', icon_url=ctx.author.display_avatar)
            embed.description = getattr(command.callback, '__cooldown_message__', 'Please wait before using this command again.')

            default = pluralize(f'{error.cooldown.rate} time(s) per {humanize_duration(error.cooldown.per)}')

            embed.add_field(name='Try again after', value=humanize_duration(error.retry_after))
            embed.add_field(name='Default cooldown', value=default)

            view = None
            if error.retry_after > 30:
                view = discord.ui.View(timeout=60).add_item(
                    StaticCommandButton(
                        command=self._cooldowns_remind_command,
                        command_kwargs={'command': command},
                        label='Remind me when I can use this command again',
                        emoji='\u23f0',
                        style=discord.ButtonStyle.primary,
                    )
                )

            return await respond(embed=embed, view=view)

        if isinstance(error, (commands.ConversionError, commands.MissingRequiredArgument, commands.BadLiteralArgument)):
            ctx.command.reset_cooldown(ctx)
            param = ctx.current_parameter
        elif isinstance(error, commands.MissingRequiredArgument):
            param = error.param
        else:
            try:
                await self._report_error(ctx, error)
            finally:
                raise error

        builder = AnsiStringBuilder()
        builder.append('Attempted to parse command signature:').newline(2)
        builder.append('    ' + ctx.clean_prefix, color=AnsiColor.white, bold=True)

        if ctx.invoked_parents and ctx.invoked_subcommand:
            invoked_with = ' '.join((*ctx.invoked_parents, ctx.invoked_with))
        elif ctx.invoked_parents:
            invoked_with = ' '.join(ctx.invoked_parents)
        else:
            invoked_with = ctx.invoked_with

        builder.append(invoked_with + ' ', color=AnsiColor.green, bold=True)

        command = ctx.command
        signature = Command.ansi_signature_of(command)
        builder.extend(signature)
        signature = signature.raw

        if match := re.search(
            fr"[<\[](--)?{re.escape(param.name)}((=.*)?| [<\[]\w+(\.{{3}})?[>\]])(\.{{3}})?[>\]](\.{{3}})?",
            signature,
        ):
            lower, upper = match.span()
        elif isinstance(param.annotation, FlagMeta):
            param_store = command.params
            old = command.params.copy()

            flag_key, _ = next(filter(lambda p: p[1].annotation is command.custom_flags, param_store.items()))

            del param_store[flag_key]
            lower = len(command.raw_signature) + 1

            command.params = old
            del param_store

            upper = len(command.signature) - 1
        else:
            lower, upper = 0, len(command.signature) - 1

        builder.newline()

        offset = len(ctx.clean_prefix) + len(invoked_with)  # noqa
        content = f'{" " * (lower + offset + 5)}{"^" * (upper - lower)} Error occurred here'
        builder.append(content, color=AnsiColor.gray, bold=True).newline(2)
        builder.append(str(error), color=AnsiColor.red, bold=True)

        if invoked_with != ctx.command.qualified_name:
            builder.newline(2)
            builder.append('Hint: ', color=AnsiColor.white, bold=True)

            builder.append('command alias ')
            builder.append(repr(invoked_with), color=AnsiColor.cyan, bold=True)
            builder.append(' points to ')
            builder.append(ctx.command.qualified_name, color=AnsiColor.green, bold=True)
            builder.append(', is this correct?')

        ansi = builder.ensure_codeblock().dynamic(ctx)
        await ctx.send(f'Could not parse your command input properly:\n{ansi}', reference=ctx.message, ephemeral=True)

    @Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Log minimal information about a guild to a private channel when the bot joins it, for security purposes only.

        What is logged:
        - Guild ID, name, and description
        - Guild owner ID and name
        - Member count

        This is outlined in the bot's privacy policy.
        """
        channel = self.bot.get_partial_messageable(guilds_channel)
        embed = discord.Embed(
            title=guild.name,
            description=guild.description,
            color=Colors.success,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_thumbnail(url=guild.icon)
        embed.set_author(name='Chat, we got a new guild', icon_url=self.bot.user.avatar)
        embed.set_footer(text=f'Now in {len(self.bot.guilds)} guilds')
        embed.add_field(
            name='Guild',
            value=f'ID: {guild.id}\nCreated {format_dt(guild.created_at, "R")} ({format_dt(guild.created_at)})',
            inline=False,
        )
        embed.add_field(
            name='Owner',
            value=(
                f'{guild.owner} ({guild.owner_id})\n'
                f'Account created {format_dt(guild.owner.created_at, "R")} ({format_dt(guild.owner.created_at)})'
            ),
            inline=False
        )
        embed.add_field(
            name='Member Count',
            value=f'Total: {guild.member_count}\nHumans: {sum(not m.bot for m in guild.members)}',
        )
        await channel.send(embed=embed)

    @Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        channel = self.bot.get_partial_messageable(guilds_channel)
        embed = discord.Embed(
            title=guild.name,
            color=Colors.error,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_thumbnail(url=guild.icon)
        embed.set_author(name='Chat, we were removed from a guild', icon_url=self.bot.user.avatar)
        embed.set_footer(text=f'Now in {len(self.bot.guilds)} guilds')
        embed.add_field(
            name='Guild',
            value=f'ID: {guild.id}\nCreated {format_dt(guild.created_at, "R")} ({format_dt(guild.created_at)})',
            inline=False,
        )
        await channel.send(embed=embed)

    @Cog.listener()
    async def on_entitlement_create(self, entitlement: discord.Entitlement) -> None:
        try:
            product_key = DiscordSKUs.to_product_key(entitlement.sku_id)
        except ValueError:
            log.warning(f'Unknown entitlement SKU ID: {entitlement.sku_id}')
            return

    @Server.route()
    async def oauth_token_update(self, data: ClientPayload) -> dict[str, Any]:
        # Discord's API returns IDs as strings
        record = await self.bot.db.get_user_record(int(data.user_id))
        token = await record.get_or_generate_token()
        await record.update(email=data.email)
        return {
            'token': token,
        }

    @Server.route()
    async def dbl_vote(self, data: ClientPayload) -> None:
        """Handle a vote from top.gg"""
        record = await self.bot.db.get_user_record(data.user_id)
        inventory = await record.inventory_manager.wait()
        item = Items.epic_crate if data.is_weekend else Items.voting_crate

        await record.preload()
        async with self.bot.db.acquire() as conn:
            kwargs = (
                # reset monthly votes if the last vote was in a different month
                {} if record.last_dbl_vote is None or record.last_dbl_vote.month == discord.utils.utcnow().month
                else dict(votes_this_month=0)
            )
            await record.update(
                last_dbl_vote=datetime.datetime.fromisoformat(data.voted_at),
                connection=conn,
                **kwargs,
            )
            count = 2 if data.is_weekend else 1
            await record.add(votes_this_month=count, total_votes=count, connection=conn)

            if reward := (
                VOTE_REWARDS.get(milestone := record.votes_this_month)  # -> milestone
                or VOTE_REWARDS.get(milestone := record.votes_this_month - count + 1)  # for weekends: -> milestone + 1
            ):
                await reward.apply(record, connection=conn)

            await inventory.add_item(item, connection=conn)

            kwargs = reward.to_notification_data_kwargs() if reward else {}
            quests = await record.quest_manager.wait()
            if quest := quests.get_active_quest(QuestTemplates.vote):
                await quest.add_progress(count, connection=conn)

            notification = NotificationData.Vote(item=item.key, milestone=reward and milestone, **kwargs)
            await record.notifications_manager.add_notification(notification, connection=conn)

        view = discord.ui.View()
        view.add_item(discord.ui.Button(label='Vote for Coined', url=f'https://top.gg/bot/{self.bot.user.id}/vote'))
        weekend = (
            '\n\U0001f525 **Weekend Bonus:** Received an epic crate instead of a voting crate'
            if data.is_weekend else ''
        )
        reward = (
            f'\n\u2728 **Milestone Rewards** for hitting **{milestone} votes** this month:\n{reward}' if reward else ''
        )

        user = self.bot.get_user(data.user_id) or 'Unknown User'
        channel = self.bot.get_partial_messageable(votes_channel)
        await channel.send(
            f'{user} ({data.user_id}) just voted for the bot! '
            f'They received {item.get_sentence_chunk()} for their vote. Thank you!{weekend}{reward}',
            view=view,
        )

    @Server.route()
    async def global_stats(self, _) -> dict[str, int]:
        """Returns global statistics regarding Coined"""
        if self._global_stats_expiry and self._global_stats_expiry > discord.utils.utcnow():
            return self._global_stats

        await self.bot.db.wait()
        self._global_stats = {
            'users': len(self.bot.users),
            'guilds': len(self.bot.guilds),
            'coins': sum(record.wallet + record.bank for record in self.bot.db.user_records.values() if record.data),
        }
        self._global_stats_expiry = discord.utils.utcnow() + datetime.timedelta(minutes=10)
        return self._global_stats

    @tasks.loop(time=EVERY_HALF_HOUR)
    async def update_topgg_server_count(self) -> None:
        BASE_URL = 'https://top.gg/api'

        if beta:
            return
        count = len(self.bot.guilds)
        if count < 100:  # probably a test token
            return

        async with self.bot.session.post(
            f'{BASE_URL}/bots/{self.bot.user.id}/stats',
            headers={'Authorization': dbl_token},
            json={'server_count': count},
        ) as response:
            if not response.ok:
                text = await response.text()
                log.warning(f'Error updating server count on Top.gg: {text}')
            else:
                log.info(f'Updated server count on Top.gg to {count} servers')

    @Server.route()
    async def user_data(self, data: ClientPayload) -> dict[str, Any]:
        """Returns user-specific statistics"""
        def serializer(value):
            if isinstance(value, datetime.datetime):
                return value.timestamp()
            raise TypeError(f'Type {type(value)} is not serializable')

        def transform_pet_record(entry: Any) -> Any:
            entry = vars(entry).copy()
            del entry['manager']
            entry['pet'] = entry['pet'].key
            return entry

        user = self.bot.get_user(data.user_id)
        if not user:
            return {}

        record = await self.bot.db.get_user_record(data.user_id)
        await record.inventory_manager.wait()
        await record.skill_manager.wait()
        await record.pet_manager.wait()
        await record.quest_manager.wait()

        base = record.sanitized_data
        base['user'] = user._to_minimal_user_json()
        base['inventory'] = {
            item.key: quantity for item, quantity in record.inventory_manager.cached.items() if quantity
        }
        base['pets'] = [transform_pet_record(pet) for pet in record.pet_manager.cached.values()]
        base['skills'] = [skill._asdict() for skill in record.skill_manager.cached.values()]
        base['quests'] = [quest.to_dict() for quest in record.quest_manager.cached]

        if data.token == record.token:
            base['user']['email'] = record.email

        return json.loads(json.dumps(base, default=serializer))  # inefficient hack

    @Cog.listener()
    async def on_command_completion(self, ctx: Context) -> Any:
        alerts = ctx.bot.alerts[ctx.author.id]
        for alert in alerts:
            try:
                if itx := ctx.interaction:
                    await itx.followup.send(**alert, ephemeral=True)
                else:
                    await ctx.send(**alert, reference=ctx.message, ephemeral=True)
            except discord.HTTPException:
                pass
        alerts.clear()

        record = await ctx.fetch_author_record()
        await record.preload()
        quests = await record.quest_manager.wait()

        async with ctx.db.acquire() as conn:
            if quest := quests.get_active_quest(QuestTemplates.all_commands):
                await quest.add_progress(1, connection=conn)

            is_currency = ctx.cog and ctx.cog.qualified_name in CURRENCY_COGS
            if is_currency:
                if quest := quests.get_active_quest(QuestTemplates.currency_commands):
                    await quest.add_progress(1, connection=conn)

            if ctx.cog and ctx.cog.qualified_name == 'Casino':
                if quest := quests.get_active_quest(QuestTemplates.gamble_commands):
                    await quest.add_progress(1, connection=conn)

            if entry := quests.get_active_quest(QuestTemplates.specific_command):
                # Digging is done with `dig start`, regardless of whether only `dig` was used
                if ctx.command.qualified_name in (entry.quest.extra, f'{entry.quest.extra} start'):
                    await entry.add_progress(1, connection=conn)

        # Events
        if not is_currency or random.random() > 0.04:
            return
        lock = self._channel_event_locks[ctx.channel.id]
        if lock.locked():
            return

        old = ctx._message
        async with lock:
            rarity = random.choices(list(EVENT_RARITY_WEIGHTS), weights=list(EVENT_RARITY_WEIGHTS.values()))[0]
            if choices := [e for e in walk_collection(Events, Event) if e.rarity is rarity]:
                await random.choice(choices)(ctx)

        ctx._message = old


setup = EventsCog.simple_setup
