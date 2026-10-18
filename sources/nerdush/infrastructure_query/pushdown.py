"""Compile an equivalent acquisition predicate from the existing Cypher AST.

Types alone never establish non-nullability. An unsupported operand falls back
for the entire predicate: dropping false rows before evaluating an unrelated
unknown operand can change diagnostic coverage. The original WHERE stays put.
"""
import re


def compile_predicate(predicate, alias, collection, capability, parameters):
    """Return private native headers, or no optimization without a proof."""
    contract = capability.get('predicate_pushdown', {})
    non_null = set(contract.get('non_nullable_fields', {}).get(collection, []))
    if contract.get('string_equality') != 'anchored_regex':
        return ()

    def constant(expr):
        return parameters.get(expr.value) if expr.op == 'parameter' else expr.value if expr.op == 'literal' else None

    def visit(expr):
        if expr is None or expr.op != 'binary':
            return None
        if expr.value in {'AND', 'OR'}:
            left, right = (visit(arg) for arg in expr.args)
            return (*left, *right, ('And' if expr.value == 'AND' else 'Or', '2')) if left and right else None
        if expr.value != '=':
            return None
        for field, value in (expr.args, expr.args[::-1]):
            if (field.op != 'property' or field.value not in non_null or field.args[0].op != 'variable'
                    or field.args[0].value != alias):
                continue
            value = constant(value)
            if not isinstance(value, str) or not value or any(ord(c)<32 for c in value):
                return None
            return (('Filter', f'{field.value} ~ ^{re.escape(value)}$'),)
        return None

    return tuple(visit(predicate) or ())
