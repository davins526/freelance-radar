"""Diagnostic-only public HTTP probe for Telegram sources.

Bounded research utility: fetches only the public https://t.me/<name> and
https://t.me/s/<name> representations, without cookies, tokens or an account.
It stores nothing except the aggregate result requested via --out.
"""
import argparse
import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')
SOURCES = ('freelancer_1C', 'distantwork_ru', 'freelance_1c_updates',
           'freelansim_ru', 'digitaltender', 'ad_unions')


def fetch(url, timeout=25, max_bytes=900_000):
    request = Request(url, headers={'User-Agent': USER_AGENT, 'Accept-Language': 'ru,en;q=0.8'})
    started = time.monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            headers = {key.lower(): value for key, value in response.headers.items()}
            return {'url': url, 'http_status': response.status,
                    'elapsed_s': round(time.monotonic() - started, 2),
                    'bytes': len(body), 'content_type': headers.get('content-type', ''),
                    'final_url': response.geturl(),
                    'body': body[:max_bytes].decode('utf-8', 'replace')}
    except HTTPError as error:
        error.close()
        return {'url': url, 'http_status': error.code, 'elapsed_s': round(time.monotonic() - started, 2),
                'error': 'http_error', 'body': ''}
    except (URLError, OSError, TimeoutError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        return {'url': url, 'http_status': None, 'elapsed_s': round(time.monotonic() - started, 2),
                'error': type(reason).__name__, 'message': str(reason)[:200], 'body': ''}



class PreviewParser(HTMLParser):
    """Extract channel metadata and widget messages from a t.me/s/ page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ''
        self.description = ''
        self.meta = {}
        self.messages = []
        self.more_before = None
        self.counters = []
        self.page_extra = ''
        self._message = None
        self._capture = None
        self._buffer = []
        self._capture_depth = 0
        self._depth = 0
        self._void = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
                      'link', 'meta', 'param', 'source', 'track', 'wbr'}

    @staticmethod
    def _classes(attrs):
        return (dict(attrs).get('class') or '').split()

    def _start_capture(self, kind):
        self._capture, self._buffer, self._capture_depth = kind, [], 1

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        classes = self._classes(attrs)
        if tag == 'meta':
            name = data.get('property') or data.get('name')
            if name and data.get('content'):
                self.meta[name] = data['content']
        if tag == 'time' and data.get('datetime') and self._message is not None:
            if not self._message['datetime']:
                self._message['datetime'] = data['datetime']
        if tag == 'a':
            if 'tme_messages_more' in classes and data.get('data-before'):
                self.more_before = data['data-before']
            if 'tgme_widget_message_date' in classes and self._message is not None:
                self._message['permalink'] = data.get('href', '')
        if tag == 'div' and 'tgme_widget_message' in classes and data.get('data-post'):
            self._message = {'post': data['data-post'], 'datetime': '', 'permalink': '',
                             'text': '', 'service': 'tgme_widget_message_service' in classes,
                             'views': '', 'has_media': False, 'links': []}
            self._depth = 1
            return
        if self._message is not None and tag == 'div':
            self._depth += 1
        if self._capture:
            if tag == 'br':
                self._buffer.append('\n')
            elif tag not in self._void:
                self._capture_depth += 1
            if self._capture == 'text' and tag == 'a' and self._message is not None and data.get('href'):
                self._message['links'].append(data['href'])
            return
        if self._message is not None:
            if 'tgme_widget_message_text' in classes:
                self._start_capture('text')
            elif 'tgme_widget_message_views' in classes:
                self._start_capture('views')
            elif 'tgme_widget_message_photo_wrap' in classes or 'tgme_widget_message_document_wrap' in classes:
                self._message['has_media'] = True
        if 'tgme_channel_info_description' in classes:
            self._start_capture('description')
        elif 'tgme_page_extra' in classes:
            self._start_capture('extra')
        elif 'counter_value' in classes:
            self._start_capture('counter')
        elif 'tgme_channel_info_header_title' in classes:
            self._start_capture('title')

    def handle_endtag(self, tag):
        if self._capture and tag not in self._void:
            self._capture_depth -= 1
            if self._capture_depth <= 0:
                text = re.sub(r'[ \t]+', ' ', ''.join(self._buffer)).strip()
                if self._capture == 'text' and self._message is not None and text:
                    self._message['text'] = text
                elif self._capture == 'views' and self._message is not None and text:
                    self._message['views'] = text
                elif self._capture == 'description' and text:
                    self.description = text
                elif self._capture == 'extra' and text:
                    self.page_extra = text
                elif self._capture == 'counter' and text:
                    self.counters.append(text)
                elif self._capture == 'title' and text:
                    self.title = text
                self._capture, self._buffer, self._capture_depth = None, [], 0
        if tag == 'div' and self._message is not None:
            self._depth -= 1
            if self._depth == 0:
                self.messages.append(self._message)
                self._message = None

    def handle_data(self, data):
        if self._capture:
            self._buffer.append(data)


def parse_preview(html):
    parser = PreviewParser()
    parser.feed(html)
    parser.close()
    flags = {
        'has_message_widgets': bool(parser.messages),
        'login_wall': 'tgme_page_action' in html and 'tgme_widget_message' not in html,
        'age_restricted': 'sensitive content' in html.lower() or 'spread pornographic' in html.lower(),
        'private_or_missing': 'tgme_page_extra' in html and not parser.messages,
    }
    return {'title': parser.title or parser.meta.get('og:title', ''),
            'description': parser.description or parser.meta.get('og:description', ''),
            'counters': parser.counters, 'page_extra': parser.page_extra,
            'more_before': parser.more_before, 'flags': flags,
            'messages': parser.messages}



def collect_preview(name, pages=3, limit=50, pause=0.8):
    """Fetch at most `pages` public preview pages and return up to `limit` messages."""
    base = f'https://t.me/s/{name}'
    fetched, messages, seen, errors = [], [], set(), []
    url = base
    for _ in range(pages):
        response = fetch(url)
        fetched.append({key: response.get(key) for key in
                        ('url', 'http_status', 'elapsed_s', 'bytes', 'content_type', 'error', 'final_url')})
        if response.get('http_status') != 200:
            errors.append({'url': url, 'status': response.get('http_status'),
                           'error': response.get('error') or response.get('message', '')})
            break
        page = parse_preview(response['body'])
        fetched[-1].update({'title': page['title'], 'counters': page['counters'],
                            'page_extra': page['page_extra'], 'flags': page['flags'],
                            'page_messages': len(page['messages']), 'more_before': page['more_before'],
                            'description': page['description'][:400]})
        for message in page['messages']:
            if message['post'] in seen:
                continue
            seen.add(message['post'])
            messages.append(message)
        if len(messages) >= limit or not page['more_before']:
            break
        url = f'{base}?before={page["more_before"]}'
        time.sleep(pause)
    return {'source': name, 'fetched': fetched, 'errors': errors, 'messages': messages[:limit]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sources', nargs='*', default=list(SOURCES))
    parser.add_argument('--pages', type=int, default=3)
    parser.add_argument('--limit', type=int, default=50)
    parser.add_argument('--out', type=Path, default=None)
    parser.add_argument('--with-text', action='store_true')
    args = parser.parse_args()
    results = []
    for name in args.sources:
        print(f'probing {name} ...', flush=True)
        direct = fetch(f'https://t.me/{name}')
        preview = collect_preview(name, pages=args.pages, limit=args.limit)
        messages = preview['messages']
        record = {
            'source': name,
            'direct': {key: direct.get(key) for key in
                       ('url', 'http_status', 'elapsed_s', 'bytes', 'content_type', 'error', 'final_url')},
            'direct_meta': {},
            'preview': preview['fetched'],
            'errors': preview['errors'],
            'message_count': len(messages),
            'message_ids': [m['post'] for m in messages],
            'datetimes': [m['datetime'] for m in messages if m['datetime']],
            'with_text': sum(bool(m['text']) for m in messages),
            'with_media': sum(bool(m['has_media']) for m in messages),
            'service_messages': sum(bool(m['service']) for m in messages),
            'with_links': sum(bool(m['links']) for m in messages),
        }
        if direct.get('body'):
            page = parse_preview(direct['body'])
            record['direct_meta'] = {'title': page['title'], 'description': page['description'][:400],
                                     'page_extra': page['page_extra'], 'flags': page['flags'],
                                     'counters': page['counters']}
        if args.with_text:
            record['texts'] = [{'post': m['post'], 'datetime': m['datetime'],
                                'views': m['views'], 'service': m['service'],
                                'links': m['links'], 'text': m['text'][:1200]} for m in messages]
        results.append(record)
        time.sleep(1.0)
    payload = json.dumps(results, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding='utf-8')
        print(f'wrote {args.out}')
    else:
        print(payload)


if __name__ == '__main__':
    main()
