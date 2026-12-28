"""One-message media lifecycle with a stateful synthetic Telegram transport."""
import asyncio
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,Mock,patch
import unittest
from telegram.error import BadRequest
from src.handlers import handlers_input as inputs,handlers_channel_vods as lists,handlers_vod_info as info,handlers_chat as chat,handlers_vod as vod
from src.twitch_api import videos
from src.vod_list import callback
from src.ui import result_preview as renderer,html_file_action as files
from src.ui.card_context import for_message
from src.ui.card_images import DEFAULT,LIVE
from test_card_images import avatar_http
from src.html_sender import SENDER_KEY,SendStatus,SendResult
from src.vod_scheduler import scheduler

REAL_USER_FETCH=videos.fetch_user_by_login

AVATAR='https://static-cdn.jtvnw.net/jtv_user_pictures/original-profile_image-300x300.png'
PREVIEW='https://static-cdn.jtvnw.net/cf_vods/x/720x405.jpg'

def image_name(value):
    return value.name if isinstance(value,Path) else value.filename if hasattr(value,'filename') else value

class MediaCards(unittest.IsolatedAsyncioTestCase):
    def _setupAsyncioRunner(self):self._asyncioRunner=asyncio.Runner(loop_factory=asyncio.SelectorEventLoop)
    def setUp(self):
        self.messages={};self.calls=[];self.number=100;self.tasks=[]
        self.bot=NS(id=42,token='123:synthetic-media-key')
        for name in ('send_photo','send_message','edit_message_media','edit_message_caption','edit_message_text','delete_message','edit_message_reply_markup'):
            setattr(self.bot,name,AsyncMock(side_effect=lambda _name=name,**kw:self.api(_name,**kw)))
        self.app=NS(bot_data={'aiohttp':avatar_http()},running=True,create_task=self.task)
        self.ctx=NS(bot=self.bot,user_data={},application=self.app,args=[])
        self.ready={};self.gates={};self.started={}
        self.meta=NS(title='Title',channel='Channel',length_seconds=3723,created_at='2026-01-02T03:04:00Z',thumbnail_preview_url=PREVIEW,is_live=False)
        self.user=videos.TwitchUser('1','channel','Channel',AVATAR)
        self.vods=[videos.ArchiveVod(str(i),'1','channel','Channel','Title '+str(i),'2026-01-02T03:04:00Z','','1h','','%s'%PREVIEW,'public') for i in range(1,9)]
        self.fetch=AsyncMock(return_value=self.user)
        for target,value in [('src.twitch_api.videos.fetch_user_by_login',self.fetch),('src.twitch_api.videos.fetch_archive_vods',AsyncMock(return_value=(self.vods,None))),('src.handlers.handlers_vod.fetch_vod_meta',AsyncMock(return_value=self.meta)),('src.handlers.handlers_vod.get_client_id',lambda:'mock'),('src.handlers.handlers_vod.results.get_ready_result',lambda v:self.ready.get(v)),('src.handlers.handlers_vod.results.Publication',self.publication),('src.handlers.handlers_vod.download_and_send',self.worker),('src.ui.result_preview.fetch_video_thumbnail',AsyncMock(return_value='')),('src.vod_list.stream_observation',AsyncMock(return_value=(None,0))),('src.config.HISTORY_ENABLED',False),('src.config.get_admin_user_id',lambda:7),('src.chat_access.visibility',AsyncMock(return_value=True)),('src.chat_access.current_head',lambda v:(self.ready.get(v) or {}).get('id')),('src.chat_access.start_notice',AsyncMock(return_value=None)),('src.handlers.handlers_vod.HTML_PUBLISH_MODE','public')]:
            p=patch(target,value);p.start();self.addCleanup(p.stop)
    def task(self,coro):
        t=asyncio.create_task(coro);self.tasks.append(t);return t
    async def asyncTearDown(self):
        for e in self.gates.values():e.set()
        await scheduler(self.app).close()
        await asyncio.gather(*self.tasks,return_exceptions=True)
    def api(self,name,**kw):
        self.calls.append((name,kw))
        if name.startswith('send_'):
            self.number+=1;m=self.message(self.number)
        else:m=self.messages[kw['message_id']]
        if name in ('send_photo','edit_message_media'):
            m.photo=[NS(file_id='synthetic')];m.image=image_name(kw['photo'] if name=='send_photo' else kw['media'].media)
            m.caption=kw['caption'] if name=='send_photo' else kw['media'].caption;m.text=None
        elif name=='edit_message_caption':
            if not m.photo:raise BadRequest('There is no caption in the message to edit')
            m.caption=kw['caption']
        elif name in ('edit_message_text','send_message'):
            if m.photo:raise BadRequest('There is no text in the message to edit')
            m.text=kw['text']
        if 'reply_markup' in kw:m.reply_markup=kw['reply_markup']
        return m
    def message(self,number,text=''):
        m=NS(chat_id=10,message_id=number,text=text,photo=[],reply_markup=None,from_user=NS(id=42))
        m.reply_photo=AsyncMock(side_effect=lambda **kw:self.api('send_photo',chat_id=10,**kw))
        m.reply_text=AsyncMock(side_effect=lambda text,**kw:self.api('send_message',chat_id=10,text=text,**kw))
        m.edit_text=AsyncMock(side_effect=lambda text=None,**kw:self.api('edit_message_text',message_id=number,text=text,**kw))
        m.edit_caption=AsyncMock(side_effect=lambda **kw:self.api('edit_message_caption',message_id=number,**kw))
        self.messages[number]=m;return m
    def update(self,m,data=None,owner=7):
        return NS(message=m,effective_user=NS(id=owner),callback_query=NS(message=m,data=data,answer=AsyncMock()))
    async def open(self,number=20):
        result=await inputs.text_input(self.update(self.message(number,'channel')),self.ctx)
        return self.messages[result.message_id],result
    async def select(self,m,view,index=0):return await lists.channel_vods_callback(self.update(m,callback(view,'info',index)),self.ctx)
    async def act(self,m,action):
        c=for_message(self.ctx,7,10,m.message_id).user_data['chat_choice']
        await chat.chat_callback(self.update(m,f'ui:chat:{action}:{c["token"]}'),self.ctx)
    def publication(self,v,fmt,**kw):return NS(id='a'*32,ref='https://public.invalid/public_html/chat_'+'a'*32+'.html',reserve=Mock(),complete=Mock(return_value=1),close=Mock(),fail=Mock())
    async def worker(self,**kw):
        v=kw['vod_id'];self.started.setdefault(v,asyncio.Event()).set();await self.gates.setdefault(v,asyncio.Event()).wait()
        if kw['context'].user_data['_vod_job'].cancelled:raise RuntimeError('Загрузка была отменена.')
        return vars(self.meta),{},[],kw['publication'].ref
    async def settle(self,v):
        # Share the worker's event instead of racing a fixed number of loop turns.
        started=self.started.setdefault(v,asyncio.Event())
        await asyncio.wait_for(started.wait(),1)
    def saved(self,v='1'):return dict(id='a'*32,vod_id=v,cache_id=None,meta=dict(vars(self.meta)),stats={},html_ref='https://public.invalid/public_html/chat_'+'a'*32+'.html')

    async def test_late_duplicate_cannot_rebind_old_dates_on_success_or_edit_failure(self):
        from dataclasses import replace
        from test_vodvod import fixture_identity
        from src import additional_video as extra
        hidden = extra.HiddenVod(replace(fixture_identity(), login='channel', broadcaster_id='1',
                                         start='2026-01-03T00:00:00Z'), 'Hidden')
        late = replace(self.vods[6], stream_id=hidden.stream_id, created_at='2026-01-01T00:00:00Z')
        with patch.object(extra.provider, 'configured', return_value=True), \
             patch.object(extra, 'discover', AsyncMock(return_value=(hidden,))):
            for n, failure in enumerate(('none', 'exception', 'success')):
                with self.subTest(failure=failure), patch.object(videos, 'fetch_archive_vods',
                        AsyncMock(side_effect=[(self.vods[:5], 'more'), ([late], None)])):
                    message, first = await self.open(40 + n)
                    self.assertEqual([hidden.id, '1'], [v.id for v in first.items[:2]])
                    old = callback(first, 'info', 1)
                    click = self.update(message, callback(first, 'next'))
                    if failure == 'success':
                        second = await lists.channel_vods_callback(click, self.ctx)
                        self.assertEqual('7', second.items[5].id)
                        self.assertNotIn(hidden.id, [v.id for v in second.items])
                    else:
                        with patch.object(lists, '_render_list', AsyncMock(return_value=None,
                                side_effect=TimeoutError if failure == 'exception' else None)):
                            if failure == 'exception':
                                with self.assertRaises(TimeoutError):
                                    await lists.channel_vods_callback(click, self.ctx)
                            else:
                                await lists.channel_vods_callback(click, self.ctx)
                        self.assertNotIn(first.session_id, lists.get_channel_browser(self.app)._sessions)
                    stale = self.update(message, old)
                    with patch.object(info, 'show_info', AsyncMock()) as show:
                        await lists.channel_vods_callback(stale, self.ctx)
                        show.assert_not_called()
                        stale.callback_query.answer.assert_awaited_once()
                        self.assertIn('неактуальна', stale.callback_query.answer.await_args.args[0])

    async def test_hidden_date_notice_forged_process_back_and_stale(self):
        from dataclasses import replace
        from test_vodvod import fixture_identity
        from src import additional_video as extra
        hidden = extra.HiddenVod(replace(fixture_identity(), login='channel', broadcaster_id='1',
                                         start='2026-01-03T00:00:00Z'), 'Hidden')
        with patch.object(extra.provider, 'configured', return_value=True), \
             patch.object(extra.provider, 'enabled', return_value=False), \
             patch.object(extra, 'discover', AsyncMock(return_value=(hidden,))), \
             patch.object(extra, 'preview', AsyncMock()) as preview, \
             patch.object(info, 'lookup', side_effect=AssertionError('no chat lookup')):
            m, view = await self.open()
            await self.select(m, view)
            self.assertEqual('hidden-vod.png', m.image)
            video, back = [row[0].callback_data for row in m.reply_markup.inline_keyboard]
            for data, expected in [(video, 'Premium'), (video.replace(':video', ':process'), '⚠️')]:
                update = self.update(m, data)
                await info.info_callback(update, self.ctx)
                self.assertIn(expected, update.callback_query.answer.await_args.args[0])
            await info.info_callback(self.update(m, back), self.ctx)
            self.assertEqual('channel.png', m.image)
            stale = self.update(m, video)
            await info.info_callback(stale, self.ctx)
            self.assertNotIn('Premium', stale.callback_query.answer.await_args.args[0])
            preview.assert_not_called()

    async def test_independent_channel_searches_use_fresh_helix_and_avatar(self):
        from dataclasses import replace

        http = self.app.bot_data['aiohttp']
        http.get.return_value = avatar_http(status=404).get.return_value
        first = self.message(40)
        await lists._open_and_show(first, self.ctx, 7, 'channel')
        self.assertEqual('vod.png', first.image)

        http.get.return_value = avatar_http().get.return_value
        second = self.message(41)
        other = NS(bot=self.bot, user_data={}, application=self.app)
        await lists._open_and_show(second, other, 8, 'channel')
        self.assertEqual('channel.png', second.image)
        self.assertEqual([AVATAR, AVATAR], [call.args[0] for call in http.get.call_args_list])

        new_url = AVATAR.replace('original-', 'updated-')
        self.fetch.return_value = replace(self.user, profile_image_url=new_url)
        await lists._open_and_show(first, self.ctx, 7, 'channel')
        self.assertEqual('channel.png', first.image)
        self.assertEqual(3, self.fetch.await_count)
        self.assertEqual([AVATAR, AVATAR, new_url], [call.args[0] for call in http.get.call_args_list])

    async def test_new_search_retries_avatar_previously_rejected_by_telegram(self):
        message = self.message(40)
        original = self.bot.edit_message_media.side_effect

        def reject_avatar(**kwargs):
            if image_name(kwargs['media'].media) == 'channel.png':
                raise BadRequest('Synthetic image refusal')
            return original(**kwargs)

        self.bot.edit_message_media.side_effect = reject_avatar
        await lists._open_and_show(message, self.ctx, 7, 'channel')
        self.assertEqual('vod.png', message.image)
        self.bot.edit_message_media.side_effect = original
        await lists._open_and_show(message, self.ctx, 7, 'channel')
        self.assertEqual('channel.png', message.image)
        self.assertEqual(2, self.fetch.await_count)
        self.assertEqual(2, self.app.bot_data['aiohttp'].get.call_count)

    async def test_channel_avatar_vod_back_and_pages_keep_one_original_message(self):
        from dataclasses import replace
        other=PREVIEW.replace('/x/','/another/')
        self.vods[1]=replace(self.vods[1],thumbnail_url=other)
        m,v=await self.open();self.assertEqual(101,m.message_id);self.assertEqual('channel.png',m.image)
        self.assertEqual(1,sum(n.startswith('send_') for n,k in self.calls))
        await self.select(m,v);session=lists.get_channel_browser(self.app)._sessions[v.session_id]
        self.assertEqual(PREVIEW,m.image)
        c=session.info_card;await info.info_callback(self.update(m,f'ui:vi:{session.token}:{c.nonce}:back'),self.ctx)
        self.assertEqual('channel.png',m.image)
        await self.select(m,lists.get_channel_browser(self.app)._view(session),1)
        self.assertEqual(other,m.image)
        c=session.info_card;await info.info_callback(self.update(m,f'ui:vi:{session.token}:{c.nonce}:back'),self.ctx)
        self.assertEqual('channel.png',m.image)
        before=self.bot.edit_message_media.await_count
        await lists.channel_vods_callback(self.update(m,callback(lists.get_channel_browser(self.app)._view(session),'next')),self.ctx)
        self.assertEqual(before,self.bot.edit_message_media.await_count);self.fetch.assert_awaited_once()
        self.assertEqual(101,m.message_id);self.bot.delete_message.assert_not_awaited()

    async def test_three_ready_cards_update_in_place_and_download_exact_generation(self):
        self.ready['1']=self.saved();sender=NS(send=AsyncMock(return_value=SendResult(SendStatus.SENT)),closing=False);self.app.bot_data[SENDER_KEY]=sender
        cards=[]
        for i in range(3):
            m,v=await self.open(20+i);await self.select(m,v);before=len(self.calls);await self.act(m,'open')
            self.assertFalse(any(n.startswith('send_') or n=='delete_message' for n,k in self.calls[before:]));cards.append(m)
        for m in cards:
            data=next(b.callback_data for row in m.reply_markup.inline_keyboard for b in row if b.callback_data)
            await files.file_callback(self.update(m,data),NS(bot=self.bot,user_data={},application=self.app))
        self.assertEqual(3,sender.send.await_count)
        for call in sender.send.await_args_list:self.assertEqual('a'*32,call.kwargs['generation_id'])

    async def test_live_and_missing_preview_select_repository_cover(self):
        from dataclasses import replace
        from src.ui.card_images import vod_image,avatar_url
        self.assertEqual(LIVE,vod_image('',live=True));self.assertEqual(DEFAULT,vod_image('https://evil.invalid/x.jpg'))
        self.assertEqual(AVATAR,avatar_url(AVATAR));self.assertIsNone(avatar_url(AVATAR+'?secret=x'))
        self.vods[0]=replace(self.vods[0],thumbnail_url='',stream_id='55')
        m,v=await self.open();browser=lists.get_channel_browser(self.app);session=browser._sessions[v.session_id]
        import src.vod_list
        src.vod_list.stream_observation.return_value=('55',src.vod_list.time.monotonic())
        await self.select(m,browser._view(session));self.assertEqual('live-vod.png',m.image)

    async def test_first_queued_regeneration_cancel_and_result_keep_message_and_image(self):
        for regenerate,queued in ((False,False),(False,True),(True,False),(True,True)):
            with self.subTest(regenerate=regenerate,queued=queued):
                self.gates.clear();self.started.clear();self.ready.clear()
                if regenerate:self.ready['1']=self.saved()
                blockers=asyncio.Event();manager=scheduler(self.app)
                if queued:
                    for v in ('10','11'):
                        j,_=manager.reserve(9,v);manager.arm(j,blockers.wait)
                before=len(self.calls)
                await inputs.text_input(self.update(self.message(50,'1')),self.ctx)
                m=self.messages[self.number]
                if regenerate:await self.act(m,'regen')
                job=next(j for j in manager.jobs.values() if j.vod=='1');self.assertEqual(PREVIEW,m.image)
                if queued:self.assertIn('В очереди',m.caption)
                blockers.set();await self.settle('1')
                await vod.pending_cancel_callback(self.update(m,'ui:pending_cancel:'+job.context.user_data['download_ui'].get('cancel_token',job.id)),self.ctx)
                self.gates['1'].set();await job.task;await asyncio.sleep(0)
                self.assertIn('Обработать чат',str(m.reply_markup));mid=m.message_id
                self.gates.clear();self.started.clear()
                await self.act(m,'regen' if regenerate else 'create');await self.settle('1')
                job=next(j for j in manager.jobs.values() if j.vod=='1');self.gates['1'].set();await job.task;await asyncio.sleep(0)
                self.assertEqual(mid,m.message_id);self.assertEqual(PREVIEW,m.image)
                self.assertEqual(1,sum(n.startswith('send_') for n,k in self.calls[before:]));self.bot.delete_message.assert_not_awaited()

    async def test_long_caption_definite_refusal_and_ambiguous_timeout_are_bounded(self):
        m,v=await self.open();ctx=for_message(self.ctx,7,10,m.message_id)
        before=self.number
        shown=await renderer.render_card(self.bot,10,'x'*1100,None,PREVIEW,message_id=m.message_id,photo=True,file_context=ctx)
        self.assertEqual(before+1,shown.message_id);self.assertFalse(shown.photo)
        self.bot.edit_message_media.side_effect=TimeoutError()
        before=self.number
        self.assertIsNone(await renderer.render_card(self.bot,10,'next',None,PREVIEW,message_id=m.message_id,photo=True,file_context=ctx))
        self.assertEqual(before,self.number)

    async def test_avatar_rejection_uses_cover_without_processing_or_repeated_fetch(self):
        original=self.bot.edit_message_media.side_effect
        async def media(**kw):
            if image_name(kw['media'].media)=='channel.png':raise BadRequest('Unsupported original format')
            return original(**kw)
        self.bot.edit_message_media.side_effect=media
        m,v=await self.open();self.assertEqual('vod.png',m.image)
        attempted=sum(image_name(c.kwargs['media'].media)=='channel.png' for c in self.bot.edit_message_media.await_args_list)
        self.assertEqual(1,attempted)
        await lists.channel_vods_callback(self.update(m,callback(v,'next')),self.ctx)
        self.assertEqual(attempted,sum(image_name(c.kwargs['media'].media)=='channel.png' for c in self.bot.edit_message_media.await_args_list))
        self.fetch.assert_awaited_once();self.assertEqual(101,m.message_id)

    async def test_profile_image_metadata_is_optional_and_original_url_is_unchanged(self):
        for value,expected in ((AVATAR,AVATAR),(AVATAR.replace('.png','.gif'),AVATAR.replace('.png','.gif')),(None,''),('https://evil.invalid/x.png','')):
            with self.subTest(value=value),patch.object(videos,'_get_json',AsyncMock(return_value={'data':[dict(id='1',login='channel',display_name='Channel',profile_image_url=value)]})):
                user=await REAL_USER_FETCH(object(),'channel')
                self.assertEqual(expected,user.profile_image_url)

    async def test_inflight_media_is_serialized_before_ready_and_late_actions_are_inert(self):
        self.ready['1']=self.saved();m,v=await self.open()
        entered,release=asyncio.Event(),asyncio.Event();original=self.bot.edit_message_media.side_effect
        async def slow(**kw):
            if kw['media'].media==PREVIEW:entered.set();await release.wait()
            return original(**kw)
        self.bot.edit_message_media.side_effect=slow
        selecting=self.task(self.select(m,v));await asyncio.wait_for(entered.wait(),1)
        opening=self.task(self.act(m,'open'));await asyncio.sleep(0);self.assertFalse(opening.done())
        release.set();await asyncio.gather(selecting,opening)
        self.assertIn('📥 Скачать чат файлом',str(m.reply_markup))
        before=len(self.calls)
        await lists.channel_vods_callback(self.update(m,callback(v,'info',1)),self.ctx)
        await lists.channel_vods_callback(self.update(m,callback(v,'info',0),owner=8),self.ctx)
        self.assertEqual(before,len(self.calls));self.assertEqual(101,m.message_id)

    async def test_cancel_after_another_list_restores_only_original_card_and_media(self):
        await inputs.text_input(self.update(self.message(30,'1')),self.ctx)
        job=next(iter(scheduler(self.app).jobs.values()));m=self.messages[self.number];await self.settle('1')
        other,view=await self.open(31);body=other.caption;image=other.image
        lists.get_channel_browser(self.app)._sessions.clear()
        await vod.pending_cancel_callback(self.update(m,'ui:pending_cancel:'+job.context.user_data['download_ui'].get('cancel_token',job.id)),self.ctx)
        self.gates['1'].set();await job.task;await asyncio.sleep(0)
        self.assertEqual(body,other.caption);self.assertEqual(image,other.image)
        self.assertEqual(PREVIEW,m.image);self.assertIn('Обработать чат',str(m.reply_markup))
        self.assertEqual(2,sum(n.startswith('send_') for n,k in self.calls));self.bot.delete_message.assert_not_awaited()

    async def test_capacity_failure_and_mapping_iteration_keep_initial_card_safe(self):
        browser=lists.get_channel_browser(self.app);browser.max_sessions=1
        await self.open();v=await inputs.text_input(self.update(self.message(22,'channel')),self.ctx);m=self.messages[self.number]
        self.assertEqual(102,m.message_id);self.assertTrue(m.photo)
        self.assertEqual('vod.png',m.image)
        self.assertIsNone(v.session_id)
        state=for_message(self.ctx,7,10,m.message_id)
        self.assertIn('image_surface',dict(state.user_data))
        self.assertEqual(2,sum(n.startswith('send_') for n,k in self.calls))

    async def test_exceptional_replacement_rebinds_before_bounded_cleanup(self):
        m,v=await self.open();ctx=for_message(self.ctx,7,10,m.message_id)
        self.bot.edit_message_media.side_effect=BadRequest('Editing forbidden')
        shown=await renderer.render_card(self.bot,10,'next',None,PREVIEW,message_id=m.message_id,photo=True,file_context=ctx)
        self.assertNotEqual(m.message_id,shown.message_id)
        self.assertEqual(shown.message_id,ctx.card.message)
        self.bot.delete_message.assert_not_awaited()
        entered=asyncio.Event()
        async def stuck(**kw):entered.set();await asyncio.Event().wait()
        self.bot.delete_message.side_effect=stuck
        task=self.task(renderer.cleanup_card(self.bot,10,shown));await asyncio.wait_for(entered.wait(),1)
        task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(shown.message_id,ctx.card.message)
        self.assertIn(shown.message_id,self.messages)

    async def test_static_assets_are_small_png_720x405(self):
        import struct
        from src.ui.card_images import telegram_image
        for path in (DEFAULT,LIVE):
            data=path.read_bytes()
            self.assertLess(len(data),10000);self.assertEqual(b'\x89PNG\r\n\x1a\n',data[:8])
            self.assertEqual((720,405),struct.unpack('>II',data[16:24]))
            upload=telegram_image(path);self.assertEqual(data,upload.input_file_content)
        with self.assertRaises(ValueError):telegram_image(Path('untrusted.png'))
