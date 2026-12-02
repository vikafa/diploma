import hashlib
import math
import re
import uuid
from contextlib import asynccontextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import settings

DDL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS sessions (
 id uuid PRIMARY KEY, token_hash text NOT NULL UNIQUE,
 created_at timestamptz NOT NULL DEFAULT now(), last_seen timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS documents (
 id uuid PRIMARY KEY, title text NOT NULL, text text NOT NULL,
 url text UNIQUE, source_type text NOT NULL DEFAULT 'documentation',
 status text NOT NULL CHECK(status IN ('draft','confirmed')),
 confirmed_by bigint, confirmed_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS fragments (
 id uuid PRIMARY KEY, document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
 position integer NOT NULL, text text NOT NULL, embedding vector(256) NOT NULL,
 UNIQUE(document_id, position)
);
CREATE TABLE IF NOT EXISTS messages (
 id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES sessions(id),
 role text NOT NULL CHECK(role IN ('user','assistant')), text text NOT NULL,
 status text NOT NULL DEFAULT 'done', sources jsonb NOT NULL DEFAULT '[]',
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_session_created ON messages(session_id,created_at);
CREATE TABLE IF NOT EXISTS staff_requests (
 id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES sessions(id),
 question_message_id uuid NOT NULL REFERENCES messages(id),
 assistant_message_id uuid NOT NULL UNIQUE REFERENCES messages(id), question text NOT NULL,
 context jsonb NOT NULL DEFAULT '[]', draft text, draft_title text,
 draft_version integer NOT NULL DEFAULT 0, status text NOT NULL DEFAULT 'waiting',
 sent boolean NOT NULL DEFAULT false, notified boolean NOT NULL DEFAULT false,
 document_id uuid REFERENCES documents(id), created_at timestamptz NOT NULL DEFAULT now(),
 confirmed_at timestamptz
);
CREATE TABLE IF NOT EXISTS app_state (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS api_usage (
 id bigserial PRIMARY KEY, kind text NOT NULL, model text NOT NULL, usage jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS profile jsonb NOT NULL DEFAULT '{}';
ALTER TABLE staff_requests ADD COLUMN IF NOT EXISTS profile jsonb NOT NULL DEFAULT '{}';
ALTER TABLE staff_requests ADD COLUMN IF NOT EXISTS assigned_to bigint;
ALTER TABLE staff_requests ADD COLUMN IF NOT EXISTS assigned_name text;
ALTER TABLE staff_requests ADD COLUMN IF NOT EXISTS assigned_at timestamptz;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS guide jsonb NOT NULL DEFAULT '{}';
ALTER TABLE documents ADD COLUMN IF NOT EXISTS media jsonb NOT NULL DEFAULT '[]';
ALTER TABLE messages ADD COLUMN IF NOT EXISTS blocks jsonb NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS knowledge_drafts (
 id uuid PRIMARY KEY, employee bigint NOT NULL, title text, text text,
 version integer NOT NULL DEFAULT 0, status text NOT NULL DEFAULT 'editing',
 target_id uuid REFERENCES documents(id), document_id uuid REFERENCES documents(id),
 created_at timestamptz NOT NULL DEFAULT now(), confirmed_at timestamptz
);
ALTER TABLE knowledge_drafts ADD COLUMN IF NOT EXISTS base_confirmed_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_one_active ON knowledge_drafts(employee)
 WHERE status IN ('editing','draft');
CREATE TABLE IF NOT EXISTS knowledge_revisions (
 id bigserial PRIMARY KEY, document_id uuid NOT NULL REFERENCES documents(id),
 title text NOT NULL, text text NOT NULL, employee bigint NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS support_cases (
 id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES sessions(id),
 topic text NOT NULL DEFAULT 'Уточнение вопроса', started_at timestamptz NOT NULL,
 escalated boolean NOT NULL DEFAULT false
);
ALTER TABLE messages ADD COLUMN IF NOT EXISTS case_id uuid REFERENCES support_cases(id);
ALTER TABLE messages ADD COLUMN IF NOT EXISTS feedback_enabled boolean NOT NULL DEFAULT false;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS actions jsonb NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS answer_feedback (
 message_id uuid PRIMARY KEY REFERENCES messages(id), case_id uuid NOT NULL REFERENCES support_cases(id),
 value text NOT NULL CHECK(value IN ('yes','no','partial')),
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS backup_jobs (
 id bigserial PRIMARY KEY, document_id uuid, reason text NOT NULL DEFAULT 'knowledge',
 created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz,
 attempts integer NOT NULL DEFAULT 0, next_attempt_at timestamptz NOT NULL DEFAULT now(),
 backup_path text, last_error text
);
CREATE OR REPLACE FUNCTION queue_knowledge_backup() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.status='confirmed' THEN
  IF TG_OP='INSERT' THEN
   INSERT INTO backup_jobs(document_id) VALUES(NEW.id);
  ELSIF OLD.status IS DISTINCT FROM NEW.status OR OLD.text IS DISTINCT FROM NEW.text
        OR OLD.title IS DISTINCT FROM NEW.title OR OLD.media IS DISTINCT FROM NEW.media
        OR OLD.url IS DISTINCT FROM NEW.url THEN
   INSERT INTO backup_jobs(document_id) VALUES(NEW.id);
  END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER knowledge_backup_after_change
 AFTER INSERT OR UPDATE ON documents FOR EACH ROW EXECUTE FUNCTION queue_knowledge_backup();
"""


def vector_literal(values):
    if len(values) != 256 or any(not math.isfinite(float(x)) for x in values):
        raise ValueError("Expected 256 finite vector components")
    if not any(float(x) for x in values):
        raise ValueError("Zero vector is not searchable")
    return "[" + ",".join(str(float(x)) for x in values) + "]"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@asynccontextmanager
async def connection():
    async with await psycopg.AsyncConnection.connect(
        settings.database_url.get_secret_value(), row_factory=dict_row, connect_timeout=3
    ) as conn:
        yield conn


async def initialize():
    async with connection() as conn:
        await conn.execute(DDL)
        # A killed process cannot resume in-memory generation safely.
        await conn.execute("UPDATE messages SET status='error', text=%s WHERE status='processing'",
                           ("Обработка прервана перезапуском. Отправьте вопрос ещё раз.",))


async def health():
    async with connection() as conn:
        row = await (await conn.execute("SELECT count(*) AS n FROM documents WHERE status='confirmed'")).fetchone()
        return row["n"]


async def get_session(token):
    if not token or len(token) > 200:
        return None
    async with connection() as conn:
        row = await (await conn.execute(
            "UPDATE sessions SET last_seen=now() WHERE token_hash=%s "
            "AND last_seen > now()-interval '30 days' RETURNING id", (token_hash(token),)
        )).fetchone()
        return str(row["id"]) if row else None


async def create_session(token):
    sid = str(uuid.uuid4())
    async with connection() as conn:
        await conn.execute("INSERT INTO sessions(id,token_hash) VALUES(%s,%s)", (sid, token_hash(token)))
    return sid


async def get_profile(sid):
    async with connection() as conn:
        row=await (await conn.execute('SELECT profile FROM sessions WHERE id=%s',(sid,))).fetchone()
        return row['profile'] if row else {}


async def save_profile(sid,profile):
    from .conversation import greeting
    async with connection() as conn:
        row=await (await conn.execute('SELECT profile FROM sessions WHERE id=%s FOR UPDATE',(sid,))).fetchone()
        await conn.execute('UPDATE sessions SET profile=%s WHERE id=%s',(Jsonb(profile),sid))
        if not row['profile']:
            await conn.execute("INSERT INTO messages(id,session_id,role,text,status) VALUES(%s,%s,'assistant',%s,'welcome')",
                               (str(uuid.uuid4()),sid,greeting(profile['name'])))


async def history(sid):
    async with connection() as conn:
        rows = await (await conn.execute(
            "SELECT m.id,m.role,m.text,m.status,m.sources,m.blocks,m.created_at,m.case_id,m.feedback_enabled,m.actions, "
            "f.value AS feedback, (s.guide->>'message_id'=m.id::text) AS actions_active "
            "FROM messages m JOIN sessions s ON s.id=m.session_id LEFT JOIN answer_feedback f ON f.message_id=m.id "
            "WHERE m.session_id=%s ORDER BY m.created_at,m.id", (sid,)
        )).fetchall()
        pending = await (await conn.execute(
            "SELECT id,status,created_at FROM staff_requests WHERE session_id=%s AND status != 'approved' ORDER BY created_at", (sid,)
        )).fetchall()
        return {"messages": rows, "pending": pending}


class BusyError(Exception):
    pass


async def start_question(sid, text, origin_mid=None):
    user_id, assistant_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with connection() as conn:
        locked=await(await conn.execute("SELECT id,guide FROM sessions WHERE id=%s FOR UPDATE", (sid,))).fetchone()
        if origin_mid:
            from .guidance import actions_for
            state=locked['guide']
            if state.get('message_id')!=origin_mid or text not in [a['text'] for a in actions_for(state)]:
                raise BusyError('Эта кнопка относится к прежнему шагу. Используйте последнее сообщение.')
        processing = await (await conn.execute(
            "SELECT count(*) AS n FROM messages WHERE session_id=%s AND status='processing'", (sid,)
        )).fetchone()
        recent = await (await conn.execute(
            "SELECT count(*) AS n FROM messages WHERE session_id=%s AND role='user' AND created_at>now()-interval '1 hour'", (sid,)
        )).fetchone()
        pending = await (await conn.execute(
            "SELECT count(*) AS n FROM staff_requests WHERE session_id=%s AND status != 'approved'", (sid,)
        )).fetchone()
        if processing["n"] or recent["n"] >= settings.max_requests_per_hour or pending["n"] >= settings.max_pending_per_session:
            raise BusyError("Дождитесь обработки предыдущих вопросов или попробуйте позже.")
        await conn.execute("INSERT INTO messages(id,session_id,role,text) VALUES(%s,%s,'user',%s)", (user_id,sid,text))
        # Explicit offset preserves question-before-placeholder ordering within a transaction.
        row = await (await conn.execute(
            "INSERT INTO messages(id,session_id,role,text,status,created_at) "
            "VALUES(%s,%s,'assistant',%s,'processing',now()+interval '1 microsecond') "
            "RETURNING id,role,text,status,sources,created_at", (assistant_id,sid,"Ищу ответ в документации…")
        )).fetchone()
    return user_id, row


async def finish_message(mid, text, status="done", sources=None, blocks=None, feedback=False):
    async with connection() as conn:
        await conn.execute("UPDATE messages SET text=%s,status=%s,sources=%s,blocks=%s,feedback_enabled=%s WHERE id=%s",
                           (text,status,Jsonb(sources or []),Jsonb(blocks or []),feedback,mid))


async def get_guide(sid):
    async with connection() as conn:
        row=await (await conn.execute('SELECT guide FROM sessions WHERE id=%s',(sid,))).fetchone()
        return row['guide'] if row else {}


async def finish_guide(sid,mid,state,text,sources=None,blocks=None,feedback=False):
    # Persist the reply and cursor together so a restart cannot advance invisibly.
    async with connection() as conn:
        from .guidance import actions_for
        state={**state,'message_id':mid} if state else {}
        await conn.execute('UPDATE sessions SET guide=%s WHERE id=%s',(Jsonb(state),sid))
        await conn.execute("UPDATE messages SET text=%s,status='done',sources=%s,blocks=%s,actions=%s,feedback_enabled=%s,case_id=COALESCE(%s,case_id) WHERE id=%s",
                           (text,Jsonb(sources or []),Jsonb(blocks or []),Jsonb(actions_for(state)),feedback,state.get('case_id'),mid))


async def clear_guide(sid):
    async with connection() as conn:
        await conn.execute("UPDATE sessions SET guide='{}' WHERE id=%s",(sid,))


async def search(embedding, limit=5):
    async with connection() as conn:
        return await (await conn.execute(
            "SELECT f.id,f.text,d.id AS document_id,d.title,d.url,d.confirmed_at,d.media," 
            "f.embedding <=> %s::vector AS distance FROM fragments f JOIN documents d ON d.id=f.document_id "
            "WHERE d.status='confirmed' ORDER BY distance,f.id LIMIT %s", (vector_literal(embedding),limit)
        )).fetchall()


async def upsert_document(title, text, url, chunks, embeddings):
    if not title.strip() or not text.strip() or not chunks or len(chunks) != len(embeddings):
        raise ValueError("Document and chunk vectors are required")
    vectors = [vector_literal(x) for x in embeddings]
    async with connection() as conn:
        row = await (await conn.execute(
            "INSERT INTO documents(id,title,text,url,status,confirmed_at) VALUES(%s,%s,%s,%s,'confirmed',now()) "
            "ON CONFLICT(url) DO UPDATE SET title=excluded.title,text=excluded.text,status='confirmed',confirmed_at=now() "
            "RETURNING id", (str(uuid.uuid4()),title,text,url)
        )).fetchone()
        did = str(row["id"])
        await conn.execute("DELETE FROM fragments WHERE document_id=%s", (did,))
        for i,(chunk,vector) in enumerate(zip(chunks,vectors)):
            await conn.execute("INSERT INTO fragments(id,document_id,position,text,embedding) VALUES(%s,%s,%s,%s,%s::vector)",
                               (str(uuid.uuid4()),did,i,chunk,vector))
    return did


async def knowledge(did):
    async with connection() as conn:
        return await (await conn.execute("SELECT id,title,text,url,confirmed_at FROM documents WHERE id=%s AND status='confirmed'", (did,))).fetchone()


def normalized_question(text):
    text=re.sub(r"\s+", " ", text.strip()).casefold()
    # Ignore only standalone polite introductions, never substantive clauses.
    for _ in range(3):
        cleaned=re.sub(r"^(?:спасибо|здравствуйте|добрый день|ещ[её] один вопрос|у меня вопрос)\s*[,!:.]+\s*", "", text)
        if cleaned==text:
            break
        text=cleaned
    return text.rstrip(" ?.!…")


async def approved_answer(question):
    # Reuse only the same question; semantic similarity alone cannot establish equivalence.
    target=normalized_question(question)
    async with connection() as conn:
        rows=await (await conn.execute(
            "SELECT r.question,d.id,d.title,d.text FROM staff_requests r "
            "JOIN documents d ON d.id=r.document_id "
            "WHERE r.status='approved' AND d.status='confirmed' "
            "ORDER BY r.confirmed_at DESC"
        )).fetchall()
    for row in rows:
        if normalized_question(row['question'])==target:
            return {'text':row['text'],'sources':[{'title':row['title'],
                    'url':f"/api/knowledge/{row['id']}"}]}
    return None


async def create_staff_request(sid, uid, mid, question, context):
    rid = str(uuid.uuid4())
    async with connection() as conn:
        await conn.execute("INSERT INTO staff_requests(id,session_id,question_message_id,assistant_message_id,question,context) VALUES(%s,%s,%s,%s,%s,%s)",
                           (rid,sid,uid,mid,question,Jsonb(context)))
        await conn.execute('UPDATE staff_requests SET profile=(SELECT profile FROM sessions WHERE id=%s) WHERE id=%s',(sid,rid))
        await conn.execute("UPDATE messages SET text=%s,status='waiting' WHERE id=%s",
                           ("Нужно уточнение в поддержке. Готовлю передачу вопроса сотруднику.",mid))
    return rid


async def request_by_id(rid):
    async with connection() as conn:
        return await (await conn.execute("SELECT * FROM staff_requests WHERE id=%s", (rid,))).fetchone()


async def requests_to_send():
    async with connection() as conn:
        return await (await conn.execute("SELECT * FROM staff_requests WHERE sent=false AND status='waiting' ORDER BY created_at LIMIT 10")).fetchall()


async def mark_sent(rid):
    async with connection() as conn:
        row = await (await conn.execute("UPDATE staff_requests SET sent=true WHERE id=%s RETURNING assistant_message_id", (rid,))).fetchone()
        if row:
            await conn.execute("UPDATE messages SET text=%s WHERE id=%s AND status='waiting'",
                               ("Нужно уточнение в поддержке. Вопрос передан сотруднику. Ответ появится здесь после проверки.",row["assistant_message_id"]))


async def claim_request(rid, employee, name):
    """An atomic claim: concurrent employees cannot acquire the same request."""
    async with connection() as conn:
        return await (await conn.execute(
            "UPDATE staff_requests SET assigned_to=%s,assigned_name=%s,assigned_at=now() "
            "WHERE id=%s AND status IN ('waiting','draft') AND assigned_to IS NULL RETURNING *",
            (employee, name[:150], rid))).fetchone()


async def release_request(rid, employee, administrator=False):
    async with connection() as conn:
        return await (await conn.execute(
            "UPDATE staff_requests SET assigned_to=NULL,assigned_name=NULL,assigned_at=NULL, "
            "draft=NULL,draft_title=NULL,draft_version=draft_version+1,status='waiting' "
            "WHERE id=%s AND status IN ('waiting','draft') AND assigned_to IS NOT NULL "
            "AND (assigned_to=%s OR %s) RETURNING *", (rid,employee,administrator))).fetchone()


async def pending_staff_requests():
    async with connection() as conn:
        return await (await conn.execute(
            "SELECT id,question,assigned_name FROM staff_requests WHERE status IN ('waiting','draft') "
            "ORDER BY created_at LIMIT 30")).fetchall()


async def save_draft(rid,title,text,employee=None,expected_version=None):
    async with connection() as conn:
        row = await (await conn.execute(
            "UPDATE staff_requests SET draft_title=%s,draft=%s,status='draft',draft_version=draft_version+1 "
            "WHERE id=%s AND status IN ('waiting','draft') "
            "AND (assigned_to IS NULL OR assigned_to=%s) "
            "AND (%s::integer IS NULL OR draft_version=%s) RETURNING *",
            (title,text,rid,employee,expected_version,expected_version)
        )).fetchone()
        return row


async def approve(rid,version,employee,embedding):
    """Publish exactly one version once; delayed answer is the approved text itself."""
    vector = vector_literal(embedding)
    async with connection() as conn:
        row = await (await conn.execute("SELECT * FROM staff_requests WHERE id=%s FOR UPDATE", (rid,))).fetchone()
        if not row or row["status"] == "approved":
            return None
        if row.get('assigned_to') is not None and row['assigned_to'] != employee:
            raise BusyError("Обращение закреплено за другим сотрудником.")
        if row["status"] != "draft" or row["draft_version"] != version or not row["draft"]:
            raise BusyError("Черновик изменился. Подтвердите последнюю версию.")
        did=str(uuid.uuid4())
        await conn.execute("INSERT INTO documents(id,title,text,status,source_type,confirmed_by,confirmed_at) VALUES(%s,%s,%s,'confirmed','staff',%s,now())",
                           (did,row["draft_title"],row["draft"],employee))
        await conn.execute("INSERT INTO fragments(id,document_id,position,text,embedding) VALUES(%s,%s,0,%s,%s::vector)",
                           (str(uuid.uuid4()),did,row["draft"],vector))
        sources=[{"title":row["draft_title"],"url":f"/api/knowledge/{did}"}]
        await conn.execute("UPDATE messages SET text=%s,status='done',sources=%s,feedback_enabled=true WHERE id=%s",
                           (row["draft"],Jsonb(sources),row["assistant_message_id"]))
        await conn.execute("UPDATE staff_requests SET status='approved',document_id=%s,confirmed_at=now() WHERE id=%s", (did,rid))
        await conn.execute('UPDATE support_cases SET topic=%s WHERE id=(SELECT case_id FROM messages WHERE id=%s)',
                           (row['draft_title'][:200],row['assistant_message_id']))
        return did


async def unnotified():
    async with connection() as conn:
        return await (await conn.execute("SELECT id FROM staff_requests WHERE status='approved' AND notified=false LIMIT 10")).fetchall()


async def mark_notified(rid):
    async with connection() as conn:
        await conn.execute("UPDATE staff_requests SET notified=true WHERE id=%s", (rid,))


async def get_state(key, default="0"):
    async with connection() as conn:
        row = await (await conn.execute("SELECT value FROM app_state WHERE key=%s", (key,))).fetchone()
        return row["value"] if row else default


async def set_state(key,value):
    async with connection() as conn:
        await conn.execute("INSERT INTO app_state(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key,str(value)))


async def record_usage(kind,model,usage):
    async with connection() as conn:
        await conn.execute("INSERT INTO api_usage(kind,model,usage) VALUES(%s,%s,%s)", (kind,model,Jsonb(usage)))

async def knowledge_draft(employee, draft_id=None):
    async with connection() as conn:
        if draft_id:
            return await (await conn.execute('SELECT * FROM knowledge_drafts WHERE id=%s AND employee=%s', (draft_id,employee))).fetchone()
        return await (await conn.execute("SELECT * FROM knowledge_drafts WHERE employee=%s AND status IN ('editing','draft')", (employee,))).fetchone()


async def begin_knowledge(employee,target=None):
    async with connection() as conn:
        await conn.execute('SELECT pg_advisory_xact_lock(%s)',(employee,))
        base_time=None
        if target:
            doc=await(await conn.execute("SELECT id,confirmed_at FROM documents WHERE id=%s AND source_type='staff' AND status='confirmed'",(target,))).fetchone()
            if not doc:raise BusyError('Можно изменить только существующую запись сотрудника. Найдите её через /knowledge.')
            base_time=doc['confirmed_at']
        await conn.execute("UPDATE knowledge_drafts SET status='cancelled' WHERE employee=%s AND status IN ('editing','draft')",(employee,))
        return await(await conn.execute('INSERT INTO knowledge_drafts(id,employee,target_id,base_confirmed_at) VALUES(%s,%s,%s,%s) RETURNING *',(str(uuid.uuid4()),employee,target,base_time))).fetchone()


async def change_knowledge(employee,draft_id,version,action,title=None,text=None):
    if action not in {'editing','draft','cancelled'}:raise ValueError('Unknown draft action')
    async with connection() as conn:
        row=await(await conn.execute("UPDATE knowledge_drafts SET status=%s,version=version+1,title=COALESCE(%s,title),text=COALESCE(%s,text) WHERE id=%s AND employee=%s AND version=%s AND status IN ('editing','draft') RETURNING *",
            (action,title,text,draft_id,employee,version))).fetchone()
        if not row:raise BusyError('Черновик уже изменён или закрыт. Отправьте /knowledge.')
        return row


async def list_staff_knowledge():
    async with connection() as conn:
        return await(await conn.execute("SELECT id,title FROM documents WHERE source_type='staff' AND status='confirmed' ORDER BY confirmed_at DESC LIMIT 10")).fetchall()


async def publish_knowledge(employee,draft_id,version,chunks,embeddings):
    if not chunks or len(chunks)!=len(embeddings):raise ValueError('Missing vectors')
    vectors=[vector_literal(v) for v in embeddings]
    async with connection() as conn:
        row=await(await conn.execute('SELECT * FROM knowledge_drafts WHERE id=%s AND employee=%s FOR UPDATE',(draft_id,employee))).fetchone()
        if row and row['status']=='published':return str(row['document_id'])
        if not row or row['status']!='draft' or row['version']!=version:
            raise BusyError('Черновик изменён. Подтвердите последнюю версию.')
        did=str(row['target_id'] or uuid.uuid4())
        if row['target_id']:
            old=await(await conn.execute("SELECT * FROM documents WHERE id=%s AND source_type='staff' AND status='confirmed' FOR UPDATE",(did,))).fetchone()
            if not old:raise BusyError('Исходная запись недоступна.')
            if row['base_confirmed_at'] is None or old['confirmed_at']!=row['base_confirmed_at']:
                raise BusyError('Другой сотрудник уже обновил запись. Откройте её заново через /update и согласуйте изменения.')
            await conn.execute('INSERT INTO knowledge_revisions(document_id,title,text,employee) VALUES(%s,%s,%s,%s)',(did,old['title'],old['text'],employee))
            await conn.execute('UPDATE documents SET title=%s,text=%s,confirmed_by=%s,confirmed_at=now() WHERE id=%s',(row['title'],row['text'],employee,did))
            await conn.execute('DELETE FROM fragments WHERE document_id=%s',(did,))
        else:
            await conn.execute("INSERT INTO documents(id,title,text,status,source_type,confirmed_by,confirmed_at) VALUES(%s,%s,%s,'confirmed','staff',%s,now())",(did,row['title'],row['text'],employee))
        for i,(chunk,vector) in enumerate(zip(chunks,vectors)):
            await conn.execute('INSERT INTO fragments(id,document_id,position,text,embedding) VALUES(%s,%s,%s,%s,%s::vector)',(str(uuid.uuid4()),did,i,chunk,vector))
        await conn.execute("UPDATE knowledge_drafts SET status='published',document_id=%s,confirmed_at=now() WHERE id=%s",(did,draft_id))
        return did
