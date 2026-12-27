import aiohttp
import logging
import os
from .log_setup import setup_logging
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from src.database import database as db
from src import config
from . import resource_slot, telegram_menus, telegram_private, video_fragments
from .handlers.handlers_admin import PATTERN as ADMIN_PATTERN, admin_callback, admin_command
from .config import (
    ConfigurationError, get_telegram_api_mode, get_telegram_bot_token,
    get_telegram_drop_pending_updates, validate_credentials,
)
from .telegram_api import build_application, run_polling
from .video_fragments import setup as setup_video, stop as stop_video
from .video_mini_app import CANCEL_PATTERN, CONTROL_PATTERN, cancel_callback as video_cancel_callback
from .video_mini_app import operation_callback, operation_command, vodvod_command
from .video_mini_app import start as start_video_mini_app, stop as stop_video_mini_app
from .twitch_api import vodvod
from .html_publisher import cleanup_stale_html_temp_files
from .chat_spool import cleanup_orphaned_chat_spools
from .database.db_results import recover_results, recover_with_slot, protected_temp_files
from .handlers.handlers_chat import chat_callback, legacy_open_callback, ready_open_callback
from .handlers.handlers_channel_vods import build_channel_vods_handler
from .handlers.handlers_vod_info import info_callback
from .handlers.handlers_input import (
    text_input, input_menu_callback, INPUT_CALLBACK_PATTERN,
)
from .html_cleanup import start_cleanup, stop_cleanup
from .maintenance import admission_closed, start_maintenance, stop_maintenance
from .html_sender import start_sender, stop_sender
from .vod_scheduler import stop_scheduler
from .ui.html_file_action import file_callback
from src.handlers.handlers import (
    start_command,
    help_command,
    cancel_command,
    pending_cancel_callback,
    ui_buttons,
    history_page_callback,
    history_files_callback,
    history_vod_callback,
    noop_callback,
)


class TcdApplication(Application):
    async def stop(self):
        close_resource_admission(self)
        # Drain owned jobs/uploads before PTB waits for handlers/create_task.
        await stop_video_mini_app(self)
        await stop_video(self)
        await stop_scheduler(self)
        await stop_sender(self)
        await super().stop()


def close_resource_admission(app):
    if (slot := app.bot_data.get('tdb_resource_slot')) is not None:
        slot.close_admission()


async def post_init(app: Application):
    mode = os.environ.get('TCD_RESOURCE_SLOT', 'off')
    protocol = os.environ.get('TCD_RESOURCE_SLOT_PROTOCOL', 'v1')
    policy_current = None
    try:
        if mode == 'required' or os.path.lexists(resource_slot.POLICY):
            mode, protocol, policy_current = resource_slot.read_policy(
                resource_slot.POLICY, os.environ, inherited=True)
        elif mode != 'off' or protocol != 'v1':
            raise ValueError('invalid mode without a trusted policy')
        cooldown = float(os.environ.get('TCD_RESOURCE_SLOT_COOLDOWN_SECONDS', '1'))
        slot = resource_slot.configure(
            required=mode == 'required', protocol=protocol, cooldown=cooldown,
            admit=lambda: policy_current() and not admission_closed(app))
    except (ValueError, OSError) as exc:
        raise ConfigurationError('Invalid resource slot policy or cooldown') from exc
    app.bot_data['tdb_resource_slot'] = slot
    if slot is None:
        db.init_db()
        recover_results()
    else:
        await resource_slot.blocking('sqlite_startup', db.init_db)
        await recover_with_slot()
    removed_spools = cleanup_orphaned_chat_spools(config.SPOOL_DIR)
    if removed_spools:
        logging.getLogger("tcd").info("Removed %s orphaned chat spool(s)", removed_spools)
    removed_temp_files = cleanup_stale_html_temp_files(protected=protected_temp_files())
    if removed_temp_files:
        logging.getLogger("tcd").info(
            "Removed %s stale HTML publication temp file(s)", removed_temp_files
        )
    # Reclaim already eligible orphan temps before considering finished HTML.
    await start_cleanup(app)
    start_sender(app)
    setup_video(app)
    app.bot_data["aiohttp"] = aiohttp.ClientSession()

    app.bot_data[telegram_private.KEY] = telegram_private.Exits(app.bot)
    await start_maintenance(app)
    await start_video_mini_app(app)
    menus = telegram_menus.Menus(app, video_fragments.service(app))
    app.bot_data[telegram_menus.KEY] = menus
    menus.start()


async def stop_private_services(app):
    menus = app.bot_data.pop(telegram_menus.KEY, None)
    exits = app.bot_data.pop(telegram_private.KEY, None)
    if menus is not None:
        await menus.close()
    if exits is not None:
        await exits.close()


async def post_stop(app: Application):
    await stop_private_services(app)
    try:
        await stop_maintenance(app)
    finally:
        try:
            await stop_sender(app)
        finally:
            await stop_cleanup(app)


async def post_shutdown(app: Application):
    close_resource_admission(app)
    # Also covers a failed startup, when PTB does not invoke post_stop.
    try:
        await stop_private_services(app)
        await stop_video_mini_app(app)
        await stop_video(app)
        await stop_scheduler(app)
        try:
            await stop_maintenance(app)
        finally:
            try:
                await stop_sender(app)
            finally:
                await stop_cleanup(app)
    finally:
        session: aiohttp.ClientSession | None = app.bot_data.get("aiohttp")
        if session:
            await session.close()


def main():
    setup_logging()
    log = logging.getLogger("tcd")
    log.info("Bot starting…")

    try:
        api_mode = get_telegram_api_mode()
        drop_pending_updates = get_telegram_drop_pending_updates(api_mode)
        token = get_telegram_bot_token()
        validate_credentials()
    except ConfigurationError as exc:
        log.error("Configuration error: %s", exc)
        raise

    builder = (
        Application.builder()
        .application_class(TcdApplication)
        .token(token)
        .post_init(post_init)
        .post_stop(post_stop)
        .post_shutdown(post_shutdown)
    )
    app = build_application(builder, api_mode, token)

    async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
        logging.getLogger("tcd").error("Unhandled error", exc_info=context.error)

    app.add_error_handler(on_error)

    app.add_handler(TypeHandler(Update, telegram_private.guard, block=True), group=-1)
    # commands
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("admin", admin_command))
    from .admin_batch import batch_cancel_callback, batch_list_callback, BATCH_LIST
    app.add_handler(CommandHandler("cancel", cancel_command, block=False))
    app.add_handler(CommandHandler("video", operation_command, block=False))
    if vodvod.configured() and config.get_admin_user_id() is not None:
        app.add_handler(CommandHandler("vodvod", vodvod_command, block=False))

    # Text/command routing guards per-user input; Twitch waits remain non-blocking.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input, block=False), group=0)

    # callbacks
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=ADMIN_PATTERN, block=False))
    # Keep supported historical result opens. Retired actions only acknowledge staleness.
    app.add_handler(CallbackQueryHandler(ready_open_callback, pattern=r"^ui:ready:"))
    app.add_handler(CallbackQueryHandler(legacy_open_callback, pattern=r"^ui:result:open:[1-9][0-9]{0,19}$"))
    app.add_handler(CallbackQueryHandler(input_menu_callback, pattern=r"^(?:vodfmt:|ui:result:)"))
    app.add_handler(CallbackQueryHandler(chat_callback, pattern=r"^ui:chat:", block=False))
    app.add_handler(CallbackQueryHandler(file_callback, pattern=r'^ui:htmlfile:', block=False))
    app.add_handler(CallbackQueryHandler(video_cancel_callback, pattern=CANCEL_PATTERN, block=False))
    app.add_handler(CallbackQueryHandler(operation_callback, pattern=CONTROL_PATTERN, block=False))
    app.add_handler(CallbackQueryHandler(info_callback, pattern=r"^ui:vi:", block=False))
    app.add_handler(build_channel_vods_handler())
    app.add_handler(CallbackQueryHandler(input_menu_callback, pattern=INPUT_CALLBACK_PATTERN))

    app.add_handler(CallbackQueryHandler(batch_cancel_callback, pattern=r"^ui:batch_cancel:", block=False))
    app.add_handler(CallbackQueryHandler(batch_list_callback, pattern='^'+BATCH_LIST, block=False))
    app.add_handler(CallbackQueryHandler(pending_cancel_callback, pattern=r"^ui:pending_cancel(?::[0-9a-f]{32})?$"))

    app.add_handler(CallbackQueryHandler(ui_buttons, pattern=r"^ui:(history)$", block=False))
    app.add_handler(CallbackQueryHandler(history_page_callback, pattern=r"^ui:histpage:\d+$", block=False))
    app.add_handler(CallbackQueryHandler(history_files_callback, pattern=r"^ui:histfiles:(?:h\d+|\d+)$"))
    app.add_handler(CallbackQueryHandler(history_vod_callback, pattern=r"^ui:histvod:(?:h\d+|\d+)$"))
    app.add_handler(CallbackQueryHandler(noop_callback, pattern=r"^noop$"))
    from src.ui.callbacks import stale_callback, STALE_CALLBACK_PATTERN
    app.add_handler(CallbackQueryHandler(stale_callback, pattern=STALE_CALLBACK_PATTERN))

    run_polling(app, api_mode, token, drop_pending_updates=drop_pending_updates)


if __name__ == "__main__":
    main()
