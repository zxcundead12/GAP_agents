"""Load a small local .env without executing code or overriding shell settings."""
import getpass
import json
import os
from pathlib import Path
import re


ENV_NAMES = frozenset({
    'GAP_BACKEND', 'GAP_API_URL', 'GAP_API_TOKEN', 'GAP_LLM_BASE_URL',
    'GAP_LLM_MODEL', 'GAP_LLM_API_KEY', 'GAP_LLM_RESPONSE_FORMAT', 'GROQ_API_KEY',
    'GAP_REMOTE_SEPARATOR',
})


def env_values(root):
    path = Path(root) / '.env'
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        name, separator, value = line.partition('=')
        name, value = name.strip(), value.strip()
        if not separator or name not in ENV_NAMES:
            raise ValueError('Неизвестная настройка в .env; сверяйтесь с .env.example')
        if value.startswith('"'):
            value = json.loads(value)
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        if not isinstance(value, str) or any(c in value for c in '\r\n\0'):
            raise ValueError('Настройки .env должны быть однострочными строками')
        values[name] = value
    return values


def load_env(root):
    for key, value in env_values(root).items():
        os.environ.setdefault(key, value)


def configure(root, show_secrets=False):
    """Write only a local git-ignored .env; never print existing credentials."""
    from urllib.parse import urlsplit
    from gap_integration.http_client import GapClient
    current = env_values(root)

    def prompt(name, label, default='', secret=False):
        old = os.environ.get(name, current.get(name, default))
        suffix = ' [Enter — оставить]' if secret and old else (f' [{old}]' if old and not secret else '')
        reader = input if show_secrets or not secret else getpass.getpass
        value = reader(label + suffix + ': ').strip() or old
        if not value or any(c in value for c in '\r\n\0'):
            raise ValueError('Настройка не может быть пустой или многострочной: ' + name)
        return value

    values = {
        'GAP_BACKEND': 'http',
        'GAP_LLM_BASE_URL': prompt('GAP_LLM_BASE_URL', 'Base URL LLM', 'https://routerai.ru/api/v1'),
        'GAP_LLM_MODEL': prompt('GAP_LLM_MODEL', 'Имя модели', 'deepseek/deepseek-v4-pro-0813'),
        'GAP_LLM_API_KEY': prompt('GAP_LLM_API_KEY', 'Ключ LLM', secret=True),
        'GAP_LLM_RESPONSE_FORMAT': 'json_object',
        'GAP_API_URL': prompt('GAP_API_URL', 'Адрес GAP API преподавателя (без /health)'),
        'GAP_API_TOKEN': prompt('GAP_API_TOKEN', 'Токен GAP API (без Bearer)', secret=True),
    }
    url = urlsplit(values['GAP_LLM_BASE_URL'])
    if (url.scheme != 'https' or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError('Base URL LLM должен быть HTTPS-адресом без ключа и параметров')
    GapClient(values['GAP_API_URL'], values['GAP_API_TOKEN'])
    path = Path(root) / '.env'
    # Preserve other recognized settings; credentials are never included in stdout.
    current.update(values)
    path.write_text('# Local credentials. Do not commit or share.\n' + ''.join(
        key + '=' + json.dumps(value, ensure_ascii=False) + '\n' for key, value in current.items()), encoding='utf-8')
    os.environ.update(values)
    print('Настройки сохранены в локальном .env. Сетевые запросы не выполнялись.')
    return 0
