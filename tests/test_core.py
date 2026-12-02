import asyncio
import json
import uuid

import psycopg
import httpx
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from app import db
from app.config import settings
from app.llm import parse_answer, ProviderError
from app.privacy import minimize
from app.telegram import authorized, TelegramWorker
from app.conversation import smalltalk
from scripts.ingest import split_text


def test_sources_cannot_be_invented():
    fragments=[{'title':'Инструкция','url':'https://docs.stroykai.com/', 'document_id':'1'}]
    for ids in ([], [2], [True], [-1]):
        with pytest.raises(ProviderError):
            parse_answer(json.dumps({'status':'answer','text':'Ответ','source_ids':ids}),fragments)
    answer=parse_answer(json.dumps({'status':'answer','text':'Ответ','source_ids':[1,1]}),fragments)
    assert len(answer['sources'])==1


def test_contacts_and_keys_removed():
    text=minimize('test@example.com +7 (999) 123-45-67 пароль: abc123')
    assert 'example.com' not in text and '123-45' not in text and 'abc123' not in text


def test_question_normalization_keeps_new_requests():
    assert db.normalized_question('Спасибо! еще один вопрос: Как настроить согласование?')==db.normalized_question('Как настроить согласование?')
    assert db.normalized_question('Выясните у специалиста: как настроить согласование?')!=db.normalized_question('Как настроить согласование?')


def test_smalltalk_does_not_swallow_questions():
    assert smalltalk('А можно ещё вопрос?')
    assert smalltalk('Спасибо!!!')
    assert smalltalk('Спасибо, а как восстановить пароль?') is None
    assert smalltalk('Здравствуйте! У меня ошибка при входе.') is None


def test_staff_identity(monkeypatch):
    monkeypatch.setattr(settings,'telegram_bot_token',SecretStr('test'))
    monkeypatch.setattr(settings,'telegram_staff_chat_id',42)
    monkeypatch.setattr(settings,'telegram_staff_user_id',43)
    assert authorized({'message':{'chat':{'id':42},'from':{'id':43}}})
    assert not authorized({'message':{'chat':{'id':42},'from':{'id':99}}})
    assert not authorized({'message':{'chat':{'id':99},'from':{'id':43}}})


@pytest.mark.asyncio
async def test_split_preserves_words_and_bounds():
    text=' '.join('слово'+str(i) for i in range(800))
    async def count(value):
        return len(value.split())
    chunks=await split_text(text,count,maximum=50,overlap=10)
    assert len(chunks)>1
    assert all(len(c.split())<=50 and c in text for c in chunks)
    assert set(text.split()) <= set(' '.join(chunks).split())


@pytest.mark.asyncio
async def test_delivery_serialized(monkeypatch):
    worker=TelegramWorker(None)
    active=0
    peak=0
    async def deliver():
        nonlocal active,peak
        active+=1
        peak=max(peak,active)
        await asyncio.sleep(.01)
        active-=1
    monkeypatch.setattr(worker,'_deliver_pending',deliver)
    try:
        await asyncio.gather(worker.deliver_pending(),worker.deliver_pending())
        assert peak==1
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_real_database_approval_and_isolation(monkeypatch):
    # Only the dedicated, disposable test database may be cleared.
    config=conninfo_to_dict(settings.database_url.get_secret_value())
    assert config.get('host') in ('localhost','127.0.0.1') and config.get('port')=='55432'
    with psycopg.connect(make_conninfo(**(config | {'dbname':'postgres'})),autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname='stroykai_test'").fetchone():
            conn.execute('CREATE DATABASE stroykai_test')
    monkeypatch.setattr(settings,'database_url',SecretStr(make_conninfo(**(config | {'dbname':'stroykai_test'}))))
    await db.initialize()
    async with db.connection() as conn:
        await conn.execute('TRUNCATE staff_requests,fragments,documents,messages,sessions,app_state,api_usage CASCADE')
    sid=await db.create_session('test-a')
    other=await db.create_session('test-b')
    profile={'name':'Анна','company':'Учебная компания','position':'Инженер'}
    await db.save_profile(sid,profile)
    await db.save_profile(sid,profile)
    assert len((await db.history(sid))['messages'])==1
    assert 'Анна' in (await db.history(sid))['messages'][0]['text']
    assert await db.get_profile(other)=={}
    uid,message=await db.start_question(sid,'Как найти задачу?')
    assert (await db.history(other))['messages']==[]
    assert await db.get_session('test-a')==sid
    assert await db.get_session('incorrect') is None
    with pytest.raises(db.BusyError):
        await db.start_question(sid,'Одновременный вопрос')
    rid=await db.create_staff_request(sid,uid,str(message['id']),'Как найти задачу?',[])
    assert (await db.request_by_id(rid))['profile']==profile
    await db.save_profile(sid,{**profile,'company':'Другая компания'})
    assert (await db.request_by_id(rid))['profile']['company']=='Учебная компания'
    vec=[1.0]+[0.0]*255
    first=await db.save_draft(rid,'Поиск','Введите название в поле поиска.')
    assert await db.approved_answer('Как найти задачу?') is None
    assert await db.search(vec)==[]
    revised=await db.save_draft(rid,'Поиск','Введите название или описание в поле поиска.')
    with pytest.raises(db.BusyError):
        await db.approve(rid,first['draft_version'],43,vec)
    results=await asyncio.gather(*[db.approve(rid,revised['draft_version'],43,vec) for _ in range(2)])
    assert sum(r is not None for r in results)==1
    assert len(await db.search(vec))==1
    saved=await db.approved_answer('  Как  найти задачу? ')
    assert saved['text']==revised['draft'] and len(saved['sources'])==1
    assert await db.approved_answer('Выясните у специалиста, как найти задачу?') is None
    history=await db.history(sid)
    assert history['messages'][-1]['text']==revised['draft']
    assert history['messages'][-1]['status']=='done' and history['pending']==[]
    assert (await db.history(other))['messages']==[]
    assert len(await db.unnotified())==1
    await db.mark_notified(rid)
    assert await db.unnotified()==[]
    await db.finish_guide(sid,str(message['id']),{'mode':'step','index':0},'Шаг 1',[],[{'text':'Шаг 1','images':[]}])
    assert (await db.get_guide(sid))['index']==0
    assert await db.get_guide(other)=={}
    assert (await db.history(sid))['messages'][-1]['blocks'][0]['text']=='Шаг 1'
    await db.clear_guide(sid)
    # Exercise HTTP routes without any model or Telegram network calls.
    from app.main import app, COOKIE
    monkeypatch.setattr(settings,'yandex_api_key',SecretStr(''))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        client.cookies.set(COOKIE,'test-a')
        response=await client.post('/api/messages',json={'text':'А можно ещё вопрос?'})
        assert response.status_code==202
        assert response.json()['text']=='Конечно! Напишите ваш вопрос.'
        assert response.json()['status']=='done'
        assert (await client.get('/api/profile')).json()['name']=='Анна'
        response=await client.put('/api/profile',json={**profile,'name':'   '})
        assert response.status_code==422
        client.cookies.set(COOKIE,'test-b')
        assert (await client.get('/api/profile')).json()=={}
        assert (await client.post('/api/messages',json={'text':'Спасибо'})).status_code==409


@pytest.mark.asyncio
async def test_staff_receives_profile(monkeypatch):
    sent=[]
    async def requests():
        return [{'id':'test-request','question':'Учебный вопрос','context':[],
                 'profile':{'name':'Анна','company':'Компания А','position':'Инженер'}}]
    async def empty(): return []
    async def mark(_): pass
    async def send(text,buttons=None): sent.append(text)
    monkeypatch.setattr(db,'requests_to_send',requests)
    monkeypatch.setattr(db,'unnotified',empty)
    monkeypatch.setattr(db,'mark_sent',mark)
    worker=TelegramWorker(None)
    monkeypatch.setattr(worker,'send',send)
    try:
        await worker.deliver_pending()
        assert all(value in sent[0] for value in ['Имя: Анна','Компания: Компания А','Должность: Инженер','Учебный вопрос'])
    finally:
        await worker.close()
