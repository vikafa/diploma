"""A persisted cursor over a grounded plan, not a model-controlled step counter."""
import re
from . import db
from .conversation import smalltalk

CHOICE=('Как вам удобнее: получить всю инструкцию сразу или пройти её со мной по шагам?\n\n'
        'Выберите вариант кнопкой ниже. Можно также написать ответ сообщением.')


def actions_for(state):
    mode=state.get('mode')
    if mode=='choice':return [{'label':'Вся инструкция','text':'инструкцию сразу'}, {'label':'По шагам','text':'проведи по шагам'}]
    if mode=='step':
        buttons=[{'label':'Выполнено','text':'готово'}]
        if state.get('index',0)>0:buttons.append({'label':'Назад','text':'назад'})
        return buttons+[{'label':'Вся инструкция','text':'инструкцию сразу'}]
    if mode=='full':return [{'label':'Пройти по шагам','text':'проведи по шагам'}]
    if mode=='finished':return [{'label':'Показать инструкцию','text':'инструкцию сразу'}]
    return []


def explicit_mode(text):
    text=text.casefold()
    if re.search(r'(?:проведи|проведите|веди|помоги|помогите).*по шагам',text): return 'start'
    if re.search(r'(?:всю|полную) инструкцию|инструкцию сразу',text): return 'full'
    return None


async def display(sid,mid,state,action):
    sources=state['sources']
    if action=='full':
        state={**state,'mode':'full'}
        blocks=[{'text':f"{i+1}. {step['text']}",'images':step['images']} for i,step in enumerate(state['steps'])]
        text=state['intro']+'\n\n'+'\n\n'.join(b['text'] for b in blocks)
        blocks.insert(0,{'text':state['intro'],'images':[]})
        blocks.append({'text':'Можно также пройти эту инструкцию вместе по шагам — кнопка ниже.','images':[]})
    else:
        state={**state,'mode':'step'}
        i=state['index'];step=state['steps'][i]
        title=f"Шаг {i+1} из {len(state['steps'])}. {step['text']}"
        hint='Когда выполните действие, нажмите «Выполнено» или напишите «готово». Если не получается, опишите, что видите на экране.'
        blocks=([{'text':state['intro'],'images':[]}] if i==0 else [])+[{'text':title,'images':step['images']},{'text':hint,'images':[]}]
        text='\n\n'.join(b['text'] for b in blocks)
    await db.finish_guide(sid,mid,state,text,sources,blocks,feedback=action=='full')


async def offer(sid,mid,query,answer,fragments,message):
    state={'mode':'choice','question':query,'intro':answer.get('intro') or 'Выполняйте действия в интерфейсе СтройкAI.','steps':answer['steps'],
           'sources':answer['sources'],'index':0,
           'case_id':answer.get('case_id'),
           'fragments':[{k:f[k] for k in ['title','text','url','media'] if k in f} |
                        {'document_id':str(f['document_id'])} for f in fragments]}
    mode=explicit_mode(message)
    if mode:
        await display(sid,mid,state,mode)
    else:
        await db.finish_guide(sid,mid,state,'Нашёл последовательность действий по вашему вопросу.\n\n'+CHOICE)


async def handle(sid,mid,message,llm):
    state=await db.get_guide(sid)
    if not state: return None
    normalized=message.strip().casefold().rstrip('!.?')
    direct={'инструкцию сразу':'full','проведи по шагам':'start','по шагам':'start',
            'готово':'next','дальше':'next','назад':'back','повтори':'repeat','стоп':'cancel'}
    action=direct.get(normalized)
    result={'action':action} if action else await llm.guide_action(message,state)
    action=result['action']
    if action=='new':
        await db.clear_guide(sid)
        return None
    if action=='cancel':
        await db.finish_guide(sid,mid,{},'Остановил сопровождение. Если появится другой вопрос по СтройкAI, напишите.')
    elif action=='social':
        await db.finish_guide(sid,mid,state,smalltalk(message) or 'Я на связи и готов помочь. Можно продолжить инструкцию или задать другой вопрос по СтройкAI.')
    elif action=='full':
        await display(sid,mid,state,'full')
    elif action=='start':
        if state['mode']!='step':state['index']=0
        await display(sid,mid,state,'start')
    elif action in {'next','back','repeat'} and state['mode']=='step':
        if action=='next':state['index']+=1
        elif action=='back':state['index']=max(0,state['index']-1)
        if state['index']>=len(state['steps']):
            state['index']=len(state['steps'])-1;state['mode']='finished'
            await db.finish_guide(sid,mid,state,'Мы прошли все шаги инструкции. Удалось решить вопрос?',state['sources'],feedback=True)
        else:await display(sid,mid,state,'step')
    elif action=='help':
        query=result.get('query') or message
        answer=await llm.answer(query,[{'role':'assistant','text':state['steps'][state['index']]['text']}],state['fragments'])
        if answer['status']=='escalate':
            await db.clear_guide(sid)
            return {'escalate':f"{state['question']}\nНа шаге {state['index']+1}: {message}",'case_id':state.get('case_id')}
        step=state['steps'][state['index']]
        text=answer['text']+'\n\nОстаёмся на текущем шаге. Когда получится выполнить действие, напишите «готово».'
        await db.finish_guide(sid,mid,state,text,answer['sources'],[{'text':text,'images':step['images']}])
    elif state['mode']=='finished':
        await db.finish_guide(sid,mid,state,'Все шаги уже показаны. Можно написать «инструкцию сразу», начать заново — «проведи по шагам» — или задать другой вопрос.')
    else:
        await db.finish_guide(sid,mid,state,CHOICE)
    return {'handled':True,'case_id':state.get('case_id')}
