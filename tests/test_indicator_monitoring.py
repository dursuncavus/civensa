from decimal import Decimal

from app.indicator_monitoring import assessment, groups


def item(actual, target, direction='higher', state='verified'):
    return {'name': 'G', 'actual': actual, 'actual_state': state, 'direction': direction,
            'targets': [{'value': target, 'state': 'verified'}] if target is not None else []}


def test_status_bands_follow_the_ten_percent_rule():
    assert assessment(item('100', '100')) == (Decimal('100.00'), 'Ulaşıldı')
    assert assessment(item('109', '100')) == (Decimal('109.00'), 'Ulaşıldı')
    assert assessment(item('110', '100')) == (Decimal('110.00'), 'Aşıldı')
    assert assessment(item('50', '100')) == (Decimal('50.00'), 'Kısmen Ulaşıldı')
    assert assessment(item('0', '100')) == (Decimal('0.00'), 'Ulaşılmadı')


def test_lower_is_better_and_unjudgeable_rows():
    assert assessment(item('80', '100', 'lower')) == (Decimal('125.00'), 'Aşıldı')
    assert assessment(item('120', '100', 'lower'))[1] == 'Kısmen Ulaşıldı'
    assert assessment(item('0', '100', 'lower')) == (None, 'Ulaşıldı')
    assert assessment(item('5', '0')) == (None, 'Ulaşıldı')
    assert assessment(item('5', None)) == (None, '')
    assert assessment(item('5', '10', state='draft')) == (None, '')


def test_groups_keep_order_and_old_payloads():
    rows = [dict(item('1', '1'), program='P', subprogram='A', subprogram_goal='H'),
            dict(item('1', '1'), program='P', subprogram='B'),
            dict(item('1', '1'), program='P', subprogram='A'), item('1', '1')]
    result = groups(rows)
    assert [(g['program'], g['subprogram'], g['goal'], len(g['indicators'])) for g in result] == [
        ('P', 'A', 'H', 2), ('P', 'B', '', 1), ('', '', '', 1)]


def test_year_end_estimate_comes_from_the_strateji_workbook_actual():
    import json
    from types import SimpleNamespace
    from app.activity_sections_service import year_end_estimate
    from app.actual_import_service import WORKBOOK_SOURCE_TITLE
    workbook = SimpleNamespace(state='verified', value=Decimal('42'),
        evidence_json=json.dumps([{'title': WORKBOOK_SOURCE_TITLE, 'locator': 'veriler sayfası, 3. satır'}]))
    screen = SimpleNamespace(state='verified', value=Decimal('42'), evidence_json=json.dumps([{'title': 'Kayıt defteri'}]))
    assert year_end_estimate({}, workbook) == Decimal('42')
    assert year_end_estimate({}, screen) is None
    assert year_end_estimate({'year_end_estimate': '40'}, screen) == '40'
    assert year_end_estimate({}, None) is None
