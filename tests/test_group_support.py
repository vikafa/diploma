import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from app import db
from app.config import settings
from app.telegram import TelegramWorker


@pytest.mark.asyncio
async def test_group_claims_permissions_and_concurrent_knowledge(monkeypatch):
    config=conninfo_to_dict(settings.database_url.get_secret_value())
    assert config.get('host') in ('localhost','127.0.0.1') and config.get('port')=='55432'
    with psycopg.connect(make_conninfo(**(config|{'dbname':'postgres'})),autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname='stroykai_test'").fetchone():
            conn.execute('CREATE DATABASE stroykai_test')
    monkeypatch.setattr(settings,'database_url',SecretStr(make_conninfo(**(config|{'dbname':'stroykai_test'}))))
    monkeypatch.setattr(settings,'telegram_bot_token',SecretStr('test'))
    monkeypatch.setattr(settings,'telegram_staff_chat_id',42)
    monkeypatch.setattr(settings,'telegram_staff_user_id',43)
    await db.initialize()
    async with db.connection() as conn:
        await conn.execute('TRUNCATE documents,sessions,app_state,api_usage,knowledge_drafts,knowledge_revisions CASCADE')
    await db.set_state('telegram_support_group',-100)
    sid=await db.create_session('group-test')
    await db.save_profile(sid,{'name':'Тест','company':'Тест','position':'Тест'})
    uid,msg=await db.start_question(sid,'Как настроить проверку?')
    rid=await db.create_staff_request(sid,uid,str(msg['id']),'Как настроить проверку?',[])
    claims=await asyncio.gather(db.claim_request(rid,51,'Первый'),db.claim_request(rid,52,'Второй'))
    assert sum(r is not None for r in claims)==1
    owner=next(r['assigned_to'] for r in claims if r)
    other=52 if owner==51 else 51
    assert await db.save_draft(rid,'Чужой','Чужой текст',other,0) is None
    row=await db.save_draft(rid,'Инструкция','Проверенное объяснение',owner,0)
    vec=[1.0]+[0.0]*255
    with pytest.raises(db.BusyError):await db.approve(rid,row['draft_version'],other,vec)
    assert await db.release_request(rid,other) is None
    assert await db.release_request(rid,owner)
    assert await db.claim_request(rid,other,'Новый')
    assert await db.save_draft(rid,'Запоздалый','Ответ',owner,row['draft_version']) is None
    current=await db.request_by_id(rid)
    ready=await db.save_draft(rid,'Инструкция','Проверенное объяснение',other,current['draft_version'])
    did=await db.approve(rid,ready['draft_version'],other,vec)
    assert did and await db.claim_request(rid,owner,'Первый') is None
    assert (await db.history(sid))['messages'][-1]['status']=='done'

    # Independent editors cannot overwrite a newer published revision.
    drafts=await asyncio.gather(db.begin_knowledge(51,did),db.begin_knowledge(52,did))
    a=await db.change_knowledge(51,drafts[0]['id'],drafts[0]['version'],'draft','Первая','Первая версия')
    b=await db.change_knowledge(52,drafts[1]['id'],drafts[1]['version'],'draft','Вторая','Вторая версия')
    await db.publish_knowledge(51,a['id'],a['version'],['Первая версия'],[vec])
    with pytest.raises(db.BusyError):await db.publish_knowledge(52,b['id'],b['version'],['Вторая версия'],[vec])
    assert (await db.knowledge(did))['text']=='Первая версия'

    worker=TelegramWorker(SimpleNamespace(embed=AsyncMock(),draft=AsyncMock()))
    sent=AsyncMock();monkeypatch.setattr(worker,'send',sent)
    call=AsyncMock(return_value={'status':'member'});monkeypatch.setattr(worker,'call',call)
    def message(text,user=53,chat=-100):
        return {'message':{'text':text,'chat':{'id':chat,'type':'supergroup'},'from':{'id':user,'first_name':'Тест'}}}
    try:
        await worker.handle(message('/add'))
        await worker.handle(message('Инструкция\nНажмите кнопку.'))
        draft=await db.knowledge_draft(53)
        assert draft['status']=='draft'
        await worker.handle({'callback_query':{'id':'foreign','data':f"kbpublish:{draft['id']}:{draft['version']}",
            'from':{'id':54},'message':{'chat':{'id':-100,'type':'supergroup'}}}})
        worker.llm.embed.assert_not_awaited()
        assert (await db.knowledge_draft(53))['status']=='draft'
        await worker.handle(message('/add',user=55,chat=-200))
        assert await db.knowledge_draft(55) is None
        call.return_value={'status':'left'}
        await worker.handle(message('/add',user=55))
        assert await db.knowledge_draft(55) is None
    finally:
        await worker.close()
