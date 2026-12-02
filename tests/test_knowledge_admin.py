import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict,make_conninfo
from pydantic import SecretStr
from app import db
from app.config import settings
from app.telegram import TelegramWorker

@pytest.mark.asyncio
async def test_staff_can_publish_edit_cancel_and_resume(monkeypatch):
    config=conninfo_to_dict(settings.database_url.get_secret_value())
    assert config.get('host') in ('localhost','127.0.0.1') and config.get('port')=='55432'
    with psycopg.connect(make_conninfo(**(config|{'dbname':'postgres'})),autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname='stroykai_test'").fetchone():conn.execute('CREATE DATABASE stroykai_test')
    monkeypatch.setattr(settings,'database_url',SecretStr(make_conninfo(**(config|{'dbname':'stroykai_test'}))))
    monkeypatch.setattr(settings,'telegram_bot_token',SecretStr('test'))
    monkeypatch.setattr(settings,'telegram_staff_chat_id',42)
    monkeypatch.setattr(settings,'telegram_staff_user_id',43)
    await db.initialize()
    async with db.connection() as conn:
        await conn.execute('TRUNCATE documents,sessions,app_state,api_usage,knowledge_drafts,knowledge_revisions CASCADE')
    vec=[1.0]+[0.0]*255
    llm=SimpleNamespace(embed=AsyncMock(return_value=vec),_post=AsyncMock(return_value={'tokens':[1]}))
    worker=TelegramWorker(llm)
    monkeypatch.setattr(worker,'send',AsyncMock())
    monkeypatch.setattr(worker,'call',AsyncMock())
    def message(text,sender=43):return {'message':{'text':text,'chat':{'id':42},'from':{'id':sender}}}
    def callback(action,row):return {'callback_query':{'id':'test','data':f"{action}:{row['id']}:{row['version']}",'from':{'id':43},'message':{'chat':{'id':42}}}}
    try:
        await worker.handle(message('/add',99))
        assert await db.knowledge_draft(43) is None
        await worker.handle(message('/add'))
        await worker.handle(message('Инструкция\nОткройте раздел. Контакт test@example.com.'))
        row=await db.knowledge_draft(43)
        assert row['status']=='draft' and 'example.com' not in row['text']
        assert await db.search(vec)==[]
        # Worker recreation does not lose the draft.
        assert (await db.knowledge_draft(43))['id']==row['id']
        await worker.handle(callback('kbedit',row))
        await worker.handle(callback('kbpublish',row))
        llm.embed.assert_not_awaited()
        await worker.handle(message('Инструкция\nОткройте раздел и нажмите «Добавить».'))
        ready=await db.knowledge_draft(43)
        await asyncio.gather(worker.handle(callback('kbpublish',ready)),worker.handle(callback('kbpublish',ready)))
        rows=await db.list_staff_knowledge()
        assert len(rows)==1
        did=str(rows[0]['id'])
        assert len(await db.search(vec))==1
        calls=llm.embed.await_count
        await worker.handle(callback('kbpublish',ready))
        assert llm.embed.await_count==calls
        await worker.handle(message('/update '+did))
        await worker.handle(message('Уточнённая инструкция\nОткройте раздел и нажмите «Создать».'))
        revised=await db.knowledge_draft(43)
        assert 'Добавить' in (await db.knowledge(did))['text']
        await worker.handle(callback('kbpublish',revised))
        assert 'Создать' in (await db.knowledge(did))['text']
        async with db.connection() as conn:
            old=await(await conn.execute('SELECT text FROM knowledge_revisions WHERE document_id=%s',(did,))).fetchone()
            assert 'Добавить' in old['text']
        await worker.handle(message('/update '+did))
        await worker.handle(message('/cancel'))
        assert await db.knowledge_draft(43) is None
        assert 'Создать' in (await db.knowledge(did))['text']
        # Curated documentation is not editable through the staff replacement flow.
        official=await db.upsert_document('Справка','Текст','https://docs.stroykai.com/test',['Текст'],[vec])
        with pytest.raises(db.BusyError):await db.begin_knowledge(43,official)
    finally:await worker.close()
