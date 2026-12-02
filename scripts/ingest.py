"""Load reviewed documents only; actual embeddings come from Yandex API."""
import asyncio
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import db
from app.config import settings
from app.llm import YandexClient, ProviderError


async def split_text(text, count, maximum=500, overlap=50):
    """Keep exact source substrings; measure with provider tokenizer, not word count."""
    result = []
    start = 0
    while start < len(text):
        end = min(len(text), start + 2500)
        while await count(text[start:end]) > maximum:
            end = start + max(1, (end - start) * 3 // 4)
        if end < len(text):
            boundary = max(text.rfind('\n', start + (end-start)//2, end),
                           text.rfind(' ', start + (end-start)//2, end))
            if boundary > start:
                end = boundary
        chunk = text[start:end].strip()
        if chunk:
            result.append(chunk)
        if end >= len(text):
            break
        # A bounded source suffix supplies overlap without duplicating an entire chunk.
        suffix = text[max(start + 1, end - 250):end]
        while suffix and await count(suffix) > overlap:
            suffix = suffix[max(1, len(suffix)//4):]
        next_start = max(start + 1, end - len(suffix))
        space = text.find(' ', next_start, end)
        start = space + 1 if space >= 0 else next_start
    return result


async def main(path):
    documents = json.loads(Path(path).read_text())
    approved = [d for d in documents if d.get('reviewed') is True]
    if not approved:
        raise SystemExit('Нет проверенных текстов. Проверьте data/corpus.json и поле reviewed.')
    if not settings.yandex_configured:
        raise SystemExit('Сначала подключите Yandex AI Studio через scripts/configure.py yandex.')
    # Initialize schema without interrupting an app's active messages.
    async with db.connection() as conn:
        await conn.execute(db.DDL)
    client = YandexClient()
    manifest = []
    try:
        for doc in approved:
            async with db.connection() as conn:
                existing = await (await conn.execute(
                    "SELECT d.id,d.title,d.text,count(f.id) AS chunks FROM documents d "
                    "LEFT JOIN fragments f ON f.document_id=d.id WHERE d.url=%s "
                    "AND d.status='confirmed' GROUP BY d.id", (doc['url'],)
                )).fetchone()
            if existing and existing['title']==doc['title'] and existing['text']==doc['text'] and existing['chunks']:
                manifest.append({'document_id':str(existing['id']), 'title':doc['title'],
                                 'url':doc['url'], 'chunks':existing['chunks'], 'unchanged':True})
                print(f'Без изменений: {doc["title"]}', flush=True)
                continue
            async def count(text):
                model = settings.yandex_model
                uri = model if model.startswith('gpt://') else f'gpt://{settings.yandex_folder_id}/{model}'
                response = await client._post('tokenize', {'modelUri': uri, 'text': text})
                return len(response['tokens'])
            chunks = await split_text(doc['text'], count)
            # Repeated headings such as "Основная информация" need their article context.
            chunks = [doc['title'] + '\n\n' + chunk for chunk in chunks]
            vectors = [await client.embed(doc['title'] + '\n' + chunk, kind='doc') for chunk in chunks]
            did = await db.upsert_document(doc['title'], doc['text'], doc['url'], chunks, vectors)
            manifest.append({'document_id': did, 'title': doc['title'], 'url': doc['url'], 'chunks': len(chunks)})
            print(f'Загружено: {doc["title"]} ({len(chunks)} фрагментов)')
        (ROOT / 'data' / 'ingestion-report.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    except ProviderError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        await client.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('path', nargs='?', default=str(ROOT / 'data' / 'corpus.json'))
    asyncio.run(main(parser.parse_args().path))
