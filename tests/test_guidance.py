import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app import db, guidance
from app.llm import parse_answer, ProviderError


@pytest.mark.asyncio
async def test_guide_does_not_skip_steps(monkeypatch):
    state={'mode':'choice','question':'Как выполнить действие?','intro':'Инструкция',
           'steps':[{'text':'Откройте форму','images':[]},{'text':'Заполните поле','images':[]}],
           'index':0,'sources':[],'fragments':[]}
    saved=[]
    async def get(_):return copy.deepcopy(state)
    async def finish(sid,mid,new,text,sources=None,blocks=None,feedback=False):
        state.clear();state.update(copy.deepcopy(new));saved.append(text)
    monkeypatch.setattr(db,'get_guide',get)
    monkeypatch.setattr(db,'finish_guide',finish)
    llm=SimpleNamespace(guide_action=AsyncMock(return_value={'action':'help','query':'Где форма?'}),
        answer=AsyncMock(return_value={'status':'answer','text':'Откройте меню.','sources':[]}))
    await guidance.handle('s','m','проведи по шагам',llm)
    assert state['index']==0 and state['mode']=='step'
    await guidance.handle('s','m','Не вижу кнопку',llm)
    assert state['index']==0
    await guidance.handle('s','m','готово',llm)
    assert state['index']==1
    await guidance.handle('s','m','назад',llm)
    assert state['index']==0
    await guidance.handle('s','m','инструкцию сразу',llm)
    assert state['mode']=='full'
    await guidance.handle('s','m','проведи по шагам',llm)
    assert state['index']==0
    await guidance.handle('s','m','готово',llm)
    await guidance.handle('s','m','готово',llm)
    assert state['mode']=='finished'
    assert 'все шаги' in saved[-1]


def test_images_are_bound_to_cited_source():
    fragments=[{'document_id':'1','title':'A','url':'https://docs.stroykai.com/a','media':[
        {'id':'image-a','url':'/static/knowledge-images/a.png','caption':'A'}]},
        {'document_id':'2','title':'B','url':'https://docs.stroykai.com/b','media':[
        {'id':'image-b','url':'/static/knowledge-images/b.png','caption':'B'}]}]
    data={'status':'answer','text':'Инструкция','source_ids':[1], 'procedure':True,
          'steps':[{'text':'Первый шаг','source_ids':[1],'image_ids':['image-a']},
                   {'text':'Второй шаг','source_ids':[1],'image_ids':[]}]}
    assert len(parse_answer(json.dumps(data),fragments)['steps'][0]['images'])==1
    data['steps'][0]['image_ids']=['image-b']
    with pytest.raises(ProviderError):parse_answer(json.dumps(data),fragments)

@pytest.mark.asyncio
async def test_bad_illustration_falls_back_to_validated_text(monkeypatch):
    from app.llm import YandexClient
    fragments=[{'document_id':'1','title':'Instruction','text':'Откройте форму. Сохраните.',
                'url':'https://docs.stroykai.com/a','media':[]}]
    data={'status':'answer','text':'Инструкция','source_ids':[1],'procedure':True,
          'steps':[{'text':'Откройте форму','source_ids':[1],'image_ids':['invented']},
                   {'text':'Сохраните','source_ids':[1],'image_ids':[]}]}
    client=YandexClient()
    try:
        monkeypatch.setattr(client,'complete',AsyncMock(return_value=json.dumps(data)))
        answer=await client.answer('Вопрос',[],fragments)
        assert answer['status']=='answer'
        assert all(not step['images'] for step in answer['steps'])
        # A bad image must not mask an unsupported subsequent step.
        data['steps'][1]['source_ids']=[2]
        monkeypatch.setattr(client,'complete',AsyncMock(return_value=json.dumps(data)))
        with pytest.raises(ProviderError):
            await client.answer('Вопрос',[],fragments)
    finally:
        await client.close()
