import asyncio
import logging
import re
import uuid
from contextvars import ContextVar

import httpx

from . import db
from .config import settings
from .llm import ProviderError
from .privacy import minimize
from . import knowledge_admin, analytics, auto_backup

logger=logging.getLogger(__name__)
reply_chat = ContextVar('telegram_reply_chat', default=None)


def authorized(update):
    obj=update.get("callback_query") or update.get("message") or {}
    chat=obj.get("message",obj).get("chat",{}).get("id")
    sender=obj.get("from",{}).get("id")
    return bool(settings.telegram_configured and chat==settings.telegram_staff_chat_id
                and sender==settings.telegram_staff_user_id)


class TelegramWorker:
    def __init__(self,llm):
        self.llm=llm
        self.delivery_lock=asyncio.Lock()
        self.client=httpx.AsyncClient(timeout=httpx.Timeout(35,connect=10))

    async def close(self):
        await self.client.aclose()

    async def call(self,method,payload):
        try:
            result=await self.client.post("https://api.telegram.org/bot"+
                settings.telegram_bot_token.get_secret_value()+"/"+method,json=payload)
            if result.status_code!=200:
                raise ProviderError("Telegram временно недоступен.")
            data=result.json()
            if not data.get("ok"):
                raise ProviderError("Telegram временно недоступен.")
            return data["result"]
        except (httpx.HTTPError,ValueError):
            raise ProviderError("Telegram временно недоступен.") from None

    async def send(self,text,buttons=None):
        destination=reply_chat.get() or int(await db.get_state('telegram_support_group')) or settings.telegram_staff_chat_id
        parts=[text[i:i+3800] for i in range(0,len(text),3800)] or [text]
        for i,part in enumerate(parts):
            payload={"chat_id":destination,"text":part}
            if buttons and i==len(parts)-1:
                payload["reply_markup"]={"inline_keyboard":buttons}
            await self.call("sendMessage",payload)

    async def deliver_pending(self):
        async with self.delivery_lock:
            token=reply_chat.set(None)
            try:
                await self._deliver_pending()
            finally:
                reply_chat.reset(token)

    async def _deliver_pending(self):
        for row in await db.requests_to_send():
            profile=row.get('profile') or {}
            details='\n'.join(f"{label}: {profile.get(key) or 'не указано'}" for key,label in
                              [('name','Имя'),('company','Компания'),('position','Должность')])
            context="\n".join(x["text"] for x in row["context"][-2:] if x.get("role")=="user")
            await self.send(f"Нужна консультация по СтройкAI\nОбращение: {row['id']}\n\n"
                            f"Данные пользователя (указаны им самостоятельно):\n{details}\n\n"
                            f"Вопрос: {minimize(row['question'])}\n"
                            + (f"Предыдущие уточнения: {minimize(context)[:900]}\n" if context else "")
                            +f"\nСначала нажмите «Взять в работу», затем ответьте командой:\n/answer {row['id']} ваше разъяснение\n\n"
                            "Не включайте частные данные пользователя. Запись попадет в базу только после вашей проверки.",
                            [[{"text":"Взять в работу","callback_data":f"claim:{row['id']}"}]])
            await db.mark_sent(row["id"])
        for row in await db.unnotified():
            await self.send(f"Обращение {row['id']}: проверенная запись добавлена в базу. "
                            "Ответ сохранён в исходном диалоге пользователя.")
            await db.mark_notified(row["id"])

    async def handle(self,update):
        obj=update.get('callback_query') or update.get('message') or {}
        message=obj.get('message',obj)
        chat=message.get('chat',{})
        sender=obj.get('from',{})
        employee=sender.get('id')
        if not employee or sender.get('is_bot') or message.get('sender_chat'):
            return
        token=reply_chat.set(chat.get('id'))
        try:
            await self._handle(update,chat,sender)
        finally:
            reply_chat.reset(token)

    async def _handle(self,update,chat,sender):
        employee=sender['id']
        owner=employee==settings.telegram_staff_user_id
        command=update.get('message',{}).get('text','').strip().split(maxsplit=1)
        cmd=command[0].split('@')[0] if command else ''
        group=int(await db.get_state('telegram_support_group'))
        if cmd=='/bindgroup' and owner and chat.get('type') in ('group','supergroup'):
            if group and group!=chat['id']:
                await self.send('Уже подключена другая группа. Сначала отключите её командой /unbindgroup в личном чате бота.')
                return
            member=await self.call('getChatMember',{'chat_id':chat['id'],'user_id':employee})
            me=await self.call('getMe',{})
            bot_member=await self.call('getChatMember',{'chat_id':chat['id'],'user_id':me['id']})
            if member['status'] not in ('creator','administrator') or bot_member['status']!='administrator':
                await self.send('Для привязки вы и бот должны быть администраторами группы.')
                return
            await self.send('Подключить эту закрытую группу поддержки? Все её участники смогут видеть вопросы и брать их в работу. '
                            'Участники смогут добавлять и редактировать знания, каждый проверяет и подтверждает свой черновик.',
                            [[{'text':'Подключить группу','callback_data':'bindgroup:confirm'}]])
            return
        callback=update.get('callback_query')
        if callback and callback.get('data')=='bindgroup:confirm' and owner and chat.get('type') in ('group','supergroup'):
            member=await self.call('getChatMember',{'chat_id':chat['id'],'user_id':employee})
            if member['status'] not in ('creator','administrator') or (group and group!=chat['id']):return
            info=await self.call('getChat',{'chat_id':chat['id']})
            me=await self.call('getMe',{})
            bot_member=await self.call('getChatMember',{'chat_id':chat['id'],'user_id':me['id']})
            if info.get('username') or bot_member['status']!='administrator':
                await self.send('Используйте закрытую группу без публичного адреса и назначьте бота администратором.')
                return
            await db.set_state('telegram_support_group',chat['id'])
            await self.call('answerCallbackQuery',{'callback_query_id':callback['id']})
            await self.call('setMyCommands',{'scope':{'type':'chat','chat_id':chat['id']},'commands':[
                {'command':'queue','description':'Незавершённые обращения'},
                {'command':'answer','description':'Подготовить ответ по своему обращению'},
                {'command':'release','description':'Вернуть обращение в очередь'},
                {'command':'add','description':'Добавить информацию в базу знаний'},
                {'command':'knowledge','description':'Записи и ваш черновик'},
                {'command':'update','description':'Изменить существующую запись'},
                {'command':'cancel','description':'Отменить свой черновик'},
                {'command':'stats','description':'Аналитика обращений'},
                {'command':'backup','description':'Состояние резервного копирования'},
                {'command':'help','description':'Как работать с ботом'}]})
            await self.send('Группа подключена. Новые вопросы будут приходить сюда. /queue — незавершённые обращения. '
                            'Возьмите вопрос в работу, отправьте /answer номер текст и подтвердите черновик.')
            return
        private=authorized(update)
        if not private:
            if not group or chat.get('id')!=group or chat.get('type') not in ('group','supergroup'):return
            member=await self.call('getChatMember',{'chat_id':group,'user_id':employee})
            if member['status'] not in ('creator','administrator','member'):return
        if cmd=='/unbindgroup' and private:
            await db.set_state('telegram_support_group',0)
            await self.send('Группа отключена. Новые вопросы поступают в этот личный чат. Назначенные исполнители сохранены. /queue — список, /release номер — снять назначение.')
            return
        if cmd=='/queue':
            rows=await db.pending_staff_requests()
            if not rows:await self.send('Незавершённых обращений нет.')
            for row in rows:
                await self.send(f"Обращение: {row['id']}\nВопрос: {minimize(row['question'])}\nИсполнитель: {row['assigned_name'] or 'не назначен'}",
                                [[{'text':'Взять в работу','callback_data':f"claim:{row['id']}"}]])
            return
        if cmd=='/release':
            try:rid=str(uuid.UUID(command[1]))
            except (ValueError,IndexError):
                await self.send('Используйте /release номер_обращения.');return
            row=await db.release_request(rid,employee,owner)
            await self.send('Назначение снято, черновик сброшен. Вопрос снова доступен через /queue.' if row else 'Не удалось снять назначение: вопрос завершён, не назначен или закреплён за другим сотрудником.')
            return
        if callback and callback.get('data','').startswith('claim:'):
            try:rid=str(uuid.UUID(callback['data'].split(':',1)[1]))
            except ValueError:return
            row=await db.claim_request(rid,employee,sender.get('first_name') or str(employee))
            await self.call('answerCallbackQuery',{'callback_query_id':callback['id']})
            if row:
                await self.send(f"Обращение {rid} взял(а) {row['assigned_name']}.\n/answer {rid} ваше разъяснение\n/release {rid} — вернуть в очередь")
            else:
                row=await db.request_by_id(rid)
                await self.send(f"Обращение уже взято: {row.get('assigned_name') or 'исполнитель назначен'}." if row and row['status']!='approved' else 'Обращение уже завершено или не найдено.')
            return
        if re.fullmatch(r'/backup(?:@\w+)?',update.get('message',{}).get('text','').strip()):
            await self.send(await auto_backup.status())
            return
        if re.fullmatch(r'/stats(?:@\w+)?',update.get('message',{}).get('text','').strip()):
            await self.send(await analytics.report())
            return
        if await knowledge_admin.handle(self,update):
            return
        callback=update.get("callback_query")
        if callback:
            await self.call("answerCallbackQuery",{"callback_query_id":callback["id"]})
            parts=callback.get("data","").split(":")
            if len(parts)!=3 or parts[0] not in {"approve","edit"}:
                return
            try:
                rid=str(uuid.UUID(parts[1])); version=int(parts[2])
            except ValueError:
                return
            row=await db.request_by_id(rid)
            if not row or row["status"]=="approved":
                await self.send("Эта запись уже обработана.")
                return
            if row.get('assigned_to')!=employee and (group or row.get('assigned_to') is not None):
                await self.send('Подтвердить или исправить ответ может только сотрудник, взявший вопрос в работу.')
                return
            if row["draft_version"]!=version:
                await self.send("Это устаревший черновик. Используйте кнопки под последней версией.")
                return
            if parts[0]=="edit":
                await self.send(f"Отправьте исправленное разъяснение:\n/answer {rid} исправленный текст")
                return
            embedding=await self.llm.embed(row["draft"],kind="doc")
            await db.approve(rid,version,employee,embedding)
            # The outbox handles a failure to deliver the acknowledgement.
            await self.deliver_pending()
            return
        text=update.get("message",{}).get("text","")
        if text.startswith("/start") or text.startswith("/help"):
            if not private:
                await self.send('Нажмите «Взять в работу» под вопросом, затем /answer номер текст. '
                                'Проверьте черновик и подтвердите его. /queue — обращения, /release номер — вернуть вопрос, '
                                '/stats — аналитика. /add — добавить знания, /knowledge — записи и ваш черновик, '
                                '/update номер — изменить запись, /cancel — отменить ваш черновик.',knowledge_admin.MENU)
                return
            await self.send("Бот подключён к базе знаний СтройкAI. Вопросы из веб-чата будут приходить сюда. "
                            "Для ответа используйте /answer номер_обращения текст. "
                            "Проверьте черновик и нажмите «Подтвердить» или «Исправить».\n\n"
                            "/queue — незавершённые обращения.\n"
                            "/release номер — снять назначение и сбросить черновик.\n"
                            "/bindgroup — подключить закрытую группу (отправьте в самой группе).\n"
                            "/unbindgroup — отключить группу (в личном чате).\n"
                            "/add — добавить информацию без обращения пользователя.\n"
                            "/knowledge — записи сотрудника и текущий черновик.\n"
                            "/update идентификатор — заменить запись сотрудника.\n"
                            "/cancel — отменить редактирование базы.\n"
                            "/stats — результаты и время решения вопросов.\n"
                            "/backup — состояние автоматических копий.",knowledge_admin.MENU)
            return
        match=re.fullmatch(r"/answer(?:@\w+)?\s+([0-9a-fA-F-]{36})\s+([\s\S]+)",text)
        if not match:
            if not private:
                if text.startswith('/'):
                    await self.send('В группе: /queue, /answer номер текст, /release номер, /stats, /add, /knowledge, /update, /cancel, /help.',knowledge_admin.MENU)
                return
            await self.send("Для ответа используйте /answer номер_обращения текст. "
                            "Для добавления знаний используйте /add. /knowledge — записи и черновик.",knowledge_admin.MENU)
            return
        try:
            rid=str(uuid.UUID(match[1]))
        except ValueError:
            return
        reply=match[2].strip()
        if not 1<=len(reply)<=6000:
            await self.send("Разъяснение должно содержать от 1 до 6000 символов.")
            return
        row=await db.request_by_id(rid)
        if not row or row["status"]=="approved":
            await self.send("Обращение не найдено или уже завершено.")
            return
        if row.get('assigned_to')!=employee and (group or row.get('assigned_to') is not None):
            await self.send('Сначала возьмите вопрос в работу. Если он занят другим сотрудником, дождитесь освобождения.')
            return
        title,draft=await self.llm.draft(minimize(row["question"]),minimize(reply))
        row=await db.save_draft(rid,title,draft,employee,row['draft_version'])
        if row is None:
            await self.send("Обращение завершено, передано другому сотруднику или черновик изменился. Проверьте /queue.")
            return
        version=row["draft_version"]
        await self.send(f"Черновик для обращения {rid}\n\n{title}\n\n{draft}\n\n"
                        "Проверьте правильность и отсутствие частных данных. Подтверждённый текст станет общим знанием "
                        "и будет отправлен пользователю.",[[
                            {"text":"Подтвердить","callback_data":f"approve:{rid}:{version}"},
                            {"text":"Исправить","callback_data":f"edit:{rid}:{version}"}]])

    async def run(self):
        # One long-poll consumer per database, even if the app is accidentally started twice.
        while True:
            try:
                async with db.connection() as lock_conn:
                    row=await (await lock_conn.execute("SELECT pg_try_advisory_lock(73492011) AS locked")).fetchone()
                    if not row["locked"]:
                        await asyncio.sleep(5)
                        continue
                    await self.call('setMyCommands',{'scope':{'type':'chat','chat_id':settings.telegram_staff_chat_id},
                        'commands':[
                            {'command':'queue','description':'Незавершённые обращения'},
                            {'command':'release','description':'Снять назначение обращения'},
                            {'command':'backup','description':'Состояние автоматических резервных копий'},
                            {'command':'stats','description':'Оценки ответов и время решения вопросов'},
                            {'command':'add','description':'Добавить информацию в базу знаний'},
                            {'command':'knowledge','description':'Записи сотрудника и текущий черновик'},
                            {'command':'update','description':'Заменить запись по её идентификатору'},
                            {'command':'cancel','description':'Отменить редактирование базы знаний'},
                            {'command':'help','description':'Инструкция по работе с ботом'},
                            {'command':'answer','description':'Ответить на обращение пользователя'}]})
                    while True:
                        await self.deliver_pending()
                        offset=int(await db.get_state("telegram_offset"))
                        updates=await self.call("getUpdates",{"offset":offset,"timeout":20,
                            "allowed_updates":["message","callback_query"]})
                        for update in updates:
                            try:
                                await self.handle(update)
                            except (ProviderError,db.BusyError) as exc:
                                await self.send(str(exc))
                            except Exception as exc:
                                logger.warning("Telegram handler failed: %s",type(exc).__name__)
                                await self.send("Не удалось обработать действие. Повторите команду или подтверждение.")
                            await db.set_state("telegram_offset",update["update_id"]+1)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Telegram worker waiting after %s",type(exc).__name__)
                await asyncio.sleep(5)
