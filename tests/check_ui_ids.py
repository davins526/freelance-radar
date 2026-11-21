"""Static check: every $('id') used by app.js must exist in index.html or be created dynamically."""
import re
from pathlib import Path

root = Path(__file__).resolve().parents[1]
html = (root / 'static' / 'index.html').read_text(encoding='utf-8')
js = (root / 'static' / 'app.js').read_text(encoding='utf-8')
ids = set(re.findall(r'id="([^"]+)"', html))
used = {a or b for a, b in re.findall(r"\$\(\s*'([^']+)'\s*\)|\$\(\s*\"([^\"]+)\"\s*\)", js)}
dynamic = set(re.findall(r"id=\\?\"([a-z0-9-]+)\\?\"", js))
missing = sorted(used - ids - dynamic)
print('html_ids', len(ids), 'js_used', len(used), 'missing', missing)