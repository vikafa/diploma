from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app import db, analytics
from app.config import settings
from app.main import app, process_question, Profile


@pytest.mark.asyncio
@pytest.mark.parametrize('intent',['social','clarify','offtopic','staff','search'])
async def test_routing_before_search(monkeypatch,intent):
    monkeypatch.setattr(analytics,'attach_case',AsyncMock(return_value='case'))
    monkeypatch.setattr(analytics,'describe',AsyncMock())
    monkeypatch.setattr(db,'get_guide',AsyncMock(return_value={}))
    prior=[{'id':'old-user','role':'user','text':'Как изменить спецификацию?','status':'done'},
           {'id':'old-answer','role':'assistant','text':'Откройте меню спецификации.','status':'done'}]
    monkeypatch.setattr(db,'history',AsyncMock(return_value={'messages':prior}))
    finished=AsyncMock()
    staff=AsyncMock()
    search=AsyncMock(return_value=[{'text':'Инструкция'}])
    monkeypatch.setattr(db,'finish_message',finished)
    monkeypatch.setattr(db,'create_staff_request',staff)
    monkeypatch.setattr(db,'search',search)
    monkeypatch.setattr(db,'approved_answer',AsyncMock(return_value=None))
    monkeypatch.setattr(settings,'telegram_staff_chat_id',0)
    llm=SimpleNamespace(understand=AsyncMock(return_value={
        'intent':intent,'social':'wellbeing','query':'Как перенести спецификацию?',
        'text':'Что именно вы хотите сделать?'}),
        embed=AsyncMock(return_value=[1]),
        answer=AsyncMock(return_value={'status':'answer','text':'Инструкция','sources':[]}))
    monkeypatch.setattr(app.state,'llm',llm,raising=False)
    await process_question('sid','uid','mid','А как её перенести?')
    assert len(llm.understand.call_args.args[1])==2
    if intent=='search':
        llm.embed.assert_awaited_once_with('Как перенести спецификацию?',kind='query')
        staff.assert_not_awaited()
    elif intent=='staff':
        llm.embed.assert_not_awaited()
        staff.assert_awaited_once()
    else:
        llm.embed.assert_not_awaited()
        staff.assert_not_awaited()
        assert finished.call_args.args[2]==('clarify' if intent=='clarify' else 'done')


def test_profile_does_not_require_or_store_project():
    assert Profile(name='Анна',company='Компания',position='Инженер',project='Старое поле').model_dump()=={
        'name':'Анна','company':'Компания','position':'Инженер'}
