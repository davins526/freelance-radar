"""Работа с официальным HH API без парсинга страниц и обхода ограничений."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = 'https://api.hh.ru'


class HHError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class HHClient:
    def __init__(self, user_agent: str, token: str = '', opener=None, pause: float = 0.35,
                 client_id: str = '', client_secret: str = '', token_cache: Path | None = None):
        if not user_agent.strip():
            raise HHError('Укажите HH_USER_AGENT в .env: название приложения и реальный контактный email.')
        self.user_agent = user_agent.strip()
        self.token = token.strip()
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.token_cache = Path(token_cache) if token_cache else None
        self.opener = opener or urlopen
        self.pause = pause

    @classmethod
    def from_environment(cls, opener=None, pause: float = 0.35):
        # Здесь не происходит HTTP-запросов: проверка настройки безопасна.
        from pathlib import Path
        return cls(os.getenv('HH_USER_AGENT', ''), os.getenv('HH_ACCESS_TOKEN', ''),
                   opener=opener, pause=pause, client_id=os.getenv('HH_CLIENT_ID', ''),
                   client_secret=os.getenv('HH_CLIENT_SECRET', ''),
                   token_cache=Path(os.getenv('RADAR_DB_PATH', str(Path(__file__).resolve().parent.parent / 'data' / 'leads.sqlite3'))).parent / '.hh_app_token.json')

    @property
    def auth_mode(self):
        if self.token:
            return 'access_token'
        if self.client_id and self.client_secret:
            return 'application_credentials'
        return 'anonymous'

    def _token_from_cache(self):
        if not self.token_cache or not self.token_cache.exists():
            return ''
        try:
            cache = json.loads(self.token_cache.read_text(encoding='utf-8'))
            if cache.get('client_id') == self.client_id:
                return str(cache.get('access_token') or '')
        except (ValueError, OSError):
            pass
        return ''

    def _application_token(self):
        """client_credentials; один токен на приложение. Не обновлять при каждом запросе."""
        if not (self.client_id and self.client_secret):
            return ''
        cached = self._token_from_cache()
        if cached:
            return cached
        values = urlencode({'grant_type': 'client_credentials', 'client_id': self.client_id,
                            'client_secret': self.client_secret}).encode('ascii')
        request = Request(BASE_URL + '/token', data=values, headers={
            'User-Agent': self.user_agent, 'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json'}, method='POST')
        try:
            with self.opener(request, timeout=16) as response:
                obj = json.loads(response.read().decode('utf-8'))
        except HTTPError as e:
            raise HHError(f'HH отклонил выдачу токена приложения (HTTP {e.code}). Проверьте client_id/client_secret и права.', e.code) from e
        except (URLError, TimeoutError, OSError) as e:
            raise HHError(f'Ошибка сети при получении токена HH: {e}') from e
        except (ValueError, UnicodeError) as e:
            raise HHError('HH вернул некорректный ответ при выдаче токена приложения.') from e
        token = str(obj.get('access_token') or '') if isinstance(obj, dict) else ''
        if not token:
            raise HHError('HH не вернул access_token приложения.')
        if self.token_cache:
            self.token_cache.parent.mkdir(parents=True, exist_ok=True)
            temp = self.token_cache.with_suffix('.tmp')
            try:
                # В POSIX создание с правами владельца; файл игнорируется Git.
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    json.dump({'client_id': self.client_id, 'access_token': token}, handle)
                os.replace(temp, self.token_cache)
            except OSError as e:
                raise HHError(f'Не удалось сохранить токен HH локально: {e}') from e
        return token

    def _bearer(self):
        return self.token or self._application_token()

    def get(self, path: str, params: dict | None = None) -> dict:
        if not re.fullmatch(r'/[a-z0-9/_-]+', path, flags=re.I):
            raise ValueError('Некорректный путь HH API')
        url = BASE_URL + path
        if params:
            url += '?' + urlencode(params)
        headers = {'User-Agent': self.user_agent, 'Accept': 'application/json'}
        token = self._bearer()
        if token:
            headers['Authorization'] = 'Bearer ' + token
        try:
            with self.opener(Request(url, headers=headers), timeout=16) as response:
                return json.loads(response.read().decode('utf-8'))
        except HTTPError as e:
            if e.code == 403:
                raise HHError('HH вернул 403: CAPTCHA или нет доступа. Нужен OAuth-токен. Защиту не обходим.', 403) from e
            if e.code == 429:
                raise HHError('HH ограничил частоту запросов (429). Попробуйте позже.', 429) from e
            if e.code == 401:
                raise HHError('Токен HH недействителен (401). Проверьте .env или токен приложения.', 401) from e
            if e.code == 404:
                raise HHError('Вакансия не найдена (404).', 404) from e
            raise HHError(f'Ошибка HH API: HTTP {e.code}.', e.code) from e
        except (URLError, TimeoutError, OSError) as e:
            raise HHError(f'Ошибка сети при обращении к HH: {e}') from e
        except (ValueError, UnicodeError) as e:
            raise HHError('HH вернул некорректный JSON.') from e

    def get_employer(self, employer_id: str) -> dict:
        """Official HH employer card; it does not guarantee INN or financial data."""
        if not re.fullmatch(r'\d{1,16}', str(employer_id)):
            raise ValueError('Некорректный ID работодателя HH')
        return self.get(f'/employers/{employer_id}')

    def check_connection(self):
        """Реальная, минимальная проверка поиска, а не фиктивная проверка .env."""
        data = self.get('/vacancies', {'text': '1С', 'per_page': 1, 'page': 0})
        return {'ok': True, 'found': int(data.get('found', 0)), 'auth_mode': self.auth_mode}

    def search(self, query: str, limit: int = 15) -> list[dict]:
        if not query.strip() or len(query) > 500:
            raise ValueError('Поисковый запрос должен содержать от 1 до 500 символов')
        response = self.get('/vacancies', {'text': query, 'per_page': min(max(limit, 1), 50),
                                           'page': 0, 'order_by': 'publication_time', 'period': 7})
        return response.get('items', [])

    def details(self, vacancy_id: str) -> dict:
        if not re.fullmatch(r'\d{1,16}', str(vacancy_id)):
            raise ValueError('Некорректный идентификатор вакансии')
        return self.get(f'/vacancies/{vacancy_id}')

    def collect(self, queries: list[str], *, limit_per_query: int = 15, max_details: int = 30) -> list[dict]:
        found = {}
        for query in queries[:3]:
            for row in self.search(query, limit_per_query):
                if row.get('id'):
                    found[str(row['id'])] = row
            if self.pause:
                time.sleep(self.pause)
        result = []
        for row in list(found.values())[:max_details]:
            try:
                detail = self.details(str(row['id']))
            except HHError as error:
                # Не теряем всё сканирование из-за удалённой вакансии.
                if error.status == 404:
                    continue
                raise
            result.append(detail)
            if self.pause:
                time.sleep(self.pause)
        return result
