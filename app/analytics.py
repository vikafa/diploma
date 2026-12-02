"""First-party outcome measurements. No extra model calls or external analytics."""
import uuid
from . import db

TOPICS={'Вход и доступ','Задачи','Проекты','Договоры','Спецификации','Производство',
        'Документы и отчёты','Склад','Пользователи и права','Уведомления','Техническая ошибка','Другое'}

async def attach_case(sid,uid,mid,followup=False,case_id=None):
    async with db.connection() as conn:
        await conn.execute('SELECT id FROM sessions WHERE id=%s FOR UPDATE',(sid,))
        row=None
        if case_id:
            row=await(await conn.execute('SELECT id FROM support_cases WHERE id=%s AND session_id=%s',(case_id,sid))).fetchone()
        elif followup:
            row=await(await conn.execute('SELECT id FROM support_cases WHERE session_id=%s ORDER BY started_at DESC LIMIT 1',(sid,))).fetchone()
        if not row:
            case_id=str(uuid.uuid4())
            await conn.execute('INSERT INTO support_cases(id,session_id,started_at) SELECT %s,%s,created_at FROM messages WHERE id=%s AND session_id=%s',(case_id,sid,uid,sid))
        else:case_id=str(row['id'])
        await conn.execute('UPDATE messages SET case_id=%s WHERE id IN (%s,%s) AND session_id=%s',(case_id,uid,mid,sid))
        return case_id

async def describe(case_id,sources=None,escalated=False,category=None):
    topic=(sources or [{}])[0].get('title') or (category if category in TOPICS else None)
    async with db.connection() as conn:
        await conn.execute("UPDATE support_cases SET topic=COALESCE(%s,topic),escalated=escalated OR %s WHERE id=%s",(topic[:200] if topic else None,escalated,case_id))

async def save_feedback(sid,mid,value):
    if value not in {'yes','no','partial'}:raise ValueError('Invalid outcome')
    async with db.connection() as conn:
        row=await(await conn.execute("SELECT m.case_id,c.started_at FROM messages m JOIN support_cases c ON c.id=m.case_id WHERE m.id=%s AND m.session_id=%s AND m.role='assistant' AND m.status='done' AND m.feedback_enabled=true FOR UPDATE OF m",(mid,sid))).fetchone()
        if not row:return None
        await conn.execute('INSERT INTO answer_feedback(message_id,case_id,value) VALUES(%s,%s,%s) ON CONFLICT(message_id) DO UPDATE SET value=excluded.value,updated_at=now()',(mid,row['case_id'],value))
        return {'value':value,'message_id':mid}

# One latest assessment per case for outcome counts, one row per answer for the audit.
LATEST="""WITH outcomes AS (
 SELECT DISTINCT ON (case_id) case_id,value,updated_at FROM answer_feedback ORDER BY case_id,updated_at DESC,message_id
), cases AS (
 SELECT c.*,f.value,f.updated_at,
 EXISTS(SELECT 1 FROM staff_requests r JOIN messages m ON m.id=r.assistant_message_id WHERE m.case_id=c.id AND r.sent) AS delivered,
 EXTRACT(EPOCH FROM (f.updated_at-c.started_at)) AS question_seconds,
 EXTRACT(EPOCH FROM (f.updated_at-(SELECT min(m.created_at) FROM messages m WHERE m.session_id=c.session_id AND m.role='user'))) AS chat_seconds
 FROM support_cases c LEFT JOIN outcomes f ON f.case_id=c.id
 WHERE c.started_at >= now()-interval '30 days'
) """

async def summary():
    async with db.connection() as conn:
        counts=await(await conn.execute(LATEST+"""SELECT count(*) AS total,
 count(*) FILTER (WHERE value='yes') AS yes,
 count(*) FILTER (WHERE value='no') AS no,
 count(*) FILTER (WHERE value='partial') AS partial,
 count(*) FILTER (WHERE value IS NULL) AS unrated,
 count(*) FILTER (WHERE escalated) AS escalated,
 count(*) FILTER (WHERE delivered) AS delivered,
 percentile_cont(0.5) WITHIN GROUP (ORDER BY question_seconds) FILTER (WHERE value='yes') AS median_question_seconds,
 percentile_cont(0.5) WITHIN GROUP (ORDER BY chat_seconds) FILTER (WHERE value='yes') AS median_chat_seconds FROM cases""")).fetchone()
        topics=await(await conn.execute(LATEST+"SELECT topic,count(*) AS total,count(*) FILTER (WHERE value='yes') AS yes,count(*) FILTER (WHERE escalated) AS escalated FROM cases GROUP BY topic ORDER BY total DESC,topic LIMIT 10")).fetchall()
        recent=await(await conn.execute(LATEST+"SELECT topic,value,question_seconds,chat_seconds,escalated FROM cases ORDER BY started_at DESC LIMIT 10")).fetchall()
    return {'counts':counts,'topics':topics,'recent':recent}


def duration(seconds):
    if seconds is None:return 'нет оценок «Да»'
    return f'{float(seconds)/60:.1f} мин'

async def report():
    data=await summary();c=data['counts']
    lines=['Результаты поддержки за последние 30 дней',
        f"Вопросов: {c['total']}",f"Решены по оценке пользователя: {c['yes']}",
        f"Не решены: {c['no']}",f"Решены не полностью: {c['partial']}",f"Без оценки: {c['unrated']}",
        f"Потребовали участия сотрудника: {c['escalated']}",
        f"Переданы в Telegram: {c['delivered']}",
        f"Медиана от начала вопроса до оценки «Да»: {duration(c['median_question_seconds'])}",
        f"Медиана от первого сообщения в чате до оценки «Да»: {duration(c['median_chat_seconds'])}",
        '\nТемы (по источнику ответа):']
    lines += [f"• {r['topic']}: {r['total']} вопросов, решены {r['yes']}, направлены сотруднику {r['escalated']}" for r in data['topics']]
    labels={'yes':'Да','no':'Нет','partial':'Не полностью',None:'Без оценки'}
    lines+=['\nПоследние вопросы:']
    for r in data['recent']:
        elapsed=f"; от вопроса {duration(r['question_seconds'])}, от начала чата {duration(r['chat_seconds'])}" if r['value'] else ''
        lines.append(f"• {r['topic']} — {labels[r['value']]}{elapsed}")
    lines+=['\nУчитываются новые вопросы после включения аналитики. Повторная оценка обновляет результат, а не создаёт ещё один вопрос. Время включает паузы пользователя и ожидание сотрудника. Тема без найденного источника обозначается как «Уточнение вопроса».']
    return '\n'.join(lines)
