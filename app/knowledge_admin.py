"""Staff-only knowledge editing. Authorization is enforced by TelegramWorker first."""
import re
import uuid
from . import db
from .config import settings
from .privacy import minimize
from scripts.ingest import split_text

MENU=[[{'text':'Добавить информацию','callback_data':'knowledge:add'},
       {'text':'Мои записи','callback_data':'knowledge:list'}]]
PROMPT=('Отправьте одним текстовым сообщением:\n'
        'первая строка — название инструкции,\nостальные строки — сама инструкция.\n\n'
        'До 150 символов в названии и 3500 в тексте. Не включайте персональные данные и секреты. '
        'После этого я покажу текст для проверки. До подтверждения он не попадёт в поиск.\n'
        '/cancel — отменить. /knowledge — вернуться к черновику.')

async def preview(worker,row):
    rid=str(row['id']);v=row['version']
    await worker.send(('Замена существующей записи' if row['target_id'] else 'Новая запись')+
        f"\n\n{row['title']}\n\n{row['text']}\n\n"
        'Это общий материал для всех пользователей. Проверьте факты и отсутствие частных данных. '
        'В базу будет сохранён именно этот текст.',[[
        {'text':'Подтвердить','callback_data':f'kbpublish:{rid}:{v}'},
        {'text':'Исправить','callback_data':f'kbedit:{rid}:{v}'},
        {'text':'Отменить','callback_data':f'kbcancel:{rid}:{v}'}]])

async def handle(worker,update):
    obj=update.get('callback_query') or update.get('message') or {}
    employee=obj.get('from',{}).get('id')
    if not employee:
        return False
    callback=update.get('callback_query')
    action=callback.get('data','') if callback else ''
    text=update.get('message',{}).get('text','').strip()
    command=text.split(maxsplit=1)[0].split('@')[0] if text else ''
    if callback and (action.startswith('knowledge:') or action.startswith(('kbpublish:','kbedit:','kbcancel:'))):
        await worker.call('answerCallbackQuery',{'callback_query_id':callback['id']})
    if action=='knowledge:add' or command=='/add':
        await db.begin_knowledge(employee)
        await worker.send(PROMPT)
        return True
    if command=='/update':
        try:target=str(uuid.UUID(text.split(maxsplit=1)[1]))
        except (ValueError,IndexError):
            await worker.send('Используйте /update идентификатор_записи. Идентификаторы — в /knowledge.')
            return True
        await db.begin_knowledge(employee,target)
        old=await db.knowledge(target)
        await worker.send(f"Текущая запись: {old['title']}\n\n{old['text']}\n\n"+PROMPT)
        return True
    if action=='knowledge:list' or command=='/knowledge':
        draft=await db.knowledge_draft(employee)
        if draft:
            if draft['status']=='draft':await preview(worker,draft)
            else:await worker.send(PROMPT)
        rows=await db.list_staff_knowledge()
        await worker.send('Последние 10 записей сотрудника:\n\n'+('\n\n'.join(f"{r['title']}\n/update {r['id']}" for r in rows) or 'Записей пока нет.')+
            '\n\nДля добавления новой записи: /add. Для изменения отправьте указанную команду /update.',MENU)
        return True
    if command=='/cancel':
        row=await db.knowledge_draft(employee)
        if row:await db.change_knowledge(employee,row['id'],row['version'],'cancelled')
        await worker.send('Редактирование базы знаний отменено. Опубликованные записи не изменены.',MENU)
        return True
    if action.startswith(('kbpublish:','kbedit:','kbcancel:')):
        try:
            kind,rid,version=action.split(':');rid=str(uuid.UUID(rid));version=int(version)
        except ValueError:return True
        row=await db.knowledge_draft(employee,rid)
        if not row:
            await worker.send('Черновик не найден. Отправьте /knowledge.');return True
        if row['status']=='published':
            await worker.send(f"Запись уже сохранена. Идентификатор: {row['document_id']}",MENU);return True
        if row['version']!=version or row['status']!='draft':
            await worker.send('Эти кнопки устарели. Отправьте /knowledge.');return True
        if kind!='kbpublish':
            await db.change_knowledge(employee,rid,version,'editing' if kind=='kbedit' else 'cancelled')
            await worker.send(PROMPT if kind=='kbedit' else 'Черновик отменён. Запись в базе не изменена.')
            return True
        async def count(value):
            model=settings.yandex_model
            uri=model if model.startswith('gpt://') else f'gpt://{settings.yandex_folder_id}/{model}'
            data=await worker.llm._post('tokenize',{'modelUri':uri,'text':value})
            return len(data['tokens'])
        chunks=await split_text(row['title']+'\n\n'+row['text'],count)
        vectors=[await worker.llm.embed(chunk,kind='doc') for chunk in chunks]
        did=await db.publish_knowledge(employee,rid,version,chunks,vectors)
        await worker.send(f'Запись сохранена и доступна Киту для поиска.\nИдентификатор: {did}\nДля изменения: /update {did}',MENU)
        return True
    if text and not text.startswith('/'):
        row=await db.knowledge_draft(employee)
        if row and row['status']=='editing':
            parts=text.split('\n',1)
            if len(parts)!=2 or not 1<=len(parts[0].strip())<=150 or not 1<=len(parts[1].strip())<=3500:
                await worker.send('Нужны название (до 150 символов) и текст с новой строки (до 3500 символов).\n'+PROMPT)
                return True
            title,body=(minimize(p.strip()) for p in parts)
            row=await db.change_knowledge(employee,row['id'],row['version'],'draft',title,body)
            await preview(worker,row)
            return True
    return False
