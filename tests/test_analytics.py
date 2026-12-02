import uuid
from unittest.mock import AsyncMock
from types import SimpleNamespace
import httpx
import psycopg
import pytest
from pydantic import SecretStr
from psycopg.conninfo import conninfo_to_dict,make_conninfo
from app import db,analytics,guidance
from app.config import settings
from app.main import app,COOKIE

@pytest.mark.asyncio
async def test_feedback_is_scoped_deduplicated_and_timed(monkeypatch):
    config=conninfo_to_dict(settings.database_url.get_secret_value())
    assert config.get('host') in ('localhost','127.0.0.1') and config.get('port')=='55432'
    with psycopg.connect(make_conninfo(**(config|{'dbname':'postgres'})),autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname='stroykai_test'").fetchone():c.execute('CREATE DATABASE stroykai_test')
    monkeypatch.setattr(settings,'database_url',SecretStr(make_conninfo(**(config|{'dbname':'stroykai_test'}))))
    await db.initialize()
    async with db.connection() as c:await c.execute('TRUNCATE sessions,documents,app_state,api_usage CASCADE')
    sid=await db.create_session('outcome-a');other=await db.create_session('outcome-b')
    uid,m=await db.start_question(sid,'Как добавить договор?');mid=str(m['id'])
    cid=await analytics.attach_case(sid,uid,mid)
    await analytics.describe(cid,[{'title':'Добавление договора'}])
    assert await analytics.save_feedback(sid,mid,'yes') is None
    await db.finish_message(mid,'Нажмите «Добавить договор».',feedback=True)
    async with db.connection() as c:
        await c.execute("UPDATE messages SET created_at=now()-interval '10 minutes' WHERE id=%s",(uid,))
        await c.execute("UPDATE support_cases SET started_at=now()-interval '5 minutes' WHERE id=%s",(cid,))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        client.cookies.set(COOKIE,'outcome-b')
        assert (await client.post(f'/api/messages/{mid}/feedback',json={'value':'yes'})).status_code==404
        client.cookies.set(COOKIE,'outcome-a')
        assert (await client.post(f'/api/messages/{mid}/feedback',json={'value':'invalid'})).status_code==422
        assert (await client.post(f'/api/messages/{mid}/feedback',json={'value':'partial'})).status_code==200
        assert (await client.post(f'/api/messages/{mid}/feedback',json={'value':'yes'})).status_code==200
        assert (await client.post(f'/api/messages/{mid}/feedback',json={'value':'yes'})).status_code==200
    summary=await analytics.summary();c=summary['counts']
    assert c['total']==1 and c['yes']==1 and c['partial']==0
    assert 299<c['median_question_seconds']<305 and 599<c['median_chat_seconds']<605
    async with db.connection() as conn:
        assert (await(await conn.execute('SELECT count(*) AS n FROM answer_feedback')).fetchone())['n']==1
    # A follow-up stays in the same case, a separate task starts a new case.
    u2,m2=await db.start_question(sid,'Не вижу кнопку');m2id=str(m2['id'])
    assert await analytics.attach_case(sid,u2,m2id,followup=True)==cid
    await db.finish_message(m2id,'Кнопка на странице проекта.',feedback=True)
    await analytics.save_feedback(sid,m2id,'no')
    assert (await analytics.summary())['counts']['no']==1
    u3,m3=await db.start_question(sid,'Как удалить КС-3?');m3id=str(m3['id'])
    cid2=await analytics.attach_case(sid,u3,m3id)
    assert cid2!=cid
    rid=await db.create_staff_request(sid,u3,m3id,'Вопрос сотруднику',[])
    await analytics.describe(cid2,escalated=True)
    c=(await analytics.summary())['counts']
    assert c['escalated']==1 and c['delivered']==0 and c['unrated']==1
    await db.mark_sent(rid)
    assert (await analytics.summary())['counts']['delivered']==1
    vec=[1.0]+[0.0]*255
    draft=await db.save_draft(rid,'КС-3','Проверенный ответ')
    await db.approve(rid,draft['draft_version'],43,vec)
    assert await analytics.save_feedback(sid,m3id,'yes')
    assert (await analytics.summary())['counts']['yes']==1
    assert all(m['case_id'] is None or str(m['case_id']) in {cid,cid2} for m in (await db.history(sid))['messages'])
    assert (await db.history(other))['messages']==[]
    assert 'Переданы в Telegram: 1' in await analytics.report()

@pytest.mark.asyncio
async def test_button_state_stale_clicks_and_last_step_feedback(monkeypatch):
    config=conninfo_to_dict(settings.database_url.get_secret_value())
    assert config.get('host') in ('localhost','127.0.0.1') and config.get('port')=='55432'
    monkeypatch.setattr(settings,'database_url',SecretStr(make_conninfo(**(config|{'dbname':'stroykai_test'}))))
    await db.initialize()
    sid=await db.create_session('guide-'+str(uuid.uuid4()))
    uid,m=await db.start_question(sid,'Инструкция');mid=str(m['id']);cid=await analytics.attach_case(sid,uid,mid)
    answer={'steps':[{'text':'Откройте форму','images':[]},{'text':'Сохраните','images':[]}], 'sources':[],'case_id':cid}
    await guidance.offer(sid,mid,'Инструкция',answer,[],'Инструкция')
    row=(await db.history(sid))['messages'][-1]
    assert row['actions_active'] and len(row['actions'])==2 and not row['feedback_enabled']
    _,m2=await db.start_question(sid,'проведи по шагам',mid)
    llm=SimpleNamespace(guide_action=AsyncMock(),answer=AsyncMock())
    await guidance.handle(sid,str(m2['id']),'проведи по шагам',llm)
    with pytest.raises(db.BusyError):await db.start_question(sid,'инструкцию сразу',mid)
    for _ in range(2):
        state=await db.get_guide(sid)
        _,next_m=await db.start_question(sid,'готово',state['message_id'])
        await guidance.handle(sid,str(next_m['id']),'готово',llm)
    row=(await db.history(sid))['messages'][-1]
    assert row['feedback_enabled'] and str(row['case_id'])==cid
    assert await analytics.save_feedback(sid,str(row['id']),'yes')
    llm.guide_action.assert_not_awaited();llm.answer.assert_not_awaited()
