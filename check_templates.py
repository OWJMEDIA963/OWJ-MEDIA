from pathlib import Path
from jinja2 import Environment, FileSystemLoader
ROOT = Path(__file__).parent
env = Environment(loader=FileSystemLoader(str(ROOT)))
env.filters['money'] = lambda value: value
errors = []
for path in sorted(ROOT.glob('page_*.html')) + sorted(ROOT.glob('partial_*.html')):
    try:
        env.get_template(path.name)
        print(f'OK  {path.name}')
    except Exception as exc:
        errors.append((path.name, exc))
        print(f'FAIL {path.name}: {exc}')
if errors:
    raise SystemExit(1)
print(f'\nAll {len(list(ROOT.glob("page_*.html")))} page templates passed validation.')
