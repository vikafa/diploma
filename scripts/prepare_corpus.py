"""Extract actual public article Markdown from the Gramax/Next page payload."""
from pathlib import Path
import json
import re

ROOT = Path(__file__).resolve().parents[1]


def clean(markdown):
    # Images are not OCR'd and their contents are never guessed.
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)(?:\{[^}]*\})?', '', markdown)
    text = re.sub(r'<(?:script|style)\b[^>]*>.*?</(?:script|style)>', '', text, flags=re.S)
    text = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def main():
    docs = []
    for path in sorted((ROOT / 'data' / 'sources').glob('*.json')):
        record = json.loads(path.read_text())
        data = record['payload'].get('props', {}).get('pageProps', {}).get('data', {})
        markdown = data.get('markdown') or ''
        text = clean(markdown)
        if len(text) < 100:
            continue
        docs.append({'title': data['articleProps']['title'], 'url': record['url'], 'text': text,
                     'reviewed': False, 'contains_images': '![' in markdown,
                     'fetched_date': '2026-11-24'})
    target = ROOT / 'data' / 'corpus.json'
    if target.exists():
        old = {d['url']: d for d in json.loads(target.read_text())}
        for doc in docs:
            prior = old.get(doc['url'], {})
            doc['reviewed'] = prior.get('reviewed', False) and prior.get('text') == doc['text']
    target.write_text(json.dumps(docs, ensure_ascii=False, indent=2))
    print(f'Подготовлено {len(docs)} текстов. Перед загрузкой проверьте содержание в data/corpus.json.')


if __name__ == '__main__':
    main()
