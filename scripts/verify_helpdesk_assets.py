import asyncio,json,sys
from pathlib import Path
import httpx
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app import db
async def main():
 corpus=[d for d in json.loads((ROOT/'data/corpus.json').read_text()) if d.get('reviewed')]
 async with db.connection() as c:
  rows=await(await c.execute('SELECT title,url,text,media FROM documents WHERE status=\'confirmed\'')).fetchall()
  staff=await(await c.execute("SELECT count(*) n FROM documents WHERE source_type <> 'documentation' AND status='confirmed'")).fetchone()
 byurl={d['url']:d for d in rows}; images=[]
 for d in corpus:
  assert d['url'] in byurl,d['title']
  row=byurl[d['url']];assert row['text']==d['text'],d['title']
  if d.get('media_policy')=='exclude':assert not row['media'],d['title']
  for m in row['media']:
   assert (ROOT/m['url'].lstrip('/')).is_file(),m['url']
   assert m['source_url']==d['url']
   images.append(m)
 async with httpx.AsyncClient() as client:
  response=await client.get('http://127.0.0.1:8000'+images[-1]['url'])
  assert response.status_code==200
  assert response.headers['content-type'].startswith('image/')
 print(json.dumps({'verified_documents':len(corpus),'image_references':len(images),'unique_images':len({m['id'] for m in images}),'other_confirmed_documents':staff['n'],'sample_image_http':200},ensure_ascii=False))
if __name__=='__main__':asyncio.run(main())
