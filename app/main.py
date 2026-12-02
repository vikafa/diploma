import asyncio
import html
import logging
import secrets
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import db, guidance, analytics, auto_backup
from typing import Literal
from .config import ROOT, settings
from .llm import ProviderError, YandexClient, SOCIAL_REPLIES
from .privacy import minimize
from .conversation import smalltalk
from .telegram import TelegramWorker

logger=logging.getLogger(__name__)
COOKIE="stroykai_session"
tasks=set()


@asynccontextmanager
async def lifespan(app):
    app.state.llm=YandexClient()
    app.state.database_ready=False
    try:
        await db.initialize()
        app.state.database_ready=True
    except Exception as exc:
        logger.warning("Database setup required: %s",type(exc).__name__)
    worker=TelegramWorker(app.state.llm)
    app.state.telegram=worker
    worker_task=None
    backup_task=asyncio.create_task(auto_backup.run()) if app.state.database_ready else None
    if app.state.database_ready and settings.telegram_configured and settings.yandex_configured:
        worker_task=asyncio.create_task(worker.run())
    yield
    if worker_task:
        worker_task.cancel()
    if backup_task:
        backup_task.cancel()
    for task in list(tasks):
        task.cancel()
    await asyncio.gather(*tasks,*([worker_task] if worker_task else []),*([backup_task] if backup_task else []),return_exceptions=True)
    await worker.close()
    await app.state.llm.close()


app=FastAPI(title="СтройкAI — ассистент поддержки",lifespan=lifespan)


@app.middleware("http")
async def same_origin(request,call_next):
    if request.method in {"POST","PUT","DELETE","PATCH"}:
        origin=request.headers.get("origin")
        if origin and origin.rstrip("/")!=str(request.base_url).rstrip("/"):
            return HTMLResponse("Недопустимый источник запроса",status_code=403)
    response=await call_next(request)
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="same-origin"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"]="no-store"
    return response


async def session(request,response):
    try:
        sid=await db.get_session(request.cookies.get(COOKIE))
        if not sid:
            token=secrets.token_urlsafe(32)
            sid=await db.create_session(token)
            response.set_cookie(COOKIE,token,httponly=True,samesite="strict",
                                secure=settings.cookie_secure or request.url.scheme=='https',max_age=30*24*3600)
        return sid
    except Exception as exc:
        logger.warning("Session database unavailable: %s",type(exc).__name__)
        raise HTTPException(503,"База данных ещё не подключена или временно недоступна.") from None


@app.get("/api/health")
async def health():
    count=0; database="unavailable"
    try:
        count=await db.health(); database="ok"
    except Exception:
        pass
    return {"status":"ok" if database=="ok" and settings.yandex_configured and count else "setup_required",
            "database":database,"knowledge_count":count,"yandex_configured":settings.yandex_configured,
            "telegram_configured":settings.telegram_configured}


@app.get("/api/messages")
async def messages(request: Request,response: Response):
    sid=await session(request,response)
    return await db.history(sid)


class Question(BaseModel):
    text: str=Field(min_length=1,max_length=2000)
    origin_mid: UUID | None = None

    @field_validator("text")
    @classmethod
    def not_blank(cls,value):
        value=value.strip()
        if not value:
            raise ValueError("Введите вопрос")
        return value


class Profile(BaseModel):
    name: str=Field(min_length=1,max_length=80)
    company: str=Field(min_length=1,max_length=160)
    position: str=Field(min_length=1,max_length=100)

    @field_validator('name','company','position')
    @classmethod
    def clean(cls,value):
        value=' '.join(value.split())
        if not value:
            raise ValueError('Заполните поле')
        return value


@app.get('/api/profile')
async def profile_get(request: Request,response: Response):
    return await db.get_profile(await session(request,response))


@app.put('/api/profile')
async def profile_save(profile: Profile,request: Request,response: Response):
    sid=await session(request,response)
    await db.save_profile(sid,profile.model_dump())
    return profile.model_dump()


async def process_question(sid,uid,mid,question):
    try:
        async with asyncio.timeout(settings.request_timeout):
            history=(await db.history(sid))["messages"]
            prior=[{"role":m["role"],"text":minimize(m["text"][:2000])} for m in history
                   if str(m["id"]) not in {uid,mid} and m["status"] in {"done","clarify","waiting"}][-12:]
            query=minimize(question)
            guided=await guidance.handle(sid,mid,query,app.state.llm)
            if guided and guided.get('handled'):
                if guided.get('case_id'):
                    await analytics.attach_case(sid,uid,mid,case_id=guided['case_id'])
                return
            route=({'intent':'staff','query':guided['escalate']} if guided else
                   await app.state.llm.understand(query,prior))
            case_id=None
            if route['intent'] in {'search','staff','clarify'}:
                case_id=await analytics.attach_case(sid,uid,mid,
                    followup=route.get('followup') is True,
                    case_id=guided.get('case_id') if guided else None)
                if not guided:
                    await analytics.describe(case_id,category=route.get('topic','Другое'))
            if route['intent'] in {'social','offtopic','clarify'}:
                reply=(SOCIAL_REPLIES[route['social']] if route['intent']=='social' else
                       'Я помогаю с работой в СтройкAI. Напишите, пожалуйста, вопрос по системе.'
                       if route['intent']=='offtopic' else route['text'])
                await db.finish_message(mid,reply,'clarify' if route['intent']=='clarify' else 'done')
                return
            query=minimize(route['query'])
            if route['intent']=='staff':
                answer={'status':'escalate'}
            else:
                approved=await db.approved_answer(query)
                if approved:
                    await analytics.describe(case_id,approved['sources'])
                    await db.finish_message(mid,approved['text'],'done',approved['sources'],feedback=True)
                    return
                vector=await app.state.llm.embed(query,kind='query')
                found=await db.search(vector)
                answer=await app.state.llm.answer(query,prior,found)
            if answer["status"]=="escalate":
                await db.create_staff_request(sid,uid,mid,query,prior)
                await analytics.describe(case_id,escalated=True)
                if settings.telegram_configured:
                    try:
                        await app.state.telegram.deliver_pending()
                    except Exception as exc:
                        logger.warning("Staff delivery delayed: %s",type(exc).__name__)
                        await db.finish_message(mid,"Нужно уточнение в поддержке. Передача сотруднику задерживается. "
                                                "Вопрос сохранён, отправка будет повторена.","waiting")
                else:
                    await db.finish_message(mid,"Нужно уточнение в поддержке. Telegram ещё не подключён. "
                                            "Вопрос сохранён для передачи сотруднику после настройки.","waiting")
            elif answer.get('steps'):
                answer['case_id']=case_id
                await analytics.describe(case_id,answer['sources'])
                await guidance.offer(sid,mid,query,answer,found,question)
            else:
                blocks=([{'text':answer['text'],'images':answer['images']}] if answer.get('images') else None)
                await analytics.describe(case_id,answer['sources'])
                await db.finish_message(mid,answer["text"],"clarify" if answer["status"]=="clarify" else "done",answer["sources"],blocks,feedback=answer['status']=='answer')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Question failed: %s",type(exc).__name__)
        try:
            await db.finish_message(mid,"Не удалось подготовить ответ. Попробуйте ещё раз позднее.","error")
        except Exception:
            logger.warning("Unable to save question error")


@app.post("/api/messages",status_code=202)
async def ask(question: Question,request: Request,response: Response):
    local_reply=smalltalk(question.text)
    if not local_reply and not settings.yandex_configured:
        raise HTTPException(503,"Для ответов нужно подключить Yandex AI Studio. Настройка ещё не завершена.")
    sid=await session(request,response)
    if not await db.get_profile(sid):
        raise HTTPException(409,'Сначала заполните данные для знакомства.')
    try:
        uid,message=await db.start_question(sid,question.text,str(question.origin_mid) if question.origin_mid else None)
    except db.BusyError as exc:
        raise HTTPException(429,str(exc)) from None
    if local_reply and not await db.get_guide(sid):
        await db.finish_message(str(message['id']),local_reply)
        return {**message,'text':local_reply,'status':'done'}
    task=asyncio.create_task(process_question(sid,uid,str(message["id"]),question.text))
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return message


class Feedback(BaseModel):
    value: Literal['yes','no','partial']


@app.post('/api/messages/{message_id}/feedback')
async def feedback(message_id: UUID,body: Feedback,request: Request,response: Response):
    sid=await session(request,response)
    result=await analytics.save_feedback(sid,str(message_id),body.value)
    if result is None:raise HTTPException(404,'Этот ответ недоступен для оценки.')
    return result


@app.get("/api/knowledge/{document_id}",response_class=HTMLResponse)
async def source(document_id: UUID):
    row=await db.knowledge(str(document_id))
    if not row:
        raise HTTPException(404,"Подтвержденная запись не найдена.")
    title=html.escape(row["title"]);text=html.escape(row["text"])
    date=row["confirmed_at"].strftime("%d.%m.%Y") if row["confirmed_at"] else ""
    return HTMLResponse(f'<!doctype html><html lang="ru"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>'
        '<style>body{font:18px/1.6 system-ui;max-width:800px;margin:40px auto;padding:0 20px}'
        'article{white-space:pre-wrap}a{color:#236554}</style>'
        f'<a href="/">← Вернуться в чат</a><h1>{title}</h1><p>Проверено: {date}</p><article>{text}</article></html>')


@app.get("/",include_in_schema=False)
async def index():
    if (ROOT/"static"/"index.html").exists():
        return FileResponse(ROOT/"static"/"index.html")
    return HTMLResponse("<h1>СтройкAI</h1><p>Интерфейс готовится.</p>")


# check_dir=False allows backend checks before the independent UI files are ready.
app.mount("/static",StaticFiles(directory=ROOT/"static",check_dir=False),name="static")
