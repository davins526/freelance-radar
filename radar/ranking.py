"""Transparent commercial ranking: separate dimensions, deterministic weights.

Financial metrics are calculated in Python from the dossier and the publication;
the language model never supplies profitability figures. Unknown values stay
unknown and never contribute a zero to a dimension.
"""
from .dossier import commercial
from .settings import number

VERSION = 'ranking/1'
DIMENSIONS = ('TECHNICAL_FIT', 'COMMERCIAL_VALUE', 'URGENCY', 'INFORMATION_RELIABILITY')
DEFAULT_WEIGHTS = {'TECHNICAL_FIT': 40, 'COMMERCIAL_VALUE': 30, 'URGENCY': 10, 'INFORMATION_RELIABILITY': 20}
# Configurations that the team treats as the highest priority.
HOUSING = ('1C:ЖКХ',)


def weight(name):
    return number('RADAR_PRIORITY_WEIGHT_' + name, DEFAULT_WEIGHTS[name], 0, 100)


def technical_fit(lead, classification, deep):
    """Relevance of the requested work to the team specialization, 0..100."""
    parts = []
    work = (classification or {}).get('work_types') or {}
    if classification and classification.get('relevance') is not None:
        parts.append((.45, float(classification['relevance'])))
    if work:
        project = max(work.get('PROJECT_DEVELOPMENT', 0), work.get('CUSTOMIZATION', 0),
                      work.get('INTEGRATION', 0), work.get('CONFIGURATION', 0))
        consultation = work.get('CONSULTATION', 0)
        parts.append((.35, 100 * max(project, .6 * consultation)))
    configuration = (deep or {}).get('configuration')
    if configuration in HOUSING:
        parts.append((.20, 100))
    elif configuration and configuration not in ('UNKNOWN', 'NON_1C'):
        parts.append((.20, 70))
    elif configuration == 'NON_1C':
        parts.append((.20, 0))
    complexity = {'low': 100, 'medium': 65, 'high': 30}.get((deep or {}).get('complexity'))
    if complexity is not None:
        parts.append((.15, complexity))
    total = sum(w for w, _ in parts)
    return round(sum(w * v for w, v in parts) / total) if total else None


def commercial_value(lead, metrics, deep):
    """Value of the opportunity, using only source-backed or derived figures."""
    budget = metrics.get('budget') or {}
    profit = metrics.get('profit_rub')
    if budget.get('min') is None and not profit:
        # An unknown budget is unknown, never zero and never guessed.
        return None
    parts = []
    if budget.get('min') is not None and budget.get('max') is not None:
        parts.append((.40, 100 if budget['min'] >= 30000 else 70 if budget['min'] >= 12000 else 40))
    if profit and budget.get('max'):
        margin = max(0.0, min(1.0, profit[0] / budget['max']))
        parts.append((.30, 100 * margin))
    scale = {'low': 40, 'medium': 70, 'high': 100}
    if deep.get('repeatability') in scale:
        parts.append((.15, scale[deep['repeatability']]))
    if deep.get('product_potential') in scale:
        parts.append((.15, scale[deep['product_potential']]))
    total = sum(w for w, _ in parts)
    return round(sum(w * v for w, v in parts) / total) if total else None


def information_reliability(lead, classification, metrics, validation):
    """How much of the picture is confirmed rather than assumed."""
    parts = []
    if classification and classification.get('confidence') is not None:
        parts.append((.35, 100 * float(classification['confidence'])))
    if metrics.get('coverage') is not None:
        parts.append((.35, float(metrics['coverage'])))
    separation = (validation or {}).get('separation') or {}
    if separation:
        unknown = separation.get('unknown', 0)
        parts.append((.20, max(0, 100 - 15 * unknown)))
    if (validation or {}).get('complete'):
        parts.append((.10, 100))
    total = sum(w for w, _ in parts)
    return round(sum(w * v for w, v in parts) / total) if total else None


def urgency(metrics, deep):
    """Deadline-driven urgency; a missing deadline is unknown, not zero."""
    if metrics.get('urgency') is not None:
        return round(float(metrics['urgency']))
    return {'high': 85, 'medium': 55, 'low': 25}.get((deep or {}).get('urgency'))


def priorities(lead, *, classification=None, validation=None, now=None):
    """Return the separate dimensions plus a weighted overall priority."""
    deep = lead.get('dossier') or {}
    metrics = commercial(lead, now=now) if deep else {}
    values = {'TECHNICAL_FIT': technical_fit(lead, classification, deep),
              'COMMERCIAL_VALUE': commercial_value(lead, metrics, deep),
              'URGENCY': urgency(metrics, deep),
              'INFORMATION_RELIABILITY': information_reliability(lead, classification, metrics, validation)}
    dimensions = {name: {'value': value, 'weight': weight(name)} for name, value in values.items()}
    if (lead.get('manual_route') or lead.get('route')) == 'REJECT':
        return {'version': VERSION, 'overall': 0, 'rejected': True, 'dimensions': dimensions,
                'attractiveness': metrics.get('attractiveness'), 'confidence': metrics.get('confidence')}
    available = [(item['weight'], item['value']) for item in dimensions.values()
                 if item['value'] is not None and item['weight']]
    total = sum(w for w, _ in available)
    overall = round(sum(w * v for w, v in available) / total) if total else None
    if values['TECHNICAL_FIT'] is not None and values['TECHNICAL_FIT'] < 25 and overall is not None:
        # A technically irrelevant publication cannot become a high priority.
        overall = min(overall, 40)
    return {'version': VERSION, 'overall': overall, 'rejected': False, 'dimensions': dimensions,
            'attractiveness': metrics.get('attractiveness'), 'confidence': metrics.get('confidence')}
