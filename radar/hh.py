"""Работа с официальным HH API без парсинга страниц и обхода ограничений."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from .core import normalize_vacancy, plain_text
from .rss import published_at, read_channel

BASE_URL = 'https://api.hh.ru'
RSS_URL = 'https://hh.ru/search/vacancy/rss'
# Reasons a vacancy is not an order: the RSS feed cannot filter them, so the gate runs here.
NOT_AN_ORDER = ('staff', 'not_1c', 'other_role', 'equipment', 'study')


def project_only_lead(lead):
    """True when the publication can be an order for a 1C developer.

    The RSS snippet is a truncated description, so this is a conservative filter: it only
    drops what the hard gates already reject structurally (staff vacancy, non-1C, another
    role, equipment work, study task). A kept lead is not «verified as an order», it is
    «not rejected», and the feed gate still applies the same rules to the full text.
    """
    from .scoring import gate_of
    return gate_of(lead)[0] not in NOT_AN_ORDER


def collect_rss(queries, *, limit_per_query=15, max_details=30, project_only=False, search_fields=('name',)):
    """Public HH RSS: the only HH access path without an API key.

    Measured on 2026-11-22 against the live feed: the RSS endpoint returns a fixed window
    of 20 items and ignores ``per_page``. It accepts ``text``/``search_field`` but it does
    NOT apply ``employment_form``: asking for ``PROJECT``/``PART`` returned couriers,
    waiters and tutors instead of orders, and the text constraint was dropped at the same
    time. So the request carries no employment filter, and the format filter runs locally
    (:func:`project_only_lead`) — the alternative was silently storing staff vacancies.
    """
    leads = {}
    for query in queries:
        params = {'text': query, 'search_field': search_fields, 'order_by': 'publication_time',
                  'enable_snippets': 'true', 'no_magic': 'true'}
        channel = read_channel(f'{RSS_URL}?{urlencode(params, doseq=True)}', 'HeadHunter')
        accepted = 0
        for item in channel.findall('item'):
            try:
                url = urlsplit(item.findtext('link', '').strip())
            except ValueError:
                continue
            vacancy = re.fullmatch(r'/vacancy/(\d+)/?', url.path)
            title = plain_text(item.findtext('title', ''))
            if not title or not vacancy or url.scheme not in ('https', 'http') or url.netloc not in ('hh.ru', 'www.hh.ru'):
                continue
            vacancy_id = vacancy[1]
            if vacancy_id in leads:
                continue
            summary = item.findtext('description', '')
            paragraphs = map(plain_text, re.findall(r'(?is)<p\b[^>]*>(.*?)</p>', summary))
            employer = next((text.partition(':')[2].strip() for text in paragraphs
                             if text.startswith('Вакансия компании:')), '')
            raw = {'id': vacancy_id, 'name': title, 'description': summary,
                   'alternate_url': f'https://hh.ru/vacancy/{vacancy_id}',
                   'employer': {'name': employer}, 'published_at': published_at(item.findtext('pubDate', ''))}
            lead = {**normalize_vacancy(raw), 'description_excerpt': True}
            if project_only and not project_only_lead(lead):
                continue
            leads[vacancy_id] = lead
            accepted += 1
            if len(leads) >= max_details:
                return list(leads.values())
            if accepted >= limit_per_query:
                break
    return list(leads.values())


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
        from .settings import database_path
        database = database_path(Path(__file__).resolve().parent.parent)
        return cls(os.getenv('HH_USER_AGENT', ''), os.getenv('HH_ACCESS_TOKEN', ''),
                   opener=opener, pause=pause, client_id=os.getenv('HH_CLIENT_ID', ''),
                   client_secret=os.getenv('HH_CLIENT_SECRET', ''),
                   token_cache=database.parent / '.hh_app_token.json')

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
            url += '?' + urlencode(params, doseq=True)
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

    def search(self, query: str, limit: int = 15, *, project_only=False) -> list[dict]:
        if not query.strip() or len(query) > 500:
            raise ValueError('Поисковый запрос должен содержать от 1 до 500 символов')
        params = {'text': query, 'per_page': min(max(limit, 1), 50),
                  'page': 0, 'order_by': 'publication_time', 'period': 7}
        if project_only:
            params['employment_form'] = ('PROJECT', 'PART')
        response = self.get('/vacancies', params)
        return response.get('items', [])

    def details(self, vacancy_id: str) -> dict:
        if not re.fullmatch(r'\d{1,16}', str(vacancy_id)):
            raise ValueError('Некорректный идентификатор вакансии')
        return self.get(f'/vacancies/{vacancy_id}')

    def collect(self, queries: list[str], *, limit_per_query: int = 15, max_details: int = 30,
                project_only=False) -> list[dict]:
        return list(self.iter_details(queries, limit_per_query=limit_per_query, max_details=max_details,
                                      project_only=project_only))

    def iter_details(self, queries, *, limit_per_query=15, max_details=30, project_only=False):
        found = {}
        for query in queries[:3]:
            for row in self.search(query, limit_per_query, project_only=project_only):
                if row.get('id'):
                    found[str(row['id'])] = row
            if self.pause:
                time.sleep(self.pause)
        for row in list(found.values())[:max_details]:
            try:
                detail = self.details(str(row['id']))
            except HHError as error:
                # Не теряем всё сканирование из-за удалённой вакансии.
                if error.status == 404:
                    continue
                raise
            yield detail
            if self.pause:
                time.sleep(self.pause)
