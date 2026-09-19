"""Validate Stage-0 golden traceability; the full test suite runs these tests in CI."""

import ast
import json
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    value = json.loads((root / 'docs/v2/parity-matrix.json').read_text())
    if value['schema_id'] != 'nerdush.parity-matrix/v1':
        raise ValueError('unsupported_parity_matrix')
    rows = value['scenarios']
    if [r['id'] for r in rows] != ['G' + str(n).zfill(2) for n in range(1,36)]:
        raise ValueError('golden_scenarios_missing_or_duplicated')
    extensions = value.get('extensions',[])
    if [r['id'] for r in extensions] != ['R'+str(n).zfill(2) for n in range(1,9)]:
        raise ValueError('replacement_areas_missing_or_duplicated')
    available = set()
    for path in (root / 'tests').rglob('test_*.py'):
        module = '.'.join(path.relative_to(root).with_suffix('').parts)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef):
                available.update(module + '.' + node.name + '.' + f.name for f in node.body
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith('test_'))
    referenced = set()
    for row in (*rows,*extensions):
        if not row['test_ids'] or not set(row['test_ids']) <= available:
            raise ValueError('golden_test_reference_missing: ' + row['id'])
        referenced.update(row['test_ids'])
    if not (root / value['real_language_gate']).is_file():
        raise ValueError('mandatory_real_language_gate_missing')
    print(f'Golden traceability: {len(rows)} scenarios + {len(extensions)} replacement areas, {len(referenced)} existing test methods; run the full suite and real Stanza gate.')


if __name__ == '__main__':
    main()
