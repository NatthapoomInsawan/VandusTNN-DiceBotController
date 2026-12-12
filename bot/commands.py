"""Slash commands: /roll and /attack.

Every command body runs inside DiceCog._run_command, which turns any
exception into a coded, ephemeral Thai reply for the player plus one
technical entry in the bot log (shown in the controller's log box);
DiceCommandTree.on_error (bot/main.py) does the same for errors raised
before a body starts. Sheet reads run in a worker thread with a timeout,
after the interaction has been deferred, so a slow Google response can
neither block the bot nor run into Discord's 3-second reply limit.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands

from bot import dice as dice_module
from bot.errors import (
    CharacterNotFoundError,
    InvalidDiceCountError,
    InvalidDiceCountRangeError,
    InvalidDiceNotationError,
    InvalidDieSizeError,
    InvalidSkillAttributeError,
    InvalidWeaponAttributeError,
    SheetsTimeoutError,
    SkillNotFoundError,
    TooManyDiceError,
    UNEXPECTED_ERROR_CODE,
    WeaponNotFoundError,
)
from bot.models import ATTRIBUTE_NAMES, SkillOption, WeaponOption, normalize_attribute
from bot.reporting import (
    CommandContext,
    format_attack_success,
    format_error_log,
    format_reply_failure,
    format_roll_success,
    format_skill_success,
    format_user_error,
    format_warning,
)
from bot.sheets import SheetsClient, find_character, lookup_skill_value, require_skill_column
from bot.skill_cache import SkillCache
from bot.weapon_cache import WeaponCache

logger = logging.getLogger(__name__)

# Overall limit for one command's sheet read (the HTTP layer has its own
# per-request timeout too). After a defer Discord waits up to 15 minutes,
# so this only has to be short enough that a player isn't left waiting.
SHEETS_TIMEOUT_SECONDS = 15.0
# Autocomplete cannot be deferred: it must answer within Discord's 3 s.
AUTOCOMPLETE_TIMEOUT_SECONDS = 2.5
# After a failed autocomplete refresh, serve the cached list for this long
# before trying the sheet again (and logging again).
AUTOCOMPLETE_RETRY_SECONDS = 30.0

ROLL_TYPE_CHOICES = [
    app_commands.Choice(name="Normal", value="normal"),
    app_commands.Choice(name="ADV", value="adv"),
    app_commands.Choice(name="DIS", value="dis"),
]

ATTRIBUTE_CHOICES = [app_commands.Choice(name=a, value=a) for a in ATTRIBUTE_NAMES]

DICE_NOTATION_RE = re.compile(r"^(?:!dice\s+)?([+-]?\d+)\s*d\s*(\d+)\s*(.+)?$", re.IGNORECASE)
MODIFIER_RE = re.compile(r"^([+-]?\d+)(\[.*?\])?$", re.IGNORECASE)
DL_RE = re.compile(r"(?i)dl(\d+)", re.IGNORECASE)


def parse_dice_notation(notation: str) -> tuple[int, int, str | None]:
    """Parses NdM dice notation (e.g. "3d6") into (count, faces, description).

    Raises InvalidDiceNotationError for malformed input, InvalidDiceCountRangeError
    if count is outside MIN_DICE-MAX_DICE, and InvalidDieSizeError if faces isn't
    a supported size.
    """
    match = DICE_NOTATION_RE.match(notation.strip())
    if not match:
        raise InvalidDiceNotationError(notation)
    count, faces = int(match.group(1)), int(match.group(2))
    description = match.group(3)
    if not (dice_module.MIN_DICE <= count <= dice_module.MAX_DICE):
        raise InvalidDiceCountRangeError(count, dice_module.MIN_DICE, dice_module.MAX_DICE)
    if faces not in dice_module.SUPPORTED_FACES:
        raise InvalidDieSizeError(faces)
    return count, faces, description

def parse_modifier(modifier: str) -> tuple[int, str | None]:
    """Parses a dicepool modifier like "+3", "2", "-1", or "-2[text]".
    Returns (value, description).
    """
    match = MODIFIER_RE.match(modifier.strip())
    if not match:
        raise InvalidDiceNotationError(modifier)
    value = int(match.group(1))
    description = match.group(2)
    return value, description

def parse_dl(dl: str) -> int:
    match = DL_RE.match(dl)
    value = int(match.group(1)) if match else 0
    return value

def check_dice_count(num_dice: int) -> None:
    """For dice counts computed from the sheet."""
    if num_dice < dice_module.MIN_DICE:
        raise InvalidDiceCountError(num_dice)
    if num_dice > dice_module.MAX_DICE:
        raise TooManyDiceError(num_dice, dice_module.MAX_DICE)

def character_embed (title: str, description: str, portrait_url: str) -> discord.Embed:
    """Creates a Discord embed with the given title, description, and image URL."""
    embed = discord.Embed(title=title, description=description  )
    embed.set_thumbnail(url=portrait_url if portrait_url else None)
    return embed

def get_dl_success_format(sp: int, dl: int) -> tuple[str,str]:
    is_success = sp >= dl
    ep = sp - dl
    success_line = "Success" if is_success else "Failed"
    exceed_point_line = f"with `{ep}` **Exceed point!**" if ep > 0 else ''
    dl_line = f"**[DL{dl}]**"
    format_line = f"**{success_line}** {exceed_point_line}"
    return dl_line, format_line

# ---- error reporting (shared with the command tree's on_error) -------------


async def report_error(interaction: discord.Interaction, ctx: CommandContext, error: BaseException) -> None:
    """Logs one entry for the error and tells the player, ephemerally.
    Never raises."""
    try:
        logger.error(format_error_log(ctx, error))
    except Exception:
        logger.exception("ERROR %s %s: could not format the log entry for an error", UNEXPECTED_ERROR_CODE, ctx.command)
    try:
        text = format_user_error(error)
    except Exception:
        text = f"❌ [{UNEXPECTED_ERROR_CODE}]"
    await send_ephemeral(interaction, ctx, text)


async def send_ephemeral(interaction: discord.Interaction, ctx: CommandContext, text: str) -> None:
    """Sends a message only the player sees, whether or not the interaction
    was deferred. A failure to send is logged (E901), never raised."""
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(text, ephemeral=True)
            return
        # After defer() Discord shows a public "thinking..." message, and the
        # first followup edits that message in place, keeping it public even
        # with ephemeral=True. Delete it so the error arrives as a new,
        # ephemeral message instead.
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass
        await interaction.followup.send(text, ephemeral=True)
    except Exception as exc:
        logger.error(format_reply_failure(ctx, exc))


# ---- the cog ---------------------------------------------------------------


class DiceCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        sheets_client: SheetsClient,
        *,
        weapon_cache: WeaponCache | None = None,
        skill_cache: SkillCache | None = None,
        sheets_timeout: float = SHEETS_TIMEOUT_SECONDS,
        autocomplete_timeout: float = AUTOCOMPLETE_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.bot = bot
        self.sheets = sheets_client
        self.weapon_cache = weapon_cache if weapon_cache is not None else WeaponCache(clock=clock)
        self.skill_cache = skill_cache if skill_cache is not None else SkillCache(clock=clock) 
        self.sheets_timeout = sheets_timeout
        self.autocomplete_timeout = autocomplete_timeout
        self._clock = clock
        self._weapon_refresh_lock = asyncio.Lock()
        self._skill_refresh_lock = asyncio.Lock()
        self._autocomplete_retry_at = 0.0

    # ---- plumbing --------------------------------------------------------

    async def _call_sheets(self, fn: Callable[..., Any], *args: Any, timeout: float | None = None) -> Any:
        """Runs a blocking SheetsClient call in a worker thread, so the event
        loop keeps serving other players, with an overall timeout."""
        limit = self.sheets_timeout if timeout is None else timeout
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=limit)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise SheetsTimeoutError(limit) from exc

    async def _run_command(self, interaction: discord.Interaction, ctx: CommandContext, work: Awaitable[None]) -> None:
        try:
            await work
        except Exception as error:
            await report_error(interaction, ctx, error)

    async def warm_up(self) -> list[WeaponOption]:
        """Reads the weapon list once at startup: proves the sheet is
        reachable and fills the autocomplete cache."""
        weapons = await self._call_sheets(self.sheets.fetch_weapons)
        self.weapon_cache.store(weapons)
        return weapons

    # ---- /dice -------------------------------------------------------------

    @commands.hybrid_command(name="dice", description="ทอยลูกเต๋าระบบ SP")
    @app_commands.describe(
        dice="สัญกรณ์ลูกเต๋า เช่น 3d6, 2d8, 4d20คำอธิบาย",
        type="ประเภทการทอย (ไม่ระบุ = ใช้ประเภทปกติ)",
        modifier="ตัวปรับแต่งเต๋า (ไม่ระบุ = ไม่มี) เช่น +2, -1, +3[คำอธิบาย]",
        dl="difficulty level ระดับความยาก เช่น DL1, DL2"
    )
    @app_commands.choices(type=ROLL_TYPE_CHOICES)
    async def dice(
        self,
        interaction: commands.Context,
        dice: str | None = None,
        modifier: str | None = None,
        type: str = "normal",
        dl: str | None = None
    ):
        # Safely extract string values (handles both /roll Choice objects and !roll plain strings)
        type_val = type.value if isinstance(type, app_commands.Choice) else type
        modifier_val = modifier.value if isinstance(modifier, app_commands.Choice) else modifier
        dl_val = dl.value if isinstance(dl, app_commands.Choice) else dl

        # If triggered via "!roll" (interaction.interaction is None), auto-sort misplaced arguments!
        if interaction.interaction is None:
            valid_types = {c.value.lower(): c.value for c in ROLL_TYPE_CHOICES}

            # Gather whatever arguments the user actually typed
            raw_args = [arg for arg in (dice, type_val, modifier_val, dl_val) if arg is not None]

            dice = modifier_val = dl_val = None

            for arg in raw_args:
                low = arg.lower()
                if low in valid_types:
                    type_val = valid_types[low]
                elif dice is None and DICE_NOTATION_RE.match(arg):
                    dice = arg
                elif modifier_val is None and MODIFIER_RE.match(arg):
                    modifier_val = arg
                elif dl_val is None and DL_RE.match(arg):
                    dl_val = arg

        ctx = CommandContext("/roll", interaction.author.name)
        ctx.add(type=type_val, notation=dice, modifier=modifier_val)
        await self._run_command(interaction, ctx, self._dice(interaction, ctx, type_val, dice, modifier_val, dl_val))

    async def _dice(
        self,
        interaction: commands.Context,
        ctx: CommandContext,
        roll_type: str,
        notation: str | None,
        modifier_notation: str | None = None,
        dl: str | None = None
    ) -> None:
        # Input checks need no sheet, so they answer at once (ephemeral)
        # without a defer.

        num_dice, faces = 6, 6
        dice_description = None

        if notation is not None:
            num_dice, faces, dice_description = parse_dice_notation(notation)

        mod_dice = None
        mod_description = None
        if modifier_notation is not None:
            # Parse the modifier notation (e.g., "+2", "-1") and adjust num_dice accordingly
            mod_dice, mod_description = parse_modifier(modifier_notation)
            if mod_dice is None:
                raise InvalidDiceNotationError(f"Invalid modifier: {modifier_notation}")
            else:
                num_dice += mod_dice

        dl_value = 0
        if dl is not None:
            dl_value = parse_dl(dl)

        await interaction.defer()

        character = None

        ctx.add(dice=f"{num_dice}d{faces}{dice_description}{mod_description}")
        check_dice_count(num_dice)

        rolls, sp = dice_module.roll_dice(num_dice, roll_type, faces)
        roll_line = dice_module.format_roll_line(roll_type, num_dice, rolls, faces, dice_description=dice_description, mod_description=mod_description, mod_dice=mod_dice)

        dl_line, success_line = get_dl_success_format(sp , dl_value) if dl_value != 0 else ('', '')

        await interaction.send(f"{dl_line}\n{roll_line}\n**SP**: `{sp}` {success_line}")
        logger.info(
            format_roll_success(
                ctx.user,
                char_name=character.name if character is not None else None,
                attribute=None,
                num_dice=num_dice,
                faces=faces,
                roll_type=roll_type,
                sp=sp,
                dl=dl_value,
                modifiers=mod_dice,
                dice_description=dice_description,
                mod_description=mod_description,
            )
        )

    # ---- /attribute -------------------------------------------------------------

    @commands.hybrid_command(name="attribute", description="ทอยค่า attribute ตัวละคร")
    @app_commands.describe(
        attribute="attribute ที่ใช้",
        type="ประเภทการทอย (ไม่ระบุ = ใช้ประเภทปกติ)",
        modifier="ตัวปรับแต่งเต๋า (ไม่ระบุ = ไม่มี) เช่น +2, -1, +3[คำอธิบาย]",
        dl="difficulty level ระดับความยาก เช่น DL1, DL2"
    )
    @app_commands.choices(type=ROLL_TYPE_CHOICES, attribute=ATTRIBUTE_CHOICES)
    async def attribute(
        self,
        interaction: commands.Context,
        attribute: str | None = None,
        type: str = "normal",
        modifier: str | None = None,
        dl: str | None = None,
    ):
        # Safely extract string values (handles both /roll Choice objects and !roll plain strings)
        attr_val = attribute.value if isinstance(attribute, app_commands.Choice) else attribute
        type_val = type.value if isinstance(type, app_commands.Choice) else type
        modifier_val = modifier.value if isinstance(modifier, app_commands.Choice) else modifier
        dl_val = dl.value if isinstance(dl, app_commands.Choice) else dl

        # If triggered via "!roll" (interaction.interaction is None), auto-sort misplaced arguments!
        if interaction.interaction is None:
            valid_attrs = {c.value.lower(): c.value for c in ATTRIBUTE_CHOICES}
            valid_types = {c.value.lower(): c.value for c in ROLL_TYPE_CHOICES}

            # Gather whatever arguments the user actually typed
            raw_args = [arg for arg in (attr_val, type_val, modifier_val, dl_val) if arg is not None]

            type_val = "normal"
            attr_val = modifier_val = dl_val = None

            for arg in raw_args:
                low = arg.lower()
                if low in valid_attrs:
                    attr_val = valid_attrs[low]
                elif low in valid_types:
                    type_val = valid_types[low]
                elif modifier_val is None and MODIFIER_RE.match(arg):
                    modifier_val = arg
                elif dl_val is None and DL_RE.match(arg):
                    dl_val = arg

        ctx = CommandContext("/attribute", interaction.author.name)
        ctx.add(attr=attr_val, type=type_val, modifier=modifier_val)
        await self._run_command(interaction, ctx, self._attribute(interaction, ctx, type_val, attr_val, modifier_val, dl_val))

    async def _attribute(
        self,
        interaction: commands.Context,
        ctx: CommandContext,
        roll_type: str,
        attribute: str | None,
        modifier: str | None = None,
        dl: str | None = None,
    ) -> None:
        # Input checks need no sheet, so they answer at once (ephemeral)
        # without a defer.
        num_dice, faces = 6, 6

        await interaction.defer()

        character = None

        if attribute is not None:
            character = await self._call_sheets(self.sheets.load_character, ctx.user)
            attribute = normalize_attribute(attribute)
            ctx.add(char=character.char_id, name=character.name)
            num_dice = character.attribute_value(attribute)


        mod_dice = None
        mod_description = None
        if modifier is not None:
            mod_dice, mod_description = parse_modifier(modifier)
            if mod_dice is None:
                raise InvalidDiceNotationError(f"Invalid modifier: {modifier}")
            else:
                num_dice += mod_dice

        dl_value = 0
        if dl is not None:
            dl_value = parse_dl(dl)

        ctx.add(dice=f"{num_dice}d{faces}")
        check_dice_count(num_dice)

        rolls, sp = dice_module.roll_dice(num_dice, roll_type, faces)
        roll_line = dice_module.format_roll_line(roll_type, num_dice, rolls, faces, mod_description=mod_description, mod_dice=mod_dice)

        dl_line, success_line = get_dl_success_format(sp , dl_value) if dl_value != 0 else ('', '')

        title = f"**{character.name}**'s **{attribute}** check"
        message = f"{dl_line}\n{roll_line}\n**SP**: `{sp}` {success_line}"

        embed = character_embed(title=title, description=message, portrait_url=character.portrait)
        await interaction.send(embed=embed)
        
        logger.info(
            format_roll_success(
                ctx.user,
                char_name=character.name if character is not None else None,
                attribute=attribute,
                num_dice=num_dice,
                faces=faces,
                roll_type=roll_type,
                sp=sp,
                dl=dl
            )
        )

    # ---- /attack -----------------------------------------------------------

    @commands.hybrid_command(name="attack", description="โจมตีด้วยอาวุธ")
    @app_commands.describe(
        weapon="เลือกอาวุธ", 
        type="ประเภทการทอย (ไม่ระบุ = ใช้ประเภทปกติ)", 
        support_skill="ทักษะสนับสนุน (ไม่ระบุ = ไม่มี)",
        modifier="ตัวปรับแต่งเต๋า (ไม่ระบุ = ไม่มี) เช่น +2, -1, +3[คำอธิบาย]",
        dl="difficulty level ระดับความยาก เช่น DL1, DL2"
        )
    @app_commands.choices(type=ROLL_TYPE_CHOICES)
    async def attack(
        self,
        interaction: commands.Context,
        weapon: str,
        type: str = "normal",
        support_skill: str = None,
        modifier: str | None = None,
        dl: str | None = None,
    ):
        # Safely extract string values (handles both /roll Choice objects and !roll plain strings)
        type_val = type.value if isinstance(type, app_commands.Choice) else type
        weapon_val = weapon.value if isinstance(weapon, app_commands.Choice) else weapon
        support_skill_val = support_skill.value if isinstance(support_skill, app_commands.Choice) else support_skill
        modifier_val = modifier.value if isinstance(modifier, app_commands.Choice) else modifier
        dl_val = dl.value if isinstance(dl, app_commands.Choice) else dl

        # If triggered via "!roll" (interaction.interaction is None), auto-sort misplaced arguments!
        if interaction.interaction is None:
            valid_types = {c.value.lower(): c.value for c in ROLL_TYPE_CHOICES}
            weapons = await self._weapons_for_autocomplete(interaction.author.name)
            support_skills = await self._skills_for_autocomplete(interaction.author.name)

            valid_weapons = {w.display_name.lower(): w.display_name for w in weapons}
            valid_support_skills = {s.display_name.lower(): s.display_name for s in support_skills}

            # Gather whatever arguments the user actually typed
            raw_args = [arg for arg in (weapon_val, type_val, support_skill_val, modifier_val, dl_val) if arg is not None]

            # remove the default weapon value to allow for auto-sorting
            type_val = "normal"
            weapon_val = support_skill_val = modifier_val = dl_val = None

            for arg in raw_args:
                low = arg.lower()
                if low in valid_types:
                    type_val = valid_types[low]
                elif low in valid_weapons:
                    weapon_val = valid_weapons[low]
                elif weapon_val is None:
                    weapon_val = arg
                elif low in valid_support_skills:
                    support_skill_val = valid_support_skills[low]
                elif modifier_val is None and MODIFIER_RE.match(arg):
                    modifier_val = arg
                elif dl_val is None and DL_RE.match(arg):
                    dl_val = arg

        ctx = CommandContext("/attack", interaction.author.name)
        ctx.add(weapon=weapon_val, type=type_val, support_skill=support_skill_val, modifier=modifier_val)
        await self._run_command(interaction, ctx, self._attack(interaction, ctx, weapon_val, type_val, support_skill_val, modifier_val, dl_val))

    async def _attack(
        self,
        interaction: commands.Context,
        ctx: CommandContext,
        weapon_name: str,
        roll_type: str,
        support_skill: str | None = None,
        modifier: str | None = None,
        dl: str | None = None
    ) -> None:
        await interaction.defer()

        # One request for all three tabs; it also refreshes the weapon cache.
        data = await self._call_sheets(self.sheets.load_attack_data)
        skill_data = await self._call_sheets(self.sheets.load_skill_data)
        self.weapon_cache.store(data.weapons)

        if support_skill is not None:
            support_skill_obj = next((s for s in skill_data.skills if s.display_name.lower() == support_skill.lower()), None)
            if support_skill_obj is None:
                raise SkillNotFoundError(support_skill, support_skill, type="Skill Info")
            ctx.add(support_skill=support_skill_obj.display_name)

        weapon = next((w for w in data.weapons if w.display_name == weapon_name), None)
        if weapon is None:
            raise WeaponNotFoundError(weapon_name)
        ctx.add(weapon=weapon.display_name, skill=weapon.skill, attr=weapon.attribute)

        # Weapon setup problems first: they fail for every player alike.
        attribute = normalize_attribute(weapon.attribute)
        if attribute is None:
            raise InvalidWeaponAttributeError(weapon.display_name, weapon.attribute)
        require_skill_column(data.player_skill, weapon.skill, weapon.display_name)

        character = find_character(data.final_sum, ctx.user)
        if character is None:
            raise CharacterNotFoundError(ctx.user)
        ctx.add(char=character.char_id, name=character.name)

        mod_description = None
        if modifier is not None:
            mod_dice, mod_description = parse_modifier(modifier)
            if mod_dice is None:
                raise InvalidDiceNotationError(f"Invalid modifier: {modifier}")

        dl_value = 0
        if dl is not None:
            dl_value = parse_dl(dl)

        attribute_value = character.attribute_value(attribute)
        skill_value = lookup_skill_value(data.player_skill, character, weapon.skill)
        support_skill_value = lookup_skill_value(data.player_skill, character, support_skill_obj.skill) if support_skill is not None else 0
        
        modifier_value = mod_dice if modifier is not None else 0
        num_dice = attribute_value + skill_value + support_skill_value + modifier_value
        ctx.add(dice=f"{num_dice}d6")
        check_dice_count(num_dice)


        support_skill_title = f"with **{support_skill_obj.skill}**" if support_skill is not None else ""
        support_skill_text = f"+ {support_skill_value} [{support_skill_obj.skill}]" if support_skill is not None else ""

        mod_sign = dice_module.get_sign(modifier_value)
        mod_description = mod_description if mod_description is not None else ""
        modifier_text = f"{mod_sign} {abs(modifier_value)} {mod_description} " if modifier is not None else ""
        
        rolls, sp = dice_module.roll_dice(num_dice, roll_type)
        roll_line = dice_module.format_roll_line(roll_type, num_dice, rolls, 6)

        dl_line, success_line = get_dl_success_format(sp , dl_value) if dl_value != 0 else ('', '')

        title = f"**{character.name}** use **{weapon.display_name}** {support_skill_title}"
        breakdown = f"**Dice**: {skill_value} [{weapon.skill}] +  {attribute_value} [{attribute}] {support_skill_text} {modifier_text} = `{num_dice}d6`"
        message = (
            f"{dl_line}\n"
            f"{breakdown}\n"
            f"{roll_line}\n"
            f"**SP**: `{sp}` {success_line}"
        )

        embed = character_embed(title=title, description=message, portrait_url=character.portrait)
        await interaction.send(embed=embed)

        logger.info(
            format_attack_success(
                ctx.user,
                char_name=character.name,
                weapon=weapon.display_name,
                num_dice=num_dice,
                roll_type=roll_type,
                sp=sp,
                dl=dl_value
            )
        )

    @attack.autocomplete("weapon")
    async def weapon_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            weapons = await self._weapons_for_autocomplete(interaction.user.name)
            current_lower = current.lower()
            matches = [w for w in weapons if current_lower in w.display_name.lower()]
            return [app_commands.Choice(name=w.display_name, value=w.display_name) for w in matches[:25]]
        except Exception as error:
            ctx = CommandContext("/attack autocomplete", getattr(interaction.user, "name", None))
            logger.warning(format_warning(ctx, error, "returned no suggestions"))
            return []

    async def _weapons_for_autocomplete(self, username: str) -> list[WeaponOption]:
        cached = self.weapon_cache.fresh()
        if cached is not None:
            return cached
        if self._clock() < self._autocomplete_retry_at:
            return self.weapon_cache.stale() or []
        # One refresh at a time; keystrokes that arrive meanwhile wait for it.
        async with self._weapon_refresh_lock:
            cached = self.weapon_cache.fresh()
            if cached is not None:
                return cached
            try:
                weapons = await self._call_sheets(self.sheets.fetch_weapons, timeout=self.autocomplete_timeout)
            except Exception as error:
                self._autocomplete_retry_at = self._clock() + AUTOCOMPLETE_RETRY_SECONDS
                stale = self.weapon_cache.stale() or []
                logger.warning(
                    format_warning(
                        CommandContext("/attack autocomplete", username),
                        error,
                        f"showing {len(stale)} cached weapons; next sheet try in {AUTOCOMPLETE_RETRY_SECONDS:g} s",
                    )
                )
                return stale
            self.weapon_cache.store(weapons)
            return weapons


# ---- /skill -----------------------------------------------------------

    @commands.hybrid_command(name="skill", description="ใช้ทักษะตัวละคร")
    @app_commands.describe(
        skill="เลือกทักษะ", 
        type="ประเภทการทอย (ไม่ระบุ = ใช้ประเภทปกติ)", 
        support_skill="ทักษะสนับสนุน (ไม่ระบุ = ไม่มี)", 
        override_attribute="สเตตัสที่ใช้แทนทักษะ (ไม่ระบุ = ใช้สเตตัสตามทักษะ)",
        modifier="ตัวปรับแต่งเต๋า (ไม่ระบุ = ไม่มี) เช่น +2, -1, +3[คำอธิบาย]",
        dl="difficulty level ระดับความยาก เช่น DL1, DL2",
    )
    @app_commands.choices(type=ROLL_TYPE_CHOICES)
    async def skill(
        self,
        interaction: commands.Context,
        skill: str,
        type: str = "normal",
        support_skill: str = None,
        override_attribute: str = None,
        modifier: str | None = None,
        dl: str | None = None,
    ):
        # Safely extract string values (handles both /roll Choice objects and !roll plain strings)
        type_val = type.value if isinstance(type, app_commands.Choice) else type
        skill_val = skill.value if isinstance(skill, app_commands.Choice) else skill
        support_skill_val = support_skill.value if isinstance(support_skill, app_commands.Choice) else support_skill
        override_attribute_val = override_attribute.value if isinstance(override_attribute, app_commands.Choice) else override_attribute
        modifier_val = modifier.value if isinstance(modifier, app_commands.Choice) else modifier
        dl_val = dl.value if isinstance(dl, app_commands.Choice) else dl

        # If triggered via "!roll" (interaction.interaction is None), auto-sort misplaced arguments!
        if interaction.interaction is None:
            valid_attrs = {c.value.lower(): c.value for c in ATTRIBUTE_CHOICES}
            valid_types = {c.value.lower(): c.value for c in ROLL_TYPE_CHOICES}
            skills = await self._skills_for_autocomplete(interaction.author.name)
            valid_skills = {s.display_name.lower(): s.display_name for s in skills}
        
            # Gather whatever arguments the user actually typed
            raw_args = [arg for arg in (skill_val, type_val, support_skill_val, override_attribute_val, modifier_val, dl_val) if arg is not None]

            # remove the default weapon value to allow for auto-sorting
            type_val = "normal"
            skill_val = support_skill_val = override_attribute_val = modifier_val = dl_val = None

            for arg in raw_args:
                low = arg.lower()
                if low in valid_types:
                    type_val = valid_types[low]
                elif low in valid_attrs:
                    override_attribute_val = valid_attrs[low]
                elif low in valid_skills:
                    if skill_val is None:
                        skill_val = valid_skills[low]
                    elif support_skill_val is None:
                        support_skill_val = valid_skills[low]
                elif skill_val is None:
                    skill_val = arg
                elif modifier_val is None and MODIFIER_RE.match(arg):
                    modifier_val = arg
                elif dl_val is None and DL_RE.match(arg):
                    dl_val = arg

        ctx = CommandContext("/skill", interaction.author.name)
        ctx.add(skill=skill_val, type=type_val, override_attribute=override_attribute_val, support_skill=support_skill_val, modifier=modifier_val)
        await self._run_command(interaction, ctx, self._skill(interaction, ctx, skill_val, type_val, override_attribute_val, support_skill_val, modifier_val, dl_val))

    async def _skill(
        self,
        interaction: commands.Context,
        ctx: CommandContext,
        skill_name: str,
        roll_type: str,
        override_attribute: str | None = None,
        support_skill: str | None = None,
        modifier: str | None = None,
        dl: str | None = None,
    ) -> None:
        await interaction.defer()

        # One request for all three tabs; it also refreshes the weapon cache.
        data = await self._call_sheets(self.sheets.load_skill_data)
        # self.weapon_cache.store(data.skills)

        skill = next((s for s in data.skills if s.display_name.lower() == skill_name.lower()), None)
        if skill is None:
            raise SkillNotFoundError(skill_name, skill_name, type="Skill Info")

        if support_skill is not None:
            support_skill_obj = next((s for s in data.skills if s.display_name.lower() == support_skill.lower()), None)
            if support_skill_obj is None:
                raise SkillNotFoundError(support_skill, support_skill, type="Skill Info")
            ctx.add(support_skill=support_skill_obj.display_name)
        
        ctx.add(skill=skill.display_name, type=roll_type)

        # Skill setup problems first: they fail for every player alike.
        attribute = normalize_attribute(override_attribute) if override_attribute is not None else normalize_attribute(skill.attribute)
        if attribute is None:
            raise InvalidSkillAttributeError(skill.display_name, skill.attribute)
        require_skill_column(data.player_skill, skill.skill, type="Player Skill")

        character = find_character(data.final_sum, ctx.user)
        if character is None:
            raise CharacterNotFoundError(ctx.user)
        ctx.add(char=character.char_id, name=character.name)

        mod_description = None
        if modifier is not None:
            mod_dice, mod_description = parse_modifier(modifier)
            if mod_dice is None:
                raise InvalidDiceNotationError(f"Invalid modifier: {modifier}")
        
        dl_value = 0
        if dl is not None:
            dl_value = parse_dl(dl)

        attribute_value = character.attribute_value(attribute)
        skill_value = lookup_skill_value(data.player_skill, character, skill.skill)
        support_skill_value = lookup_skill_value(data.player_skill, character, support_skill_obj.skill) if support_skill is not None else 0
        modifier_value = mod_dice if modifier is not None else 0
        num_dice = attribute_value + skill_value + support_skill_value + modifier_value
        ctx.add(dice=f"{num_dice}d6")
        check_dice_count(num_dice)

        rolls, sp = dice_module.roll_dice(num_dice, roll_type)
        roll_line = dice_module.format_roll_line(roll_type, num_dice, rolls)

        support_skill_title = f"with **{support_skill_obj.skill}**" if support_skill is not None else ""
        support_skill_text = f"+ {support_skill_value} [{support_skill_obj.skill}]" if support_skill is not None else ""

        override_text = f"**(override)**" if override_attribute is not None else ""

        mod_sign = dice_module.get_sign(modifier_value)
        mod_description = mod_description if mod_description is not None else ""
        modifier_text = f"{mod_sign} {abs(modifier_value)} {mod_description} " if modifier is not None else ""

        dl_line, success_line = get_dl_success_format(sp , dl_value) if dl_value != 0 else ('', '')

        title = f"**{character.name}** use **{skill.display_name}** {support_skill_title}\n"
        breakdown = f"{attribute_value} [{attribute}] {override_text}+ {skill_value} [{skill.skill}] {support_skill_text} {modifier_text} = `{num_dice}d6`"
        message = (
            f"{dl_line}\n"
            f"**Dice**: {breakdown}\n"
            f"{roll_line}\n"
            f"**SP**: `{sp}` {success_line}"
        )

        embed = character_embed(title=title, description=message, portrait_url=character.portrait)
        await interaction.send(embed=embed)

        logger.info(
            format_skill_success(
                ctx.user,
                char_name=character.name,
                skill=skill.display_name,
                num_dice=num_dice,
                roll_type=roll_type,
                sp=sp,
                dl=dl_value
            )
        )

    @skill.autocomplete("skill")
    @skill.autocomplete("support_skill")
    @attack.autocomplete("support_skill")
    async def skill_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            skills = await self._skills_for_autocomplete(interaction.user.name)
            current_lower = current.lower()
            matches = [s for s in skills if current_lower in s.display_name.lower()]
            return [app_commands.Choice(name=s.display_name, value=s.display_name) for s in matches[:25]]
        except Exception as error:
            ctx = CommandContext("/skill autocomplete", getattr(interaction.user, "name", None))
            logger.warning(format_warning(ctx, error, "returned no suggestions"))
            return []
    
    async def _skills_for_autocomplete(self, username: str) -> list[SkillOption]:
            cached = self.skill_cache.fresh()
            if cached is not None:
                return cached
            if self._clock() < self._autocomplete_retry_at:
                return self.skill_cache.stale() or []
            # One refresh at a time; keystrokes that arrive meanwhile wait for it.
            async with self._skill_refresh_lock:
                cached = self.skill_cache.fresh()
                if cached is not None:
                    return cached
                try:
                    skills = await self._call_sheets(self.sheets.fetch_skills, timeout=self.autocomplete_timeout)
                except Exception as error:
                    self._autocomplete_retry_at = self._clock() + AUTOCOMPLETE_RETRY_SECONDS
                    stale = self.skill_cache.stale() or []
                    logger.warning(
                        format_warning(
                            CommandContext("/skill autocomplete", username),
                            error,
                            f"showing {len(stale)} cached skills; next sheet try in {AUTOCOMPLETE_RETRY_SECONDS:g} s",
                        )
                    )
                    return stale
                self.skill_cache.store(skills)
                return skills

    @skill.autocomplete("override_attribute")
    async def attribute_autocomplete(
            self, interaction: discord.Interaction, current: str
            ) -> list[app_commands.Choice[str]]:
                try:
                    attributes = [app_commands.Choice(name=a, value=a) for a in ATTRIBUTE_NAMES]
                    current_lower = current.lower()
                    matches = [a for a in attributes if current_lower in a.value.lower()]
                    return [app_commands.Choice(name=s.value, value=s.value) for s in matches[:25]]
                except Exception as error:
                    ctx = CommandContext("/skill autocomplete", getattr(interaction.user, "name", None))
                    logger.warning(format_warning(ctx, error, "returned no suggestions"))
                    return []


async def setup_commands(bot: commands.Bot, sheets_client: SheetsClient) -> DiceCog:
    cog = DiceCog(bot, sheets_client)
    await bot.add_cog(cog)
    return cog
