from telegram import Update, LinkPreviewOptions
from telegram.ext import ContextTypes
from src.admin_access import role
from src.ui.ui_texts import OPEN_VOD, premium_block


_BATCH_LINES = (
    "Для массовой обработки добавьте к названию канала один из двух атрибутов «<code>all</code>» или «<code>new</code>»:",
    "«<code>канал all</code>» — обработать все доступные записи, включая уже обработанные.",
    "«<code>канал new</code>» — обработать все ранее не обработанные записи.",
)
_VIDEO_SPEED = (
    'Скорость загрузки видео такая, что фрагмент <code>1080p · 60 fps</code> '
    'длительностью <code>05:00</code> скачивается приблизительно <code>02:30</code>.'
)
_VIDEO_PREMIUM = 'Доступно скачивание фрагментов длиной более пяти минут.'


def help_text(*, premium=False, intro=False):
    if intro:
        batch = premium_block('\n'.join(_BATCH_LINES))
        return f'{OPEN_VOD}\n\n{batch}' if premium else OPEN_VOD

    bullet = '•\u00a0'
    lines = [bullet + OPEN_VOD, bullet + _VIDEO_SPEED]
    if premium:
        overview, *examples = _BATCH_LINES
        batch = '\n'.join((bullet + overview, *('\u2003' + line for line in examples),
                           bullet + _VIDEO_PREMIUM))
        lines.append(premium_block(batch))
    return '\n'.join(lines)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_help(update, intro=True)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_help(update)


async def send_help(update, *, intro=False):
    owner = getattr(getattr(update, 'effective_user', None), 'id', None)
    await update.effective_message.reply_text(
        help_text(premium=role(owner) is not None, intro=intro),
        parse_mode='HTML',
        link_preview_options=LinkPreviewOptions(is_disabled=True),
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
