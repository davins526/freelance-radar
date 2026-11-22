"""Bound configuration used by the worker, sources and AI tools."""
import json
import os
from pathlib import Path


def flag(name, default=False):
    return os.getenv(name, '1' if default else '0').strip().lower() in ('1', 'true', 'yes')


def number(name, default, low, high):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(low, min(high, value))


def database_path(project_dir):
    """Resolve RADAR_DB_PATH against the project directory, never the current directory.

    A relative value such as ``data/leads.sqlite3`` used to follow the shell's working
    directory: starting the app from anywhere else silently created a second, empty
    database and the interface showed zero leads. The project directory is the only
    stable anchor because ``.env`` itself lives there.
    """
    raw = os.getenv('RADAR_DB_PATH', '').strip()
    path = Path(raw).expanduser() if raw else Path(project_dir) / 'data' / 'leads.sqlite3'
    if not path.is_absolute():
        path = Path(project_dir) / path
    return path


def selected(name):
    return tuple(dict.fromkeys(s.strip() for s in os.getenv(name, '').split(',') if s.strip()))


def per_run_caps():
    """Paid calls one scheduled run may spend: ``jev_cap`` plus ``deep_cap``."""
    return (number('RADAR_SCHEDULE_JEV_CAP', 20, 0, 100),
            number('RADAR_SCHEDULE_DEEP_CAP', 10, 0, 100))


def daily_model_limit():
    """``RADAR_DAILY_MODEL_CALLS``; the default follows the caps instead of being a guess.

    The ledger counts every paid call of the day while one run may spend
    ``jev_cap + deep_cap``. A default below one run (5 against 20 + 10) turned the rest of
    the day into «дневной лимит исчерпан» and, before ``deferred`` existed, into failed
    jobs (QA D1/D2). The default is two runs' worth, so a morning and an evening pass fit.
    """
    jev, deep = per_run_caps()
    default = max(1, 2 * (jev + deep))
    return number('RADAR_DAILY_MODEL_CALLS', default, 0, 1000)


def estimate_cost(usage):
    """Cost of one paid call: the provider's figure, else a rate-based estimate.

    Providers often answer without ``cost``. Storing 0 for that would claim the call was
    free (QA M3), so an unset rate pair means «нет данных» (``None``), not zero.
    """
    if not isinstance(usage, dict):
        return None
    cost = usage.get('cost')
    if type(cost) in (int, float) and cost >= 0:
        return round(float(cost), 6)
    prompt = usage.get('prompt_tokens', usage.get('input_tokens'))
    completion = usage.get('completion_tokens', usage.get('output_tokens'))
    if type(prompt) is not int and type(completion) is not int:
        return None

    def rate(name):
        try:
            value = float(os.getenv(name, '').strip() or 'nan')
        except ValueError:
            return None
        return value if value == value and value >= 0 else None

    input_rate = rate('RADAR_COST_INPUT_PER_1K')
    output_rate = rate('RADAR_COST_OUTPUT_PER_1K')
    if input_rate is None and output_rate is None:
        return None
    return round((prompt or 0) / 1000 * (input_rate or 0) + (completion or 0) / 1000 * (output_rate or 0), 6)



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