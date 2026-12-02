from unittest.mock import AsyncMock
import psycopg
import pytest
from pydantic import SecretStr
from psycopg.conninfo import conninfo_to_dict,make_conninfo
from app import db,auto_backup
from app.config import settings

@pytest.mark.asyncio
async def test_backup_queue_commits_retries_and_ignores_unchanged_data(monkeypatch):
    cfg=conninfo_to_dict(settings.database_url.get_secret_value())
    assert cfg.get('host') in ('localhost','127.0.0.1') and cfg.get('port')=='55432'
    with psycopg.connect(make_conninfo(**(cfg|{'dbname':'postgres'})),autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname='stroykai_test'").fetchone():c.execute('CREATE DATABASE stroykai_test')
    monkeypatch.setattr(settings,'database_url',SecretStr(make_conninfo(**(cfg|{'dbname':'stroykai_test'}))))
    await db.initialize()
    async with db.connection() as c:await c.execute('TRUNCATE backup_jobs,documents,sessions CASCADE')
    vec=[1.0]+[0.0]*255
    did=await db.upsert_document('Название','Первый текст','https://example.test/1',['Первый текст'],[vec])
    async with db.connection() as c:
        assert (await(await c.execute('SELECT count(*) AS n FROM backup_jobs')).fetchone())['n']==1
        with pytest.raises(RuntimeError):
            async with c.transaction():
                await c.execute('UPDATE documents SET text=%s WHERE id=%s',('Не сохранится',did))
                raise RuntimeError('rollback')
    await db.upsert_document('Название','Первый текст','https://example.test/1',['Первый текст'],[vec])
    async with db.connection() as c:
        assert (await(await c.execute('SELECT count(*) AS n FROM backup_jobs')).fetchone())['n']==1
    assert await auto_backup.run_once(AsyncMock(side_effect=RuntimeError('test')))
    async with db.connection() as c:
        row=await(await c.execute('SELECT * FROM backup_jobs')).fetchone()
        assert row['completed_at'] is None and row['attempts']==1 and row['last_error']
    success=AsyncMock(return_value='/test/backup')
    assert not await auto_backup.run_once(success)
    success.assert_not_awaited()
    async with db.connection() as c:await c.execute('UPDATE backup_jobs SET next_attempt_at=now()')
    assert await auto_backup.run_once(success)
    assert not await auto_backup.run_once(success)
    await db.upsert_document('Название','Второй текст','https://example.test/1',['Второй текст'],[vec])
    async with db.connection() as c:
        rows=await(await c.execute('SELECT * FROM backup_jobs ORDER BY id')).fetchall()
        assert len(rows)==2 and rows[0]['completed_at'] and rows[1]['completed_at'] is None
    # A second worker cannot process an event already owned by the first.
    async with db.connection() as c:
        await c.execute('SELECT pg_advisory_lock(73492012)')
        assert not await auto_backup.run_once(success)
        await c.execute('SELECT pg_advisory_unlock(73492012)')
    assert await auto_backup.run_once(success)
