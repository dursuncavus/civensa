"""Performans Göstergesi Gerçekleşmeleri İzleme Formu (Bakanlık FR kılavuzu, 23.12.2026).

Pure helpers over the report payload: no queries, so frozen copies render the
same way they were approved. Older payloads without program fields fall into
one unnamed group.
"""
from decimal import Decimal

from .sunum.recipes import indicator_comparison, number

ACHIEVED, PARTIAL, EXCEEDED, MISSED = 'Ulaşıldı', 'Kısmen Ulaşıldı', 'Aşıldı', 'Ulaşılmadı'
# Same ±10 % band as the directorate rehber's deviation rule.
EXCEED_FROM = Decimal('110')


def target_value(item):
    for target in item.get('targets', []):
        if target.get('state') == 'verified' and number(target.get('value')) is not None:
            return number(target.get('value'))
    return None


def actual_value(item):
    return number(item.get('actual')) if item.get('actual_state') == 'verified' else None


def assessment(item):
    """(rate %, status) for one indicator; (None, '') when it cannot be judged."""
    actual, target = actual_value(item), target_value(item)
    if actual is None or target is None:
        return None, ''
    direction = item.get('direction') or 'higher'
    met, ratio = indicator_comparison(actual, target, direction)
    if ratio is None:
        # Lower-is-better with a zero actual, or a zero target: only met/not met is known.
        return None, ACHIEVED if met else MISSED
    # Classify on the exact ratio; round only the displayed rate.
    ratio = Decimal(ratio)
    shown = ratio.quantize(Decimal('.01'))
    if ratio >= EXCEED_FROM:
        return shown, EXCEEDED
    if met:
        return shown, ACHIEVED
    return shown, PARTIAL if ratio > 0 else MISSED


def groups(indicators):
    """Indicators grouped by program / alt program in first-seen order."""
    result, index = [], {}
    for item in indicators:
        key = (item.get('program') or '', item.get('subprogram') or '')
        if key not in index:
            index[key] = {'program': key[0], 'subprogram': key[1],
                          'goal': item.get('subprogram_goal') or '', 'indicators': []}
            result.append(index[key])
        index[key]['indicators'].append(item)
    return result
