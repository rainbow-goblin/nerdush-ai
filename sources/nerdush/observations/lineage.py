"""Resolve cell evidence across nested projections and compiled operands."""
from __future__ import annotations

import ast


def expression_paths(text):
    """Support retained legacy expressions whose compiled dependencies are absent."""
    operation, separator, operand = text.partition(" ")
    if separator and operation in {"count", "count_distinct", "sum", "min", "max", "avg", "std", "suminv", "avginv"}:
        text = operand
    try:
        syntax = ast.parse(text, mode="eval").body
    except (SyntaxError, ValueError):
        return ()
    paths = set()

    def visit(node):
        """Preserve complete field paths and skip callable names and string literals."""
        if isinstance(node, (ast.Name, ast.Attribute)):
            parts = []
            while isinstance(node, ast.Attribute):
                parts.append(node.attr)
                node = node.value
            if isinstance(node, ast.Name):
                paths.add(".".join([node.id, *reversed(parts)]))
        elif isinstance(node, ast.Call):
            for argument in node.args:
                visit(argument)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child)

    visit(syntax)
    return tuple(sorted(paths))


def cell_evidence(contract, row_index, path):
    """Inherit the nearest projected container, or gather its known descendants."""
    override = contract.get("row_overrides", {}).get(str(row_index), {})
    cells = override.get("cells", {})
    current = path
    while current:
        references = cells.get(current, {}).get("evidence_ids")
        if references:
            return list(references)
        current = current.rpartition(".")[0]
    references = [reference for name, cell in cells.items() if not path or name.startswith(path + ".")
                  for reference in cell.get("evidence_ids", [])]
    return list(dict.fromkeys(references))


def inherited_evidence(contract, row_index, path):
    """Resolve explicit cells before compact row and result defaults."""
    references = cell_evidence(contract, row_index, path)
    if references:
        return references
    return list(contract.get("row_overrides", {}).get(str(row_index), {}).get(
        "evidence_ids", contract.get("default_evidence_ids", [])))


def row_evidence(contract, row_index, row=None, *, prefix=''):
    """Account for every returned column, including its inherited row default."""
    if row:
        return list(dict.fromkeys(reference for key in row
                    for reference in inherited_evidence(contract, row_index, prefix + key)))
    override = contract.get('row_overrides', {}).get(str(row_index), {})
    return list(dict.fromkeys([
        *override.get('evidence_ids', contract.get('default_evidence_ids', [])),
        *inherited_evidence(contract, row_index, ''),
    ]))


def selected_evidence(contract, row_count, *, rows=None):
    """Assess selected values, not their unobserved collector parent records."""
    references = {reference for index in range(row_count)
                  for reference in row_evidence(contract, index, rows[index] if rows is not None else None)}
    references.update(contract.get("selection", {}).get("evidence_ids", []))
    references.update(key for key, value in contract.get("groups", {}).items()
                      if value.get("availability") == "source_failed")
    if not row_count and not contract.get('selection', {}).get('evidence_ids'):
        references.update(contract.get("default_evidence_ids", []))
    return references
