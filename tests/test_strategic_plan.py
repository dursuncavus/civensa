"""CIV-232: synthetic inputs through the EK-1 editor and frozen Word export."""
from decimal import Decimal
from io import BytesIO

import pytest
from docx import Document
from fastapi import HTTPException
from openpyxl import Workbook

from app import strategic_plan as sp
from app.strategic_plan_import import best_matches, parse, pg_name
from test_activity_sections import section_client, login, ready_and_freeze, save


def document(rows):
    doc = Document()
    table = doc.add_table(rows=0, cols=4)
    for values in rows:
        for cell, value in zip(table.add_row().cells, values):
            cell.text = value
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def files(weight=.6, total=20):
    book = Workbook()
    sheet = book.active
    sheet.title = 'veriler'
    sheet.append(['ANA HİZMET ALANLARI', 'STRATEJİK HEDEF', 'STRATEJİK HEDEF KODU', 'SORUMLU MÜDÜRLÜK',
                  'PERFORMANS GÖSTERGESİ KODU', 'PERFORMANS \nGÖSTERLERİ', 'HESAPLAMA YÖNTEMİ', 'GÖST. BİRİMİ',
                  'HED. ETKİ (%)', '2027 HEDEF DEĞERİ', '2027 YILI GERÇEKLEŞEN TOPLAMI', 'Açıklama'])
    sheet.append(['Tema', 'Birinci hedef', 'SH10', 'TEST MÜDÜRLÜĞÜ', 'SH10/PG01', 'Doğrulanmış birim göstergesi',
                  'TOPLA', 'Adet', weight, 10, total, 'İlk açıklama'])
    sheet.append(['Tema', None, 'SH10', 'Test Müdürlüğü', 'SH10/PG02', 'Yalnız planda',
                  'TOPLA', 'Adet', .4, 20, 10, None])
    sheet.append(['Tema', 'İkinci hedef', 'SH24', 'Test Müdürlüğü', 'SH02/PG01', 'Memnuniyet oranı',
                  'TOPLA', 'Oran (%)', 1, 100, .8, None])
    sheet['K4'].number_format = '0%'
    sheet.append(['Tema', 'Üçüncü hedef', 'SH45', 'Test Müdürlüğü', 'SH01/PG01', 'Başvuru sayısı',
                  'TOPLA', 'Adet', 1, None, 0, None])
    sheet.append(['Tema', 'Son hedef', 'SH49', 'Test Müdürlüğü', 'SH01/PG01', 'Sıfır hedef',
                  'TOPLA', 'Adet', 1, 0, 0, None])
    stream = BytesIO()
    book.save(stream)
    aims = document([('S.A.2', 'İki', 'SA02.PBM/ SH010', ''), ('S.A.5', 'Beş', 'SA05.KM/ SH 24', ''),
                     ('S.A.7', 'Yedi', 'SA07.MM/ S345', ''), ('S.A.7', 'Yedi', 'SA07.MM/ SH49', '')])
    programs = document([('(1) Program', '(5) Alt', '(SH01/PG01.)Doğrulanmış birim göstergesi', 'Test Müdürlüğü'),
                         ('Başka', 'Alt', 'SH10/PG02.Yalnız planda', 'Diğer Müdürlüğü'),
                         ('Program', 'Alt', 'PG44.Memnuniyet oraanı', 'Test Müdürlüğü')])
    return {'excel': ('veriler.xlsx', stream.getvalue()), 'aims': ('amaç.docx', aims), 'programs': ('pg.docx', programs)}


def plan(**kwargs):
    return parse(2027, *(data for _, data in files(**kwargs).values()))


def test_workbook_grouping_percent_scale_empty_zero_and_weight_validation():
    goals = plan()['goals']
    assert [g['aim']['code'] for g in goals] == ['S.A.2', 'S.A.5', 'S.A.7', 'S.A.7']
    for goal in goals:
        for row in goal['indicators']:
            sp.bind(row, [])
        sp.calculate(goal)
    assert [g['performance'] for g in goals] == [80, 80, None, None]
    first, second = goals[0]['indicators']
    assert first['rate'] == 200 and first['contribution'] == 60 and first['status'] == 'Aşıldı'
    assert not second['programs'] and sp.OUTSIDE in sp.cells(second)[0]
    assert .85 <= goals[1]['indicators'][0]['programs'][0]['similarity'] < 1
    assert goals[2]['indicators'][0]['target'] is None
    assert goals[3]['indicators'][0]['target'] == 0
    with pytest.raises(HTTPException, match='SH10'):
        plan(weight=.4)
    with pytest.raises(HTTPException, match='Excel'):
        parse(2027, b'bad', b'', b'')


def test_verified_precedence_precision_and_conflicting_cards():
    row = plan()['goals'][0]['indicators'][0]
    item = dict(key=pg_name(row['name']), actual=3, actual_state='draft', subprogram='Alt',
                subprogram_goal='Kart hedefi', direction='lower')
    sp.bind(row, [item])
    assert row['source'] == sp.EXCEL and row['programs'][0]['goal'] == 'Kart hedefi'
    item['actual_state'] = 'verified'
    sp.bind(row, [item])
    assert row['source'] == sp.CIVENSA and row['actual'] == 3
    sp.bind(row, [item, dict(item, actual=4)])
    assert row['source'] == sp.EXCEL and row['warning']
    assert not best_matches('Yeni bina sayısı', [item])[0]
    goal = {'indicators': [dict(target=3, actual=1, weight=Decimal('.5'), direction='higher'),
                           dict(target=6, actual=1, weight=Decimal('.5'), direction='higher')]}
    sp.calculate(goal)
    assert goal['performance'] == 25


@pytest.mark.postgres
def test_upload_evaluate_freeze_and_retain_release(section_client, db, sample):
    client, docs, _, _ = section_client
    doc = docs['idare']
    token = login(client, sample['strategy'].email)
    url = f'/activity-sections/reports/{doc.id}'
    endpoint = url + '/strategic-plan'
    raw = files()
    data = {'expected_revision': doc.revision, 'csrf_token': token}
    assert client.post(endpoint, data=data, files=raw).status_code == 303
    assert client.post(endpoint, data=data, files=raw).status_code == 409
    page = client.get(url + '?code=III.B.3')
    assert page.status_code == 200 and 'text_SH24' in page.text and 'İlk açıklama' in page.text
    plan = client.get('/api' + url).json()['strategic_plan']
    assert plan['goals'][0]['performance'] == 80 and len(plan['sha256']) == 64
    values = {'text_'+goal['code']: 'Strateji görüşü' for goal in plan['goals']}
    assert client.post(endpoint, data={**values, 'action':'evaluate', 'expected_revision':doc.revision,
                                      'csrf_token':token}).status_code == 303
    assert save(client, token, doc, sp.CODE, 'ready', blocks=[]).status_code == 200
    ready_and_freeze(client, token, doc)
    release = client.get('/api' + url).json()
    goal = release['strategic_plan']['goals'][0]
    assert goal['indicators'][0]['source'] == sp.CIVENSA and goal['performance'] == 20
    assert goal['evaluation'] == 'Strateji görüşü'
    assert all(item['name'] != 'Yalnız planda' for item in release['core']['indicators'])
    assert client.post(endpoint, data=dict(data, expected_revision=doc.revision), files=raw).status_code == 409
    exported = client.get(url + '/export.docx?version=1').content
    tables = [t for t in Document(BytesIO(exported)).tables if t.cell(0, 0).text == 'AMAÇ']
    assert len(tables) == 4
    text = '\n'.join(c.text for t in tables for r in t.rows for c in r.cells)
    for label in ('SH10', 'SH24', 'SH45', 'SH49', 'Strateji görüşü', 'İlk açıklama', sp.OUTSIDE, sp.EXCEL, sp.CIVENSA):
        assert label in text
    assert 'Mevcut Durum' not in text
    assert client.get(url + '/export.pdf').content.startswith(b'%PDF')
    response = client.post('/api' + url + '/reopen', headers={'X-CSRF-Token':token},
                           json={'expected_revision':doc.revision, 'reason':'Yeni veri'})
    assert response.status_code == 200, response.text
    assert client.post(endpoint, data=dict(data, expected_revision=doc.revision), files=files(total=8)).status_code == 303
    assert client.get('/api' + url).json()['strategic_plan']['sha256'] != plan['sha256']
    assert client.get(url + '/export.docx?version=1').content == exported
    token = login(client, sample['user'].email)
    assert 'strategic_plan' not in client.get('/api' + url).json()
    assert client.post(endpoint, data=dict(data, csrf_token=token), files=raw).status_code == 403


def test_civ192_recognizes_master_annual_heading():
    from app.actual_import_service import header_matches, HEADERS
    assert header_matches('q4_total', '2026 YILI\nGERÇEKLEŞEN TOPLAMI', HEADERS['q4_total'])
    assert not header_matches('q4_total', '2026 YILI\nTOPLAMI', HEADERS['q4_total'])
