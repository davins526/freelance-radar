"""Transport and date parsing for public RSS feeds."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from .transport import NETWORK_ERRORS, network_message, read_response

MAX_FEED_BYTES = 2_000_000


class RSSError(Exception):
    pass


def read_channel(url, name):
    request = Request(url, headers={'User-Agent': 'OneCLeadRadar/0.4',
                                    'Accept': 'application/rss+xml, application/xml, text/xml'})
    try:
        raw = read_response(request, urlopen, MAX_FEED_BYTES)
    except HTTPError as error:
        error.close()
        raise RSSError(f'{name}: лента недоступна (HTTP {error.code}).') from error
    except NETWORK_ERRORS as error:
        raise RSSError(f'{name}: лента недоступна, {network_message(error)}.') from error
    if len(raw) > MAX_FEED_BYTES:
        raise RSSError(f'Лента {name} превысила допустимый размер.')
    try:
        feed = ElementTree.fromstring(raw)
        channel = feed.find('channel') if feed.tag == 'rss' else None
        if channel is None:
            raise ValueError('RSS channel missing')
    except (ElementTree.ParseError, LookupError, ValueError) as error:
        raise RSSError(f'{name} вернул ответ в неожиданном формате. Откройте площадку или повторите позже.') from error
    return channel


def published_at(value):
    try:
        try:
            date = datetime.fromisoformat(value)
        except ValueError:
            date = parsedate_to_datetime(value)
        return date.replace(tzinfo=date.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return ''
