"""Read the public FL.ru projects feed using the standard library."""
import re
from urllib.parse import urljoin, urlsplit

from .core import normalize_vacancy, plain_text
from .rss import published_at, read_channel

FEED_URL = 'https://www.fl.ru/rss/all.xml?category=5'
LANCER_URL = 'https://1clancer.ru/i/pics/rss/main.xml'
BUDGET = re.compile(r'\s*\(Бюджет:\s*([0-9][0-9\s]*)\s*(₽|руб\.?|RUB)\s*\)\s*$', re.I)


def collect(match, limit=30, min_budget=0):
    channel = read_channel(FEED_URL, 'FL.ru')
    leads = {}
    for item in channel.findall('item'):
        if item.findtext('category', '').strip().casefold() in ('вакансия', 'конкурс'):
            continue
        try:
            link = urlsplit(urljoin(FEED_URL, item.findtext('link', '').strip()))
        except ValueError:
            continue
        project = re.match(r'/projects/(\d+)(?:/|\.html$|$)', link.path)
        title = plain_text(item.findtext('title', ''))
        description = plain_text(item.findtext('description', ''))
        if link.scheme not in ('http', 'https') or link.netloc not in ('fl.ru', 'www.fl.ru') or not project or not title:
            continue
        budget_match = BUDGET.search(title)
        budget = None
        if budget_match:
            digits = ''.join(budget_match[1].split())
            if len(digits) <= 12:
                budget = int(digits)
                title = title[:budget_match.start()].rstrip()
        if not title or not match(f'{title} {description}') or (min_budget and (budget is None or budget < min_budget)):
            continue
        project_id = project[1]
        lead = normalize_vacancy({
            'id': project_id, 'name': title, 'description': description,
            'alternate_url': 'https://www.fl.ru' + link.path,
            'published_at': published_at(item.findtext('pubDate', '')),
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            'salary': {'from': budget, 'to': budget, 'currency': 'RUB'} if budget is not None else None,
        }, source='fl')
        leads.setdefault(project_id, lead)
    return sorted(leads.values(), key=lambda lead: lead['published_at'], reverse=True)[:limit]


def collect_1clancer(match, limit):
    channel = read_channel(LANCER_URL, '1CLancer')
    leads = {}
    for item in channel.findall('item'):
        url = item.findtext('link', '').strip()
        task = re.fullmatch(r'https?://(?:www\.)?1clancer\.ru/(?:offer/taskId=|task/)(\d+)/?', url, re.I)
        title = plain_text(item.findtext('title', ''))
        description = plain_text(item.findtext('description', ''))
        if task and title and match(f'1С {title} {description}'):
            leads[task[1]] = normalize_vacancy({
                'id': task[1], 'name': title, 'description': description,
                'alternate_url': f'https://1clancer.ru/task/{task[1]}',
                'published_at': published_at(item.findtext('pubDate', '')),
                'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            }, source='1clancer')
    return sorted(leads.values(), key=lambda lead: lead['published_at'], reverse=True)[:limit]
