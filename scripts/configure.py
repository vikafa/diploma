"""Interactive secret entry. Values are saved locally and never printed."""
from pathlib import Path
from getpass import getpass
import argparse
import secrets
import time
import httpx
from dotenv import set_key

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / '.env'


def save(key, value):
    if '\n' in value or '\r' in value:
        raise ValueError('Значение должно быть одной строкой.')
    ENV.touch(mode=0o600, exist_ok=True)
    ENV.chmod(0o600)
    set_key(ENV, key, value)


def yandex():
    print('Настройка Yandex AI Studio. Ключ при вводе не отображается.')
    folder = input('Идентификатор каталога (folder ID): ').strip()
    key = getpass('API-ключ сервисного аккаунта: ').strip()
    if not folder or not key:
        print('Пустые значения не сохранены.')
        return
    save('YANDEX_FOLDER_ID', folder)
    save('YANDEX_API_KEY', key)
    save('YANDEX_MODEL', 'yandexgpt-5.1')
    print('Доступ сохранён. Проверка модели выполняется отдельной командой check_connections.py.')


def telegram():
    print('Закройте работающий прототип перед настройкой Telegram.')
    token = getpass('Токен бота от BotFather: ').strip()
    if not token:
        print('Токен не изменён.')
        return
    base = 'https://api.telegram.org/bot' + token
    with httpx.Client(timeout=35) as client:
        try:
            me = client.post(base + '/getMe').json()
            webhook = client.post(base + '/getWebhookInfo').json()
            if not me.get('ok'):
                print('Telegram не принял токен. Проверьте его в BotFather.')
                return
            if webhook.get('result', {}).get('url'):
                print('У бота настроен webhook другого приложения. Используйте отдельного бота или отключите старое приложение.')
                return
            code = secrets.token_urlsafe(12)
            print('Для привязки ответственного сотрудника откройте ссылку и нажмите «Запустить»:')
            print(f'https://t.me/{me["result"]["username"]}?start={code}')
            print('Ожидание 3 минуты. Сообщения других пользователей не будут использованы.')
            deadline = time.monotonic() + 180
            offset = 0
            while time.monotonic() < deadline:
                response = client.post(base + '/getUpdates', json={
                    'offset': offset, 'timeout': 20, 'allowed_updates': ['message']}).json()
                if not response.get('ok'):
                    print('Не удалось получить сообщения. Остановите другие приложения, использующие этого бота.')
                    return
                for update in response['result']:
                    offset = max(offset, update['update_id'] + 1)
                    msg = update.get('message', {})
                    if msg.get('text') != '/start ' + code or msg.get('chat', {}).get('type') != 'private':
                        continue
                    save('TELEGRAM_BOT_TOKEN', token)
                    save('TELEGRAM_STAFF_CHAT_ID', str(msg['chat']['id']))
                    save('TELEGRAM_STAFF_USER_ID', str(msg['from']['id']))
                    print('Личный чат ответственного сотрудника привязан. Теперь можно запустить прототип.')
                    return
            print('Привязка не завершена. Запустите настройку Telegram ещё раз.')
        except (httpx.HTTPError, ValueError, KeyError):
            print('Связь с Telegram не установлена. Секретные значения не выводятся.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('service', choices=['yandex', 'telegram', 'all'], default='all', nargs='?')
    args = parser.parse_args()
    if args.service in ('yandex', 'all'):
        yandex()
    if args.service in ('telegram', 'all'):
        telegram()
