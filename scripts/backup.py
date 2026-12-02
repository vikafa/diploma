"""Consistent local backups and isolated restore verification. Never restore over production."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime,timezone
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict,make_conninfo

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.config import settings
PG=Path('/opt/homebrew/opt/postgresql@18/bin')
BACKUPS=ROOT/'backups'


def config():
    cfg=conninfo_to_dict(settings.database_url.get_secret_value())
    if cfg.get('host') not in {'localhost','127.0.0.1'} or cfg.get('port')!='55432':
        raise RuntimeError('Эта команда предназначена только для локальной базы localhost:55432.')
    return cfg


def command(binary,cfg,*args):
    # Credentials are passed in the child environment, never in command arguments or logs.
    env=os.environ.copy()
    for k in list(env):
        if k.startswith('PG'):env.pop(k)
    for key,var in [('host','PGHOST'),('port','PGPORT'),('user','PGUSER'),('password','PGPASSWORD'),('dbname','PGDATABASE')]:
        if key in cfg:env[var]=cfg[key]
    result=subprocess.run([str(PG/binary),*map(str,args)],env=env,capture_output=True)
    if result.returncode:
        errors=[line for line in result.stderr.decode(errors='replace').splitlines() if line.startswith(binary+': error:')]
        detail=(errors[0][:400] if errors else 'Подробности не получены.')
        for secret in [cfg.get('password'),settings.yandex_api_key.get_secret_value(),settings.telegram_bot_token.get_secret_value()]:
            if secret:detail=detail.replace(secret,'[скрыто]')
        raise RuntimeError(f'{binary}: операция не выполнена (код {result.returncode}). '+detail)


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()


def fingerprints(conn):
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    tables=[r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")]
    result={}
    for table in tables:
        # Sorted row hashes retain duplicate rows and do not require a particular primary key.
        hashes=[]
        with conn.cursor(name='backup_'+uuid.uuid4().hex) as cursor:
            cursor.execute(sql.SQL('SELECT to_jsonb(t)::text FROM public.{} t').format(sql.Identifier(table)))
            for row in cursor:hashes.append(hashlib.sha256(row[0].encode()).hexdigest())
        result[table]={'rows':len(hashes),'sha256':hashlib.sha256('\n'.join(sorted(hashes)).encode()).hexdigest()}
    return result


def create():
    cfg=config()
    BACKUPS.mkdir(mode=0o700,exist_ok=True);BACKUPS.chmod(0o700)
    name=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:6]
    pending=BACKUPS/('.partial-'+name);pending.mkdir(mode=0o700)
    try:
        with psycopg.connect(make_conninfo(**cfg)) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            snapshot=conn.execute('SELECT pg_export_snapshot()').fetchone()[0]
            tables=fingerprints(conn)
            command('pg_dump',cfg,'--format=custom','--no-owner','--no-acl','--snapshot='+snapshot,'--file',pending/'database.dump')
        for relative in ['.env','README.md','requirements.txt','requirements-lock.txt','data/corpus.json','data/helpdesk-review.json']:
            source=ROOT/relative
            if source.is_file():
                dest=pending/relative;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,dest)
        for relative in ['app','scripts','static']:
            if (ROOT/relative).exists():
                shutil.copytree(ROOT/relative,pending/relative,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        for source in ROOT.glob('*.command'):
            shutil.copyfile(source,pending/source.name)
        manifest={'format':1,'created_at':datetime.now(timezone.utc).isoformat(),'source_database':cfg['dbname'],
                  'postgres_major':18,'tables':tables,'files':{}}
        for path in pending.rglob('*'):
            path.chmod(0o700 if path.is_dir() else 0o600)
            if path.is_file():manifest['files'][str(path.relative_to(pending))]=digest(path)
        (pending/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
        (pending/'manifest.json').chmod(0o600)
        target=BACKUPS/name;pending.rename(target)
        print('Резервная копия создана:',target)
        print('Таблиц:',len(tables),'файлов:',len(manifest['files']))
        return target
    except BaseException:
        shutil.rmtree(pending,ignore_errors=True)
        raise


def checked_manifest(path):
    manifest=json.loads((path/'manifest.json').read_text())
    if manifest.get('format')!=1 or 'database.dump' not in manifest.get('files',{}):raise RuntimeError('Неподдерживаемая резервная копия.')
    for relative,expected in manifest['files'].items():
        file=(path/relative).resolve()
        if not file.is_relative_to(path.resolve()) or not file.is_file() or digest(file)!=expected:
            raise RuntimeError('Нарушена целостность файлов резервной копии.')
    return manifest


def verify(path):
    cfg=config();path=path.resolve();manifest=checked_manifest(path)
    name='stroykai_restore_check_'+uuid.uuid4().hex[:16]
    admin_cfg={**cfg,'dbname':'postgres'};target_cfg={**cfg,'dbname':name};created=False
    report={'backup':path.name,'checked_at':datetime.now(timezone.utc).isoformat(),'success':False}
    try:
        with psycopg.connect(make_conninfo(**admin_cfg),autocommit=True) as admin:
            admin.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(name)));created=True
        command('pg_restore',target_cfg,'--dbname',name,'--exit-on-error','--single-transaction','--no-owner','--no-acl',path/'database.dump')
        with psycopg.connect(make_conninfo(**target_cfg)) as conn:
            actual=fingerprints(conn)
            if actual!=manifest['tables']:raise RuntimeError('Восстановленные строки отличаются от снимка резервной копии.')
            version=conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
            if not version:raise RuntimeError('Расширение pgvector не восстановлено.')
            vector=conn.execute('SELECT embedding FROM fragments LIMIT 1').fetchone()
            if vector:
                conn.execute('SELECT id FROM fragments ORDER BY embedding <=> %s::vector LIMIT 5',(str(vector[0]),)).fetchall()
            refs=0
            # Also recover media into an isolated directory, not over working assets.
            with tempfile.TemporaryDirectory(prefix='stroykai-assets-') as temp:
                media_path=path/'static/knowledge-images'
                if media_path.exists():shutil.copytree(media_path,Path(temp)/'static/knowledge-images')
                for (media,) in conn.execute('SELECT media FROM documents'):
                    for item in media:
                        url=item['url'];relative=url.lstrip('/')
                        if not url.startswith('/static/knowledge-images/') or relative not in manifest['files']:
                            raise RuntimeError('Скриншот из базы отсутствует в копии.')
                        restored=(Path(temp)/relative).resolve()
                        if not restored.is_relative_to(Path(temp).resolve()) or digest(restored)!=manifest['files'][relative]:
                            raise RuntimeError('Скриншот восстановлен некорректно.')
                        refs+=1
            # Check restored sequences will not reuse existing IDs.
            for table,column in [('api_usage','id'),('answer_feedback','message_id'),('knowledge_revisions','id'),('backup_jobs','id')]:
                seq=conn.execute('SELECT pg_get_serial_sequence(%s,%s)',(table,column)).fetchone()[0]
                if seq:
                    value=conn.execute(sql.SQL('SELECT last_value,is_called FROM {}').format(sql.Identifier(*seq.split('.')))).fetchone()
                    maximum=conn.execute(sql.SQL('SELECT max({}) FROM {}').format(sql.Identifier(column),sql.Identifier(table))).fetchone()[0]
                    if maximum is not None and (value[0]<maximum or (value[0]==maximum and not value[1])):
                        raise RuntimeError('Последовательность идентификаторов восстановлена некорректно.')
        report.update(success=True,tables=actual,media_references=refs,pgvector_version=version[0],vector_search_checked=bool(vector))
    finally:
        if created:
            with psycopg.connect(make_conninfo(**admin_cfg),autocommit=True) as admin:
                admin.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))
        report['temporary_database_removed']=created
        out=path/'restore-check.json';out.write_text(json.dumps(report,ensure_ascii=False,indent=2));out.chmod(0o600)
    print('Восстановление проверено. Все строки совпали со снимком, поиск pgvector работает.')
    print('Ссылок на восстановленные изображения:',refs)
    print('Временная база удалена. Рабочая база не изменена.')
    print('Отчёт:',out)


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['create','verify','create-and-verify'])
    parser.add_argument('backup',nargs='?')
    args=parser.parse_args()
    if args.action=='verify':
        if args.backup:path=Path(args.backup)
        else:
            paths=sorted(p for p in BACKUPS.glob('*') if p.is_dir() and (p/'manifest.json').exists())
            if not paths:raise RuntimeError('Сначала создайте резервную копию.')
            path=paths[-1]
        verify(path)
    else:
        path=create()
        if args.action=='create-and-verify':verify(path)

if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(str(exc) if isinstance(exc,RuntimeError) else f'Операция не завершена ({type(exc).__name__}). Рабочая база не заменялась.',file=sys.stderr)
        sys.exit(1)
