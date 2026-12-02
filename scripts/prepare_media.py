"""Preserve source images and their preceding text, never invent image URLs."""
import asyncio
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote
import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app import db
from scripts.prepare_corpus import clean


async def main():
    approved={d['url']:d for d in json.loads((ROOT/'data/corpus.json').read_text()) if d.get('reviewed')}
    directory=ROOT/'static/knowledge-images'
    directory.mkdir(exist_ok=True)
    report=[]
    async with db.connection() as conn:
        await conn.execute(db.DDL)
    async with httpx.AsyncClient(timeout=30,follow_redirects=False) as client:
        for path in (ROOT/'data/sources').glob('*.json'):
            record=json.loads(path.read_text())
            if record['url'] not in approved:
                continue
            data=record['payload']['props']['pageProps']['data']
            markdown=data.get('markdown',''); media=[]; previous=0; caption=''
            # Partial articles must not leak excluded claims back through image captions.
            if approved[record['url']].get('media_policy') == 'exclude':
                markdown=''
            for match in re.finditer(r'!\[[^\]]*\]\(([^)]+)\)(?:\{[^}]*\})?',markdown):
                before=clean(markdown[previous:match.start()]).strip()
                if before: caption=before[-1200:]
                previous=match.end()
                src=match[1]
                if not src.startswith('./') or not caption:
                    continue
                article=data['articleProps']['pathname'].split('/new-catalog/',1)[1]
                url='https://docs.stroykai.com/api/catalogs/new-catalog/articles/'+quote(article,safe='')+'/resources/'+quote(src,safe='')
                digest=hashlib.sha256(url.encode()).hexdigest()[:24]
                cached=next((p for p in directory.glob(digest+'.*') if p.suffix in {'.png','.jpg','.webp'}),None)
                if cached:
                    name=cached.name
                else:
                    try:
                        r=await client.get(url)
                    except httpx.HTTPError:
                        print('Ошибка загрузки изображения:',src,flush=True);continue
                    content_type=r.headers.get('content-type','').split(';')[0]
                    suffix={'image/png':'.png','image/jpeg':'.jpg','image/webp':'.webp'}.get(content_type)
                    if r.status_code!=200 or not suffix or len(r.content)>10_000_000:
                        print('Пропущено изображение:',src,flush=True);continue
                    name=digest+suffix
                    (directory/name).write_bytes(r.content)
                reviewed_caption=approved[record['url']].get('media_captions',{}).get(name,caption)
                media.append({'id':name,'url':'/static/knowledge-images/'+name,'caption':reviewed_caption,
                              'source_url':record['url']})
            async with db.connection() as conn:
                from psycopg.types.json import Jsonb
                await conn.execute('UPDATE documents SET media=%s WHERE url=%s',(Jsonb(media),record['url']))
            report.append({'url':record['url'],'images':len(media)})
            print(data['articleProps']['title'],len(media),flush=True)
    (ROOT/'data/media-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':
    asyncio.run(main())
