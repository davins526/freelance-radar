"""Bound configuration used by the worker, sources and AI tools."""
import json
import os


def flag(name, default=False):
    return os.getenv(name, '1' if default else '0').strip().lower() in ('1', 'true', 'yes')


def number(name, default, low, high):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(low, min(high, value))


def selected(name):
    return tuple(dict.fromkeys(s.strip() for s in os.getenv(name, '').split(',') if s.strip()))


def cloud_allowed(lead):
    from .sources import telegram_lead
    return not lead['demo'] and not telegram_lead(lead) and lead['source'] in selected('RADAR_CLOUD_SOURCES')


def team_profile():
    """Only operator-entered competencies and verified cases, not scraped or generated claims."""
    try:
        data = json.loads(os.getenv('RADAR_TEAM_PROFILE', '{}'))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key in ('skills', 'verified_cases'):
        if isinstance(data.get(key), list):
            out[key] = [s.strip()[:350] for s in data[key][:20] if isinstance(s, str) and s.strip()]
    if isinstance(data.get('executor'), str):
        out['executor'] = data['executor'].strip()[:350]
    return out