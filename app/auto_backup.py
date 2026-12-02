"""Durable event-driven backups. One worker per database, retries after failure."""
import asyncio
import logging
import sys
from pathlib import Path
from zoneinfo import ZoneInfo
from . import db
from .config import ROOT
logger=logging.getLogger(__name__)

async def create_copy():
    process=await asyncio.create_subprocess_exec(sys.executable,str(ROOT/'scripts/backup.py'),'create',
        cwd=ROOT,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
    try:
        stdout,_=await asyncio.wait_for(process.communicate(),timeout=300)
    except BaseException:
        if process.returncode is None:
            process.terminate()
            await process.wait()
        raise
    if process.returncode:raise RuntimeError('Не удалось создать резервную копию. Повтор через 5 минут.')
    prefix='Резервная копия создана: '
    line=next((s[len(prefix):] for s in stdout.decode().splitlines() if s.startswith(prefix)),None)
    if not line:raise RuntimeError('Не получен путь резервной копии.')
    path=Path(line).resolve()
    if path.parent!=(ROOT/'backups').resolve() or not (path/'manifest.json').is_file():
        raise RuntimeError('Не подтвержден файл резервной копии.')
    return str(path)

async def run_once(create=create_copy):
    async with db.connection() as conn:
        locked=(await(await conn.execute('SELECT pg_try_advisory_lock(73492012) AS locked')).fetchone())['locked']
        if not locked:return False
        try:
            row=await(await conn.execute('SELECT id FROM backup_jobs WHERE completed_at IS NULL AND next_attempt_at<=now() ORDER BY id LIMIT 1')).fetchone()
            if not row:return False
            await conn.execute('UPDATE backup_jobs SET attempts=attempts+1 WHERE id=%s',(row['id'],))
            await conn.commit()
            try:path=await create()
            except asyncio.CancelledError:raise
            except Exception:
                await conn.execute("UPDATE backup_jobs SET last_error=%s,next_attempt_at=now()+interval '5 minutes' WHERE id=%s",
                    ('Копирование не завершено. Запланирована повторная попытка.',row['id']))
                await conn.commit()
                logger.warning('Automatic backup failed; retry scheduled')
                return True
            await conn.execute('UPDATE backup_jobs SET completed_at=now(),backup_path=%s,last_error=NULL WHERE id=%s',(path,row['id']))
            await conn.commit()
            return True
        finally:
            await conn.execute('SELECT pg_advisory_unlock(73492012)')

async def run():
    while True:
        try:
            worked=await run_once()
            await asyncio.sleep(1 if worked else 5)
        except asyncio.CancelledError:raise
        except Exception as exc:
            logger.warning('Backup worker waiting: %s',type(exc).__name__)
            await asyncio.sleep(30)

async def status():
    async with db.connection() as conn:
        pending=await(await conn.execute('SELECT count(*) AS n FROM backup_jobs WHERE completed_at IS NULL')).fetchone()
        last=await(await conn.execute('SELECT completed_at FROM backup_jobs WHERE completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 1')).fetchone()
        failed=await(await conn.execute('SELECT count(*) AS n FROM backup_jobs WHERE completed_at IS NULL AND last_error IS NOT NULL')).fetchone()
    stamp=last['completed_at'].astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК') if last else 'пока нет'
    return f"Автоматические резервные копии\nПоследняя успешная: {stamp}\nВ очереди: {pending['n']}\nОжидают повторной попытки: {failed['n']}\nКопии сохраняются локально в папке backups."
