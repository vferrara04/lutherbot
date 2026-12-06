# src/lutherbot/cogs/late_plates.py
import logging
from datetime import datetime
from datetime import time as dt_time
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from lutherbot import config
from lutherbot.cogs.helpers import (
    PaginatedDashboardView,
    check_is_food_steward,
    check_is_manager,
    get_or_fetch_channel,
    post_dashboard_to_channel,
)

logger = logging.getLogger("lutherbot")

TZ = ZoneInfo(config.TIMEZONE)
CUTOFF_TIME = dt_time(18, 30)  # 6:30 PM
# Python datetime.weekday(): Monday=0, Tuesday=1, Wednesday=2, Thursday=3, Friday=4, Saturday=5, Sunday=6
LATE_PLATE_WEEKDAYS = {6, 0, 1, 2}  # Sunday, Monday, Tuesday, Wednesday
BOARD_STATE_KEY = "late_plate_board"


def now_local() -> datetime:
    """Returns the current timezone-aware datetime in the configured timezone."""
    return datetime.now(TZ)


def is_late_plate_day(dt: datetime) -> bool:
    """Returns True on Sunday, Monday, Tuesday, and Wednesday."""
    return dt.weekday() in LATE_PLATE_WEEKDAYS


def is_requests_open(dt: datetime | None = None) -> bool:
    """Returns True if day-of late plate requests are currently open (Sun-Wed before 6:30 PM)."""
    dt = dt or now_local()
    return is_late_plate_day(dt) and dt.timetz().replace(tzinfo=None) < CUTOFF_TIME


def format_plate_date(dt: datetime) -> str:
    """Formats a date like 'Sunday, Dec 6'."""
    return f"{dt.strftime('%A, %b')} {dt.day}"


async def get_late_plate_channel(
    bot: commands.Bot, guild: discord.Guild | None = None
) -> discord.abc.GuildChannel | discord.Thread | None:
    """Resolves #late-plates from LATE_PLATE_CHANNEL_ID or falls back to channel name lookup."""
    if config.LATE_PLATE_CHANNEL_ID:
        channel = await get_or_fetch_channel(bot, config.LATE_PLATE_CHANNEL_ID)
        if channel:
            return channel

    target_guilds: list[discord.Guild] = []
    if guild:
        target_guilds.append(guild)
    elif config.GUILD_ID:
        g = bot.get_guild(config.GUILD_ID)
        if g:
            target_guilds.append(g)
    else:
        target_guilds.extend(bot.guilds)

    for g in target_guilds:
        channel = discord.utils.get(g.text_channels, name="late-plates")
        if channel:
            return channel
    return None


async def resolve_requester_line(
    bot: commands.Bot, guild: discord.Guild | None, row
) -> str:
    """Formats a single late plate list entry using DB first name (Discord username fallback) and dietary restrictions."""
    first_name = (row["first_name"] or "").strip() if "first_name" in row.keys() else ""
    if first_name:
        display_name = first_name
    else:
        uid = int(row["uid"])
        user = guild.get_member(uid) if guild else None
        if user is None:
            user = bot.get_user(uid)
        if user is None:
            try:
                user = await bot.fetch_user(uid)
            except discord.HTTPException:
                user = None
        display_name = user.name if user else f"User {uid}"

    restrictions = (row["dietary_restrictions"] or "").strip() if "dietary_restrictions" in row.keys() else ""
    if restrictions:
        return f"- {display_name} ({restrictions})"
    return f"- {display_name}"


class LatePlateView(PaginatedDashboardView):
    """Persistent dashboard allowing housemates to add or remove a day-of late plate request."""

    def __init__(self, bot: commands.Bot):
        super().__init__(bot=bot, per_page=20, manager_only=False, timeout=None)

    async def build_embed(self, interaction: discord.Interaction | None = None) -> discord.Embed:
        dt = now_local()
        today_str = dt.date().isoformat()
        date_label = format_plate_date(dt)
        title = f"🍽️ Request a late plate for {date_label}"

        if not is_late_plate_day(dt):
            self.paginate([])
            embed = discord.Embed(
                title=title,
                description=(
                    "There are no late plates on **Thursday**, **Friday**, or **Saturday**.\n"
                    "Requests reopen on **Sunday**."
                ),
                color=discord.Color.light_grey(),
                timestamp=dt,
            )
            embed.set_footer(text="Available Sun–Wed until 6:30 PM ET")
            return embed

        if not is_requests_open(dt):
            self.paginate([])
            embed = discord.Embed(
                title=title,
                description=(
                    f"Late plate requests for **{date_label}** closed at **6:30 PM**.\n"
                    "Today's list has been posted."
                ),
                color=discord.Color.orange(),
                timestamp=dt,
            )
            embed.set_footer(text="Requests reopen tomorrow at midnight (Sun–Wed)")
            return embed

        requests = await self.bot.db.get_late_plate_requests(today_str)
        chunk, total_pages = self.paginate(requests)

        guild = (
            (interaction.guild if interaction else None)
            or (self.bot.get_guild(config.GUILD_ID) if config.GUILD_ID else None)
        )

        if not requests:
            list_block = "*No late plates requested yet.*"
        else:
            lines = [await resolve_requester_line(self.bot, guild, r) for r in chunk]
            list_block = "\n".join(lines)

        embed = discord.Embed(
            title=title,
            description=(
                "Click **Request** to add your name or **Remove Request** to cancel before **6:30 PM**.\n\n"
                f"{list_block}"
            ),
            color=discord.Color.teal(),
            timestamp=dt,
        )
        embed.set_footer(
            text=f"Page {self.page + 1}/{total_pages} • {len(requests)} requested • Closes at 6:30 PM ET"
        )
        return embed

    async def _check_open_window(self, interaction: discord.Interaction) -> datetime | None:
        dt = now_local()
        if not is_late_plate_day(dt):
            new_embed = await self.build_embed(interaction)
            await interaction.response.edit_message(embed=new_embed, view=self)
            await interaction.followup.send(
                "❌ There are no late plates on Thursday, Friday, or Saturday.",
                ephemeral=True,
            )
            return None

        if not is_requests_open(dt):
            new_embed = await self.build_embed(interaction)
            await interaction.response.edit_message(embed=new_embed, view=self)
            await interaction.followup.send(
                "⏰ Late plate requests for today closed at **6:30 PM**.",
                ephemeral=True,
            )
            return None

        return dt

    @discord.ui.button(
        label="Request",
        style=discord.ButtonStyle.primary,
        emoji="🍽️",
        custom_id="lateplate_btn_request",
        row=0,
    )
    async def request_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        dt = await self._check_open_window(interaction)
        if not dt:
            return

        added = await self.bot.db.add_late_plate(
            user_id=interaction.user.id,
            request_date=dt.date().isoformat(),
            requested_at=dt.isoformat(),
        )
        new_embed = await self.build_embed(interaction)
        await interaction.response.edit_message(embed=new_embed, view=self)

        date_label = format_plate_date(dt)
        if added:
            await interaction.followup.send(
                f"✅ Added you to the late plate list for **{date_label}**.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"ℹ️ You already have a late plate requested for **{date_label}**. Click **Remove Request** to cancel.",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Remove Request",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="lateplate_btn_remove",
        row=0,
    )
    async def remove_request_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        dt = await self._check_open_window(interaction)
        if not dt:
            return

        removed = await self.bot.db.remove_late_plate(
            user_id=interaction.user.id,
            request_date=dt.date().isoformat(),
        )
        new_embed = await self.build_embed(interaction)
        await interaction.response.edit_message(embed=new_embed, view=self)

        date_label = format_plate_date(dt)
        if removed:
            await interaction.followup.send(
                f"🗑️ Removed your late plate request for **{date_label}**.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"ℹ️ You do not currently have a late plate request for **{date_label}**.",
                ephemeral=True,
            )

    @discord.ui.button(
        label="◀ Prev",
        style=discord.ButtonStyle.secondary,
        custom_id="lateplate_btn_prev",
        row=1,
    )
    async def prev_page_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn_page(interaction, -1)

    @discord.ui.button(
        label="Refresh",
        style=discord.ButtonStyle.secondary,
        emoji="🔄",
        custom_id="lateplate_btn_refresh",
        row=1,
    )
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._refresh_display(interaction)

    @discord.ui.button(
        label="Next ▶",
        style=discord.ButtonStyle.secondary,
        custom_id="lateplate_btn_next",
        row=1,
    )
    async def next_page_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn_page(interaction, 1)


class LatePlatesCog(commands.Cog):
    """Cog for managing daily late plate requests and 6:30 PM list dispatches."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.send_late_plate_list.start()
        self.refresh_daily_board.start()

    async def cog_unload(self):
        self.send_late_plate_list.cancel()
        self.refresh_daily_board.cancel()

    async def _update_persisted_board(self):
        """Refreshes the persisted late plate board message if one is tracked in the database."""
        record = await self.bot.db.get_dashboard_message(BOARD_STATE_KEY)
        if not record:
            return

        channel = await get_or_fetch_channel(self.bot, record["channel_id"])
        if not channel:
            return

        try:
            msg = await channel.fetch_message(record["message_id"])
        except discord.NotFound:
            await self.bot.db.delete_dashboard_message(BOARD_STATE_KEY)
            return
        except discord.HTTPException as e:
            logger.warning("Failed to fetch persisted late plate board message: %s", e)
            return

        view = LatePlateView(self.bot)
        embed = await view.build_embed()
        try:
            await msg.edit(embed=embed, view=view)
        except discord.HTTPException as e:
            logger.warning("Failed to update persisted late plate board message: %s", e)

    @app_commands.command(
        name="post_late_plates",
        description="Post the interactive late plate request board in #late-plates",
    )
    async def post_late_plates(self, interaction: discord.Interaction):
        if not (
            check_is_manager(interaction.user, interaction.guild)
            or check_is_food_steward(interaction.user, interaction.guild)
        ):
            await interaction.response.send_message(
                "⛔ **Restricted**: You must have the **Manager** or **Food Steward** role to use this command.",
                ephemeral=True,
            )
            return

        channel = await get_late_plate_channel(self.bot, interaction.guild)
        if not channel:
            await interaction.response.send_message(
                "❌ Could not find `#late-plates`. Configure `LATE_PLATE_CHANNEL_ID` or create a `#late-plates` channel.",
                ephemeral=True,
            )
            return

        view = LatePlateView(self.bot)
        embed = await view.build_embed(interaction)
        sent_msg = await post_dashboard_to_channel(
            interaction,
            channel.id,
            view,
            embed,
            f"✅ Late plate request board posted to {channel.mention}!",
        )
        if sent_msg:
            await self.bot.db.set_dashboard_message(BOARD_STATE_KEY, channel.id, sent_msg.id)

    @tasks.loop(time=dt_time(18, 30, tzinfo=TZ))
    async def send_late_plate_list(self):
        dt = now_local()
        if not is_late_plate_day(dt):
            return

        channel = await get_late_plate_channel(self.bot)
        if not channel:
            logger.warning("Skipping 6:30 PM late plate dispatch: #late-plates channel not found.")
            return

        today_str = dt.date().isoformat()
        date_label = format_plate_date(dt)
        requests = await self.bot.db.get_late_plate_requests(today_str)

        if not requests:
            await channel.send(f"No late plates requested for **{date_label}**.")
        else:
            guild = getattr(channel, "guild", None)
            lines = [await resolve_requester_line(self.bot, guild, r) for r in requests]
            header = f"**Late Plates for {date_label}:**"
            chunk_lines = [header]
            current_len = len(header)

            for line in lines:
                if current_len + 1 + len(line) > 1950:
                    await channel.send("\n".join(chunk_lines))
                    chunk_lines = [line]
                    current_len = len(line)
                else:
                    chunk_lines.append(line)
                    current_len += 1 + len(line)

            if chunk_lines:
                await channel.send("\n".join(chunk_lines))

        await self.bot.db.clear_late_plates()
        await self._update_persisted_board()

    @send_late_plate_list.before_loop
    async def before_send_late_plate_list(self):
        await self.bot.wait_until_ready()
        await self._update_persisted_board()

    @tasks.loop(time=dt_time(0, 0, tzinfo=TZ))
    async def refresh_daily_board(self):
        await self.bot.db.clear_late_plates()
        await self._update_persisted_board()

    @refresh_daily_board.before_loop
    async def before_refresh_daily_board(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(LatePlatesCog(bot))
