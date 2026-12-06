from telegram import Update, LinkPreviewOptions
from telegram.ext import ContextTypes
from src.admin_access import PREMIUM_SYNTAX, role
from src.ui.ui_texts import OPEN_VOD, premium_block
from src.ui.ui import about_text, build_about_keyboard


_PREMIUM_HELP = premium_block(
    "Для массовой обработки добавьте к названию канала один из двух атрибутов «<code>all</code>» или «<code>new</code>»:\n"
    "«<code>канал all</code>» — обработать все доступные записи, включая уже обработанные.\n"
    "«<code>канал new</code>» — обработать все ранее не обработанные записи."
)
_ADMIN_HELP = "<b>Admin</b>\n" + "\n".join(
    f"«{PREMIUM_SYNTAX[action].replace('«ID»', 'ID')}» — {description}."
    for action, description in (
        ('add', 'предоставить Premium'),
        ('remove', 'отозвать Premium'),
        ('list', 'показать список Premium-пользователей'),
    )
)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await chat_command(update, context)


async def chat_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = OPEN_VOD
    if getattr(getattr(update, 'effective_chat', None), 'type', None) == 'private':
        access = role(getattr(update.effective_user, 'id', None))
        if access is not None:
            text += '\n\n' + _PREMIUM_HELP
    await update.effective_message.reply_text(
        text,
        parse_mode='HTML',
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


help_command = chat_command  # Hidden compatibility alias.


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    owner = getattr(update.effective_user, 'id', None)
    if getattr(chat, 'type', None) == 'private' and chat.id == owner and role(owner) == 'owner':
        await update.effective_message.reply_text(
            _ADMIN_HELP, parse_mode='HTML',
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    await msg.reply_text(
        about_text(),
        parse_mode="HTML",
        reply_markup=build_about_keyboard(),
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import asyncio
    from src.admin_batch import stop_batch, KEY
    from src.vod_cancellation import request_owner, finish_owner, invalidate_inputs
    owner = update.effective_user.id
    msg = update.effective_message
    tasks = context.application.bot_data.setdefault('tdb_owner_cancellations', {})
    existing = tasks.get(owner)
    if existing is not None:
        task, silent = existing
        clean = await asyncio.shield(task)
        if not silent:
            await msg.reply_text('⚠️ Ваши текущие и ожидающие обработки отменены' if clean else '⚠️ Не удалось подтвердить штатное завершение отмены')
        return
    batch = context.application.bot_data.get(KEY)
    batch_owned = batch is not None and batch.owner == owner
    batch_part = batch.current_part if batch_owned else None
    batch_task = stop_batch(context.application, owner)  # Fence issuance first.
    plan = request_owner(context.application, owner)
    inputs = invalidate_inputs(context, owner)
    operation = context.user_data.get('vod_active_operation')
    manager = context.application.bot_data.get('tdb_vod_scheduler')
    legacy = (operation is not None and (manager is None or operation not in manager.jobs)
              and context.application.bot_data.get('vod_global_operation') == operation)
    if legacy:
        from .handlers_state import set_cancel
        set_cancel(context, True)
    has_work = bool(plan[1] or plan[2] or batch_owned or legacy)
    if not has_work:
        await msg.reply_text('⚠️ Действие отменено' if inputs else 'ℹ️ Нет активных обработок')
        return
    ordinary = True
    if batch_owned:
        ordinary = any(part is not batch_part for _, part in plan[1])
        for job in plan[2]:
            if job is not batch.current_job or job.participants is None:
                ordinary = True
            elif any(part is not batch_part and part.owner == owner and part.active
                     for part in job.participants.members.values()):
                ordinary = True
    silent = batch_owned and not (ordinary or inputs or legacy)
    async def finish():
        try:
            clean = await finish_owner(plan)
            while legacy and context.user_data.get('vod_active_operation') == operation:
                await asyncio.sleep(.05)
            if batch_task is not None:
                await asyncio.gather(batch_task, return_exceptions=True)
            return clean and not (batch_owned and batch.cleanup_failed)
        finally:
            tasks.pop(owner, None)
    task = asyncio.create_task(finish())
    tasks[owner] = task, silent
    if silent:
        await asyncio.shield(task)
        return
    await msg.reply_text('⏳ Отмена обработок' if not plan[2] else 'Обработка уже завершается. Ожидайте завершения.')
    clean = await asyncio.shield(task)
    if not clean:
        await msg.reply_text('⚠️ Не удалось подтвердить штатное завершение отмены')
        return
    await msg.reply_text('⚠️ Ваши текущие и ожидающие обработки отменены' if plan[1] or batch_owned or legacy
                         else 'Нет активных обработок. Завершённые результаты сохранены')
