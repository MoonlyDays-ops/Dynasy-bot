"""DYNASTY FAMILY: work-off of in-game warns, manual evidence review.

Uses the same SQLite connection as other subsystems and no background jobs.
Screenshots are reposted to the private review channel so they remain there.
"""
from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
import re
from datetime import datetime, timezone

import discord

LOG = logging.getLogger("dynasty.warns")
PURPLE = discord.Color.from_rgb(109, 88, 179)
GREEN = discord.Color.green()
RED = discord.Color.red()
MAX_FILE_SIZE = 8 * 1024 * 1024


from warn_storage import (init_warn_storage, get_settings, update_settings, role_ids,
                          create_report, attach_report, remove_unpublished_report, by_message, decide)


def authorized(member: discord.Member, cfg) -> bool:
    if member.guild_permissions.administrator:
        return True
    roles = role_ids(cfg["reviewer_role_ids"])
    return bool(roles & {r.id for r in member.roles})


async def configure_review_permissions(bot,guild,selected_channel=None):
    cfg=get_settings(bot.db,guild.id)
    channel=selected_channel or (guild.get_channel(cfg["review_channel_id"]) if cfg["review_channel_id"] else None)
    if not isinstance(channel,discord.TextChannel): return False
    try:
        await channel.set_permissions(guild.default_role,view_channel=False,
                                      reason="DYNASTY: закрытый канал проверки варнов")
        me=guild.me or await guild.fetch_member(bot.user.id)
        await channel.set_permissions(me,view_channel=True,send_messages=True,read_message_history=True,
                                embed_links=True,attach_files=True,manage_messages=True,
                                reason="DYNASTY: доступ бота к проверке")
        for role_id in role_ids(cfg["reviewer_role_ids"]):
            role=guild.get_role(role_id)
            if role:
                await channel.set_permissions(role,view_channel=True,send_messages=True,
                                              read_message_history=True,
                                              reason="DYNASTY: модераторы варнов")
        return True
    except discord.HTTPException:
        LOG.exception("Cannot apply warn review channel permissions")
        return False


def safe(s,limit=800):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(s)))[:limit]


def warn_embed(row):
    status={"pending":"⏳ Ожидает проверки","approved":"✅ Одобрено","rejected":"❌ Отклонено"}[row["status"]]
    color={"pending":PURPLE,"approved":GREEN,"rejected":RED}[row["status"]]
    e=discord.Embed(title=f"⚠️ DYNASTY • Отработка варна #{row['id']}",color=color,
                    description=f"**Статус:** {status}\n**Участник:** <@{row['author_id']}>\n"
                    f"**Кто выдал:** <@{row['issuer_id']}>\n"
                    f"**Причина варна:** {safe(row['reason'],900)}\n"
                    f"**Дата получения:** {safe(row['warned_on'])}")
    if row["proof_url"]:
        e.add_field(name="Доказательства",value="Скриншот прикреплён к этому сообщению",inline=False)
    if row["reviewer_id"]:
        e.add_field(name="Решение",value=f"**Проверил:** <@{row['reviewer_id']}>\n"
                    f"**Причина/комментарий:** {safe(row['decision_reason'] or 'Без комментария')}",inline=False)
    e.set_footer(text="Решение руководства по отчёту; игровые варны бот не удаляет автоматически")
    return e


async def respond(i, text, **kwargs):
    if i.response.is_done():
        await i.followup.send(text,ephemeral=True,**kwargs)
    else:
        await i.response.send_message(text,ephemeral=True,**kwargs)


class ModalTextInput(discord.ui.TextInput):
    """TextInput without the forbidden nested `label` key in discord.py 2.7.1.

    discord.py 2.7.1's low-level components.TextInput.to_dict() *always*
    emits ``"label": None``. Discord API rejects even that null-valued key
    when the input is wrapped in discord.ui.Label (error 50035).

    Keep the fix scoped to Label-wrapped inputs in WARN modals. Do not patch
    the discord.py library or the global TextInput class.
    """

    def to_component_dict(self):
        data = super().to_component_dict()
        data.pop("label", None)
        return data


class WarnModal(discord.ui.Modal):
    """Issuer chosen from role-filtered selector in the preceding UI."""
    def __init__(self,bot,issuer_id:int):
        super().__init__(title="DYNASTY • Отработка варна",timeout=600)
        self.bot=bot
        self.issuer_id=issuer_id
        # ModalTextInput strips `label` from the actual outgoing JSON payload.
        self.reason=ModalTextInput(max_length=800,
                          style=discord.TextStyle.paragraph)
        self.when=ModalTextInput(
                          placeholder="Например: 05.12.2026",max_length=10,min_length=10)
        self.upload=discord.ui.FileUpload(required=True,min_values=1,max_values=1)
        self.add_item(discord.ui.Label(text="Причина получения варна",component=self.reason))
        self.add_item(discord.ui.Label(text="Дата варна (ДД.ММ.ГГГГ)",component=self.when))
        self.add_item(discord.ui.Label(text="Скриншот доказательств с компьютера",component=self.upload))

    async def on_submit(self,i:discord.Interaction):
        if i.guild is None or not isinstance(i.user,discord.Member):
            return await respond(i,"Форма доступна только на сервере.")
        cfg=get_settings(self.bot.db,i.guild.id)
        valid_roles=role_ids(cfg["issuer_role_ids"])
        issuer=i.guild.get_member(self.issuer_id)
        if not issuer or not any(r.id in valid_roles for r in issuer.roles):
            return await respond(i,"Указанный выдавший варн больше не имеет необходимой роли.")
        try:
            date=datetime.strptime(str(self.when.value).strip(),"%d.%m.%Y").date()
            if date>datetime.now(timezone.utc).date():
                raise ValueError()
        except ValueError:
            return await respond(i,"Некорректная дата. Формат ДД.ММ.ГГГГ, дата не может быть будущей.")
        if not self.upload.values:
            return await respond(i,"Приложите скриншот.")
        proof=self.upload.values[0]
        if proof.size>MAX_FILE_SIZE or not (proof.filename.lower().endswith((".png",".jpg",".jpeg",".webp"))):
            return await respond(i,"Прикрепите изображение PNG/JPG/WEBP размером до 8 МБ.")
        channel=i.guild.get_channel(cfg["review_channel_id"]) if cfg["review_channel_id"] else None
        if not isinstance(channel,discord.TextChannel):
            return await respond(i,"Канал проверки варнов ещё не настроен.")
        await i.response.defer(ephemeral=True,thinking=True)
        rid=create_report(self.bot.db,i.guild.id,i.user.id,self.issuer_id,str(self.reason.value),date.strftime("%d.%m.%Y"))
        try:
            # Re-upload into private staff channel; not just ephemeral CDN link.
            f=await proof.to_file()
            db_row=self.bot.db.conn.execute("SELECT * FROM warn_reports WHERE id=?",(rid,)).fetchone()
            embed=warn_embed(db_row)
            embed.set_image(url=f"attachment://{f.filename}")
            ping=i.guild.get_role(cfg["ping_role_id"]) if cfg["ping_role_id"] else None
            message=await channel.send(content=f"⚠️ Новая отработка варна! {ping.mention if ping else ''}",
                embed=embed,file=f,view=WarnReviewView(self.bot),
                allowed_mentions=discord.AllowedMentions(everyone=False,users=False,roles=[ping] if ping else False))
            attach_report(self.bot.db,rid,message.id,channel.id,message.attachments[0].url)
        except (discord.HTTPException,ValueError) as exc:
            remove_unpublished_report(self.bot.db,rid)
            LOG.exception("Warn report delivery failed")
            return await respond(i,f"Не удалось отправить отчёт. Проверьте права бота: {exc}")
        await respond(i,f"✅ Отработка варна #{rid} отправлена на рассмотрение.")


class IssuerSearchModal(discord.ui.Modal, title="Поиск выдавшего варн"):
    """Search with a fresh ephemeral response instead of editing a modal's parent.

    This is especially important when the parent selector was itself ephemeral.
    """

    def __init__(self, picker):
        super().__init__(timeout=300)
        self.picker = picker
        self.query = ModalTextInput(
            required=False,
            max_length=80,
            placeholder="Введите часть имени (или оставьте пустым)",
        )
        self.add_item(discord.ui.Label(
            text="Ник, имя Discord или ID сотрудника",
            component=self.query,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        # Respond immediately: building a new list can be slow on large guilds.
        await interaction.response.defer(ephemeral=True, thinking=True)
        search = str(self.query.value or "").strip().casefold()
        try:
            # Never reuse the same View on several messages: each search owns a View.
            new_picker = IssuerPicker(
                self.picker.bot, interaction.user.id, self.picker.guild, search=search
            )
            count = len(new_picker.issuers())
            if count:
                info = (
                    f"🔎 Найдено сотрудников: **{count}**. Выберите того, кто выдал варн."
                    if search else f"👥 Доступно сотрудников: **{count}**. Выберите выдавшего варн."
                )
            else:
                info = "❌ Сотрудники не найдены. Проверьте написание имени или сбросьте поиск."
            await respond(interaction, info, view=new_picker)
        except Exception:
            LOG.exception("WARN issuer search failed: guild=%s query=%r", interaction.guild_id, search)
            await respond(interaction, "Не удалось выполнить поиск. Попробуйте ещё раз или сообщите администрации.")

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        LOG.error("WARN search modal crashed", exc_info=(type(error), error, error.__traceback__))
        try:
            await respond(interaction, "Ошибка поиска. Проверьте журнал бота на хостинге.")
        except discord.HTTPException:
            LOG.exception("Unable to report search error to user")


class IssuerSelect(discord.ui.Select):
    def __init__(self, view):
        all_members = view.issuers()
        page_members = all_members[view.page * 25:(view.page + 1) * 25]
        super().__init__(
            placeholder=f"Кто выдал варн • страница {view.page + 1}",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=m.display_name[:90],
                    value=str(m.id),
                    description=f"Discord ID: {m.id}",
                )
                for m in page_members
            ],
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        picker = self.view
        member_id = int(self.values[0])
        # Do not repeatedly sort every guild member in a time-limited callback.
        member = picker.guild.get_member(member_id)
        valid_roles = role_ids(get_settings(picker.bot.db, picker.guild.id)["issuer_role_ids"])
        if (member is None or member.bot or member.id not in picker.visible_ids
                or not any(role.id in valid_roles for role in member.roles)):
            return await respond(interaction, "Сотрудник недоступен. Обновите список и попробуйте снова.")
        # A modal must be the FIRST response to the select interaction.
        await interaction.response.send_modal(WarnModal(picker.bot, member.id))


class IssuerPicker(discord.ui.View):
    def __init__(self, bot, user_id, guild, *, search=""):
        super().__init__(timeout=900)
        self.bot = bot
        self.user_id = user_id
        self.guild = guild
        self.page = 0
        self.search = search.strip().casefold()
        self.rebuild()

    def issuers(self):
        roles = role_ids(get_settings(self.bot.db, self.guild.id)["issuer_role_ids"])
        def matches(member):
            if not self.search:
                return True
            names = (
                member.display_name,
                member.name,
                getattr(member, "global_name", None),
                getattr(member, "nick", None),
                str(member.id),
            )
            return any(self.search in str(n).casefold() for n in names if n)

        return sorted(
            [m for m in self.guild.members
             if not m.bot and any(r.id in roles for r in m.roles) and matches(m)],
            key=lambda m: (m.display_name.casefold(), m.id),
        )

    def rebuild(self):
        self.clear_items()
        members = self.issuers()
        self.visible_ids = {m.id for m in members}
        max_page = max(0, (len(members) - 1) // 25)
        self.page = min(max(0, self.page), max_page)
        if members:
            self.add_item(IssuerSelect(self))

        prev = discord.ui.Button(label="◀ Назад", style=discord.ButtonStyle.secondary,
                                 disabled=self.page == 0, row=1)
        prev.callback = self.prev
        self.add_item(prev)
        next_button = discord.ui.Button(label="Вперёд ▶", style=discord.ButtonStyle.secondary,
                                        disabled=(self.page + 1) * 25 >= len(members), row=1)
        next_button.callback = self.next
        self.add_item(next_button)
        search_button = discord.ui.Button(label="🔎 Найти по имени",
                                          style=discord.ButtonStyle.primary, row=2)
        search_button.callback = self.search_name
        self.add_item(search_button)
        if self.search:
            reset_button = discord.ui.Button(label="Сбросить поиск",
                                             style=discord.ButtonStyle.secondary, row=2)
            reset_button.callback = self.clear_search
            self.add_item(reset_button)

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id or interaction.guild_id != self.guild.id:
            await respond(interaction, "Это меню другого участника. Откройте свою форму.")
            return False
        return True

    async def search_name(self, interaction: discord.Interaction):
        # send_modal must be the interaction's initial response (no defer here).
        await interaction.response.send_modal(IssuerSearchModal(self))

    async def prev(self, interaction: discord.Interaction):
        self.page = max(0, self.page - 1)
        self.rebuild()
        await interaction.response.edit_message(view=self)

    async def next(self, interaction: discord.Interaction):
        self.page += 1
        self.rebuild()
        await interaction.response.edit_message(view=self)

    async def clear_search(self, interaction: discord.Interaction):
        self.search = ""
        self.page = 0
        self.rebuild()
        await interaction.response.edit_message(
            content=f"👥 Доступно сотрудников: **{len(self.issuers())}**. Выберите выдавшего варн.",
            view=self,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        LOG.error("WARN issuer selector failed: item=%s user=%s", item, interaction.user.id,
                  exc_info=(type(error), error, error.__traceback__))
        try:
            await respond(interaction, "❌ Ошибка в выборе сотрудника. Откройте форму заново. "
                                       "Подробности находятся в логах бота.")
        except discord.HTTPException:
            LOG.exception("Unable to report issuer selector error")


class WarnPanelView(discord.ui.View):
    def __init__(self,bot):
        super().__init__(timeout=None);self.bot=bot
    @discord.ui.button(label="Отработать варн",style=discord.ButtonStyle.primary,
                       custom_id="dynasty:warn:submit",emoji="📝")
    async def submit(self,i,_):
        if i.guild is None or not isinstance(i.user,discord.Member):
            return await respond(i,"Недоступно вне сервера.")
        # Acknowledge the interaction before potentially expensive member cache fetching.
        await i.response.defer(ephemeral=True, thinking=True)
        if not getattr(i.guild, "chunked", True):
            try:
                await asyncio.wait_for(i.guild.chunk(cache=True), timeout=12)
            except Exception:
                LOG.warning("WARN issuer member cache refresh failed on guild %s", i.guild.id,
                            exc_info=True)
        try:
            picker = IssuerPicker(self.bot, i.user.id, i.guild)
            count = len(picker.visible_ids)
            if not count:
                return await respond(i, "❌ Не найдены сотрудники с ролями выдавших варны. "
                                        "Проверьте `/menu` → Отработка варнов → Кто выдаёт, "
                                        "а также Server Members Intent.")
            await respond(i, f"👥 Доступно сотрудников: **{count}**. "
                             "Выберите того, кто выдал варн, или используйте поиск по имени.",
                          view=picker)
        except Exception:
            LOG.exception("Unable to open WARN issuer picker on guild=%s", i.guild.id)
            await respond(i, "Не удалось открыть список сотрудников. Подробности в логах бота.")

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        LOG.error("WARN panel failed: item=%s user=%s", item, interaction.user.id,
                  exc_info=(type(error), error, error.__traceback__))
        try:
            await respond(interaction, "Не удалось открыть форму варна. Проверьте логи бота.")
        except discord.HTTPException:
            LOG.exception("Cannot report WARN panel error")


class RejectReasonModal(discord.ui.Modal,title="DYNASTY • Причина отказа"):
    def __init__(self,bot,message_id):
        super().__init__(timeout=300)
        self.bot=bot
        self.message_id=message_id
        self.reason=ModalTextInput(style=discord.TextStyle.paragraph,
                                   min_length=3,max_length=600)
        self.add_item(discord.ui.Label(text="Причина отклонения",component=self.reason))
    async def on_submit(self,i):
        await finalize(self.bot,i,self.message_id,"rejected",str(self.reason.value))


async def finalize(bot,i,message_id,status,reason):
    if i.guild is None or not isinstance(i.user,discord.Member):return await respond(i,"Ошибка сервера.")
    cfg=get_settings(bot.db,i.guild.id)
    if not authorized(i.user,cfg):return await respond(i,"Недостаточно прав для проверки отработок.")
    row=by_message(bot.db,message_id)
    if row is None or row["guild_id"]!=i.guild.id:return await respond(i,"Отчёт не найден.")
    if not decide(bot.db,row["id"],status,i.user.id,reason):return await respond(i,"Эта отработка уже рассмотрена.")
    await i.response.defer(ephemeral=True,thinking=True)
    new=by_message(bot.db,message_id)
    try:
        message=await i.channel.fetch_message(message_id)
        embed=warn_embed(new)
        if message.attachments:embed.set_image(url=message.attachments[0].url)
        await message.edit(embed=embed,view=None,allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:LOG.exception("Failed to update reviewed warn message")
    user=i.guild.get_member(row["author_id"])
    if user is not None:
        try:await user.send(f"DYNASTY: отработка варна #{row['id']} — "
                            f"{'одобрена' if status=='approved' else 'отклонена'}. "
                            f"Причина/комментарий: {reason}")
        except discord.HTTPException:pass
    await respond(i,f"✅ Решение по отработке #{row['id']} сохранено.")


class WarnReviewView(discord.ui.View):
    def __init__(self,bot):
        super().__init__(timeout=None);self.bot=bot
    @discord.ui.button(label="Одобрить",style=discord.ButtonStyle.success,custom_id="dynasty:warn:accept")
    async def accept(self,i,_):
        await finalize(self.bot,i,i.message.id,"approved","Отработка принята")
    @discord.ui.button(label="Отклонить",style=discord.ButtonStyle.danger,custom_id="dynasty:warn:reject")
    async def reject(self,i,_):
        cfg=get_settings(self.bot.db,i.guild.id)
        if not isinstance(i.user,discord.Member) or not authorized(i.user,cfg):
            return await respond(i,"Нет прав.")
        await i.response.send_modal(RejectReasonModal(self.bot,i.message.id))


class WarnRoleSelect(discord.ui.RoleSelect):
    def __init__(self,kind):
        super().__init__(placeholder="Добавить роли: "+("выдавших варны" if kind=="issuer" else "проверяющих"),
                         min_values=1,max_values=25,row=0)
        self.kind=kind
    async def callback(self,i):
        key="issuer_role_ids" if self.kind=="issuer" else "reviewer_role_ids"
        cfg=get_settings(self.view.bot.db,i.guild.id)
        ids=role_ids(cfg[key]);ids.update(r.id for r in self.values)
        if len(ids)>100:return await respond(i,"Можно сохранить максимум 100 ролей.")
        update_settings(self.view.bot.db,i.guild.id,**{key:",".join(map(str,sorted(ids)))})
        if self.kind=="reviewer":await configure_review_permissions(self.view.bot,i.guild)
        await respond(i,f"✅ Роли добавлены. Всего: {len(ids)}.")


class WarnSettingsSubview(discord.ui.View):
    """One-step navigation from any WARN settings selector back to WARN menu."""

    def __init__(self, bot, user_id, back_factory):
        super().__init__(timeout=600)
        self.bot = bot
        self.user_id = user_id
        self.back_factory = back_factory

    async def interaction_check(self, interaction):
        if (interaction.guild is None or interaction.user.id != self.user_id
                or not isinstance(interaction.user, discord.Member)
                or not interaction.user.guild_permissions.administrator):
            await respond(interaction, "Настройки доступны только администратору, открывшему меню.")
            return False
        return True

    @discord.ui.button(label="← Назад к варнам", style=discord.ButtonStyle.secondary, row=4)
    async def back(self, interaction, _):
        await interaction.response.edit_message(
            content=None, embed=warn_admin_embed(self.bot, interaction.guild),
            view=WarnAdminView(self.bot, self.user_id, self.back_factory),
        )


class WarnRoleView(WarnSettingsSubview):
    def __init__(self, bot, user_id, kind, back_factory):
        super().__init__(bot, user_id, back_factory)
        self.kind = kind
        self.add_item(WarnRoleSelect(kind))

    @discord.ui.button(label="Очистить список", style=discord.ButtonStyle.danger, row=1)
    async def clear(self, i, _):
        key = "issuer_role_ids" if self.kind == "issuer" else "reviewer_role_ids"
        old = role_ids(get_settings(self.bot.db, i.guild.id)[key])
        update_settings(self.bot.db, i.guild.id, **{key: ""})
        if self.kind == "reviewer":
            cfg = get_settings(self.bot.db, i.guild.id)
            channel = i.guild.get_channel(cfg["review_channel_id"]) if cfg["review_channel_id"] else None
            if isinstance(channel, discord.TextChannel):
                for role_id in old:
                    role = i.guild.get_role(role_id)
                    if role:
                        try:
                            await channel.set_permissions(role, overwrite=None)
                        except discord.HTTPException:
                            LOG.exception("Failed revoke warn reviewer role")
        await respond(i, "✅ Список ролей очищен.")


class WarnChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, kind):
        super().__init__(
            placeholder="Выберите " + ("канал формы" if kind == "panel" else "закрытый канал проверки"),
            channel_types=[discord.ChannelType.text], min_values=1, max_values=1, row=0,
        )
        self.kind = kind

    async def callback(self, interaction):
        # ChannelSelect.values in discord.py 2.7 contains AppCommandChannel,
        # not necessarily TextChannel. Resolve the real guild channel by ID.
        guild = interaction.guild
        if guild is None or not self.values:
            return await respond(interaction, "Выберите канал Discord-сервера.")
        channel_id = self.values[0].id
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                LOG.exception("Cannot resolve selected WARN channel %s", channel_id)
                return await respond(interaction, "❌ Нет доступа к выбранному каналу. Проверьте права бота.")
        if not isinstance(channel, discord.TextChannel):
            return await respond(interaction, "❌ Выберите обычный текстовый канал, а не ветку или форум.")

        parent = self.view
        cfg = get_settings(parent.bot.db, guild.id)
        other_key = "review_channel_id" if self.kind == "panel" else "panel_channel_id"
        if cfg[other_key] == channel.id:
            return await respond(interaction, "❌ Канал формы и закрытый канал проверки должны быть разными. "
                                 "Выберите другой канал, чтобы не раскрыть отработки всем участникам.")

        key = "panel_channel_id" if self.kind == "panel" else "review_channel_id"
        previous_id = cfg[key]
        try:
            update_settings(parent.bot.db, guild.id, **{key: channel.id})
        except (sqlite3.Error, ValueError) as exc:
            LOG.exception("Cannot save WARN channel guild=%s", guild.id)
            return await respond(interaction, f"❌ Не удалось сохранить канал: {exc}")
        if self.kind == "review":
            if not await configure_review_permissions(parent.bot, guild, channel):
                # Never store a potentially public channel as private moderation.
                update_settings(parent.bot.db, guild.id, **{key: previous_id})
                return await respond(interaction,
                                     "❌ Бот не смог закрыть канал проверки от обычных участников. "
                                     "Выдайте ему право «Управлять каналами» и повторите выбор.")

        # Replace the selector rather than posting a second ephemeral message.
        await interaction.response.edit_message(
            content=f"✅ {'Канал формы' if self.kind == 'panel' else 'Канал проверки'} "
                    f"сохранён: {channel.mention}. Можно продолжить настройку.",
            embed=warn_admin_embed(parent.bot, guild),
            view=WarnAdminView(parent.bot, parent.user_id, parent.back_factory),
        )


class WarnChannelView(WarnSettingsSubview):
    def __init__(self, bot, user_id, kind, back_factory):
        super().__init__(bot, user_id, back_factory)
        self.add_item(WarnChannelSelect(kind))


class WarnPingSelect(discord.ui.RoleSelect):
    def __init__(self):super().__init__(placeholder="Упомянуть роль при новой отработке",min_values=1,max_values=1)
    async def callback(self,i):
        update_settings(self.view.bot.db,i.guild.id,ping_role_id=self.values[0].id)
        await respond(i,f"✅ Роль уведомления: {self.values[0].mention}")


class WarnPingView(WarnSettingsSubview):
    def __init__(self, bot, user_id, back_factory):
        super().__init__(bot, user_id, back_factory)
        self.add_item(WarnPingSelect())


def warn_admin_embed(bot,guild):
    c=get_settings(bot.db,guild.id)
    e=discord.Embed(title="⚠️ DYNASTY • Центр отработки варнов",color=PURPLE,
                    description="**1.** Назначьте закрытый канал проверки и канал формы.\n"
                                "**2.** Настройте роли тех, кто выдаёт варны, и тех, кто проверяет.\n"
                                "**3.** Назначьте роль уведомлений и опубликуйте панель.\n\n"
                                "Форма содержит выбор выдавшего, причину, дату и скриншот.\n"
                                "При отказе проверяющий обязан указать причину.")
    for key,label in (("panel_channel_id","Панель"),("review_channel_id","Проверка")):
        ch=guild.get_channel(c[key]) if c[key] else None
        e.add_field(name=label,value=ch.mention if ch else "Не настроено",inline=True)
    e.add_field(name="Кто выдал / кто проверяет",value=f"{len(role_ids(c['issuer_role_ids']))} / {len(role_ids(c['reviewer_role_ids']))} ролей",inline=True)
    return e


def warn_panel_embed() -> discord.Embed:
    """Публичная инструкция по отработке игрового WARN в DYNASTY FAMILY."""
    embed = discord.Embed(
        title="⚠️ DYNASTY FAMILY • Как снять WARN",
        description=(
            "**Выберите ОДИН из трёх вариантов отработки варна.**\n"
            "После выполнения нажмите кнопку **«Отработать варн»** под этим сообщением."
        ),
        color=discord.Color.from_rgb(232, 153, 43),
    )
    embed.add_field(
        name="🩹 Вариант 1 — Бинты",
        value="Закинуть на фаму **500 бинтов**.",
        inline=False,
    )
    embed.add_field(
        name="🛡️ Вариант 2 — Броня",
        value="Закинуть на фаму **25 брони**.",
        inline=False,
    )
    embed.add_field(
        name="🎯 Вариант 3 — Мероприятия",
        value=(
            "Принять участие в **5 МП** из следующих видов:\n"
            "**Цеха · Дроп · Поставка · Банк · Бизнес**"
        ),
        inline=False,
    )
    embed.add_field(
        name="❗ Важно",
        value="**Достаточно выполнить только ОДИН пункт на выбор**, а не все три.",
        inline=False,
    )
    embed.add_field(
        name="📸 Если WARN выдали за МП",
        value=(
            "Если вы **были на том МП, за которое вам выдали WARN**, "
            "не нужно флудить сообщениями о снятии.\n"
            "Просто заполните заявку через кнопку ниже и **прикрепите скриншот "
            "вашего присутствия на МП**."
        ),
        inline=False,
    )
    embed.set_footer(text="DYNASTY FAMILY • Majestic RP Miami | Решение принимает руководство семьи")
    return embed


class WarnAdminView(discord.ui.View):
    def __init__(self,bot,user_id,back_factory):
        super().__init__(timeout=600);self.bot=bot;self.user_id=user_id;self.back_factory=back_factory
    async def interaction_check(self,i):
        if i.guild is None or i.user.id!=self.user_id or not i.user.guild_permissions.administrator:
            await respond(i,"Только администратор.");return False
        return True
    @discord.ui.button(label="Канал формы",style=discord.ButtonStyle.primary,row=0)
    async def panel_channel(self,i,_):
        await i.response.edit_message(embed=None,content="Выберите публичный текстовый канал формы варнов.",
                                      view=WarnChannelView(self.bot,self.user_id,"panel",self.back_factory))
    @discord.ui.button(label="Канал проверки",style=discord.ButtonStyle.primary,row=0)
    async def review_channel(self,i,_):
        await i.response.edit_message(embed=None,content="Выберите закрытый канал проверки варнов.",
                                      view=WarnChannelView(self.bot,self.user_id,"review",self.back_factory))
    @discord.ui.button(label="Кто выдаёт",style=discord.ButtonStyle.secondary,row=1)
    async def issuer(self,i,_):
        await i.response.edit_message(embed=None,content="Выберите роли выдавших варны (добавляются к текущим).",
                                      view=WarnRoleView(self.bot,self.user_id,"issuer",self.back_factory))
    @discord.ui.button(label="Кто проверяет",style=discord.ButtonStyle.secondary,row=1)
    async def reviewer(self,i,_):
        await i.response.edit_message(embed=None,content="Выберите роли проверяющих (добавляются к текущим).",
                                      view=WarnRoleView(self.bot,self.user_id,"reviewer",self.back_factory))
    @discord.ui.button(label="Роль уведомлений",style=discord.ButtonStyle.secondary,row=1)
    async def ping(self,i,_):
        await i.response.edit_message(embed=None,content="Выберите роль для уведомления о новых отработках.",
                                      view=WarnPingView(self.bot,self.user_id,self.back_factory))
    @discord.ui.button(label="Опубликовать форму",style=discord.ButtonStyle.success,row=2)
    async def publish(self,i,_):
        cfg=get_settings(self.bot.db,i.guild.id)
        channel=i.guild.get_channel(cfg["panel_channel_id"]) if cfg["panel_channel_id"] else None
        review=i.guild.get_channel(cfg["review_channel_id"]) if cfg["review_channel_id"] else None
        if not isinstance(channel,discord.TextChannel) or not isinstance(review,discord.TextChannel):
            return await respond(i,"Сначала укажите оба текстовых канала.")
        await i.response.defer(ephemeral=True,thinking=True)
        embed=warn_panel_embed()
        try:
            msg=await channel.send(embed=embed,view=WarnPanelView(self.bot),
                                   allowed_mentions=discord.AllowedMentions.none())
            old=cfg["panel_message_id"]
            update_settings(self.bot.db,i.guild.id,panel_message_id=msg.id)
            if old:
                try:
                    old_msg=await channel.fetch_message(old)
                    if old_msg.author.id==self.bot.user.id:await old_msg.delete()
                except discord.HTTPException:pass
        except discord.HTTPException as exc:
            return await respond(i,f"Ошибка публикации: {exc}")
        await respond(i,f"✅ Панель опубликована: {msg.jump_url}")
    @discord.ui.button(label="← Назад",style=discord.ButtonStyle.secondary,row=3)
    async def back(self,i,_):
        await i.response.edit_message(
            embed=discord.Embed(
                title="👑 DYNASTY CONTROL • Miami",
                description="Выберите раздел настроек ниже. Для перехода в подразделы используйте кнопки.",
                color=PURPLE,
            ),
            content=None, view=self.back_factory(),
        )
