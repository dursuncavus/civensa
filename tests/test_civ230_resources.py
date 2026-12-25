"""Ministry resource layouts on drafts, new approvals, and pre-guide approvals."""
import pytest
from fastapi import HTTPException
from lxml import html

from app import activity_sections_service as sections
from ar_unit_workflow_helpers import approve_sources, approve_unit, ready_unit
from test_activity_sections import section_client, login, resource
from test_activity_sections_export import export

AGE = ['18-25', '26-30', '31-35', '36-40', '41-45', '46-50', '51-55', '56-60', '61 ve üzeri']
YEARS = ['0-5', '6-10', '11-15', '16-20', '21-25', '26 yıl ve üzeri']


@pytest.mark.parametrize('kind,row', [
    ('staffing', {'category': ' ', 'count': 1}),
    *[('staffing', {'category': 'Memur', 'vacant_count': value})
      for value in [-1, 0.5, True, '1', 2147483648]],
    ('age', {'category': '55-60'}), ('age', {'category': '46-50', 'count': 0.5}),
    ('service_years', {'category': '26+'}), ('service_years', {'category': '0-5', 'count': -1}),
    ('software', {'name': 'Test', 'purpose': '', 'category': 'Yeni'}),
    ('software', {'name': '', 'purpose': '', 'category': 'Diğer'}),
    ('employment', {'category': 'Memur x'}),
])
def test_invalid_resource(kind, row):
    with pytest.raises(HTTPException) as error:
        sections.normalize_rows(kind, [row])
    assert error.value.status_code == 422 and '1. satır' in error.value.detail


@pytest.mark.postgres
def test_options_and_turkish_staffing_form(section_client, sample):
    client, docs, _, _ = section_client
    token = login(client, sample['user'].email)
    doc = docs[f"birim:{sample['department'].id}"]
    url = f'/activity-sections/reports/{doc.id}'
    def options(code, kind):
        page = html.fromstring(client.get(f'{url}?code={code}').text)
        return page.xpath(f'//form[@action="{url}/resources/{kind}"]//select[@name="category_0"]/option/text()')[1:]
    assert options('I.C.4', 'age') == AGE
    assert options('I.C.4', 'service_years') == YEARS
    assert options('I.C.4', 'employment') == sections.EMPLOYMENT
    assert options('I.C.3', 'software') == sections.CATEGORY_OPTIONS['software']
    for code, kind in [('I.C.4', 'education'), ('I.C.1', 'vehicles')]:
        page = html.fromstring(client.get(f'{url}?code={code}').text)
        assert page.xpath(f'//input[@name="category_0" and @list="categories-{kind}"]')
        assert page.xpath(f'//datalist[@id="categories-{kind}"]/option/@value') == sections.CATEGORY_SUGGESTIONS[kind]
    response = client.post(url + '/resources/staffing', data=dict(csrf_token=token, expected_revision=doc.revision,
        include_0='on', category_0='4/B Sözleşmeli', count_0='0', vacant_count_0='1.200'))
    assert response.status_code == 303
    page = html.fromstring(client.get(url + '?code=I.C.4').text)
    assert page.xpath('//input[@name="vacant_count_0"]/@value') == ['1.200']
    table = client.get('/api' + url).json()['resources']['staffing']
    assert table['rows'][0]['vacant_count'] == 1200 and table['rows'][0]['count'] == 0


def grid(word, first):
    table, = [t for t in word.tables if t.cell(0, 0).text == first]
    return [[cell.text for cell in row.cells] for row in table.rows]


@pytest.mark.postgres
def test_approved_directorates_and_idare_word(section_client, db, sample):
    client, docs, other, _ = section_client
    token = login(client, sample['strategy'].email)
    unit = docs[f"birim:{sample['department'].id}"]
    second = docs[f'birim:{other.id}']
    for kind, rows in {
        'staffing': [dict(category='Memur', count=2, vacant_count=0), dict(category='İşçi', count=1, vacant_count=2)],
        'age': [dict(category='56-60', count=1), dict(category='46-50', count=2)],
        'service_years': [dict(category='26 yıl ve üzeri', count=2), dict(category='0-5', count=1)],
        'employment': [dict(category='memur — Teknik Hizmetler', count=2), dict(category='4/B sözleşmeli', count=1)],
        'education': [dict(category='Eski okul', count=2), dict(category='Lisans', count=1)],
        'gender': [dict(category='Kadın', count=2), dict(category='Erkek', count=1)],
        'vehicles': [dict(category='Binek', ownership='mülk', count=2), dict(category='Binek', ownership='kira', count=1),
                     dict(category='Yük taşıyıcıları', ownership='kira', count=0)],
        'hardware': [dict(category='Bilgisayar', count=5)],
        'software': [dict(category='Mobil Uygulamalar', name='A', purpose='Kent'),
                     dict(name='B', purpose='Eski'), dict(category='Mobil Uygulamalar', name='C', purpose='Kent')],
    }.items():
        assert resource(client, token, unit, kind, rows).status_code == 200
    for kind, row in [('staffing', dict(category='Memur', count=1, vacant_count=1)),
                      ('age', dict(category='46-50', count=1)),
                      ('vehicles', dict(category='Binek', ownership='mülk', count=3))]:
        assert resource(client, token, second, kind, [row]).status_code == 200
    approve_sources(db, docs['idare'])
    _, word = export(client, unit)
    assert grid(word, 'Yaş Grubu')[1:] == [['46-50', '2', '66,67'], ['56-60', '1', '33,33'], ['Toplam', '3', '100']]
    _, word = export(client, docs['idare'])
    titles = [p.text for p in word.paragraphs]
    for title in ['Dolu ve Boş Kadro Dağılımı', 'Belediye Personelinin Yaş Durumuna Göre Dağılımı',
                  'Belediye Personelinin Hizmet Yılına Göre Dağılımı', 'Taşıt Durumu', 'Kurum Donanım Envanteri',
                  'Mobil Uygulamalar', 'Grup belirtilmedi']:
        assert titles.count(title) == 1
    assert grid(word, 'Kadro Türü') == [['Kadro Türü', 'Dolu', 'Boş', 'Toplam'],
        ['Memur', '3', '1', '4'], ['İşçi', '1', '2', '3'], ['Toplam', '4', '3', '7']]
    assert grid(word, 'Yaş Grubu') == [['Yaş Grubu', 'Sayı', 'Oran (%)'], ['46-50', '3', '75'],
                                     ['56-60', '1', '25'], ['Toplam', '4', '100']]
    for label in ['İstihdam türü', 'Öğrenim düzeyi', 'Cinsiyet', 'Yıl Aralığı']:
        rows = grid(word, label)
        assert rows[0] == [label, 'Personel Sayısı' if label == 'Yıl Aralığı' else 'Kişi sayısı', 'Oran (%)']
        assert rows[-1] == ['Toplam', '3', '100']
        assert sorted(row[-1] for row in rows[1:-1]) == ['33,33', '66,67']
    assert grid(word, 'TÜRÜ') == [['TÜRÜ', 'SAHİP OLUNAN TAŞIT SAYISI', 'KİRALIK ARAÇ SAYISI'],
        ['Binek', '5', '1'], ['Yük taşıyıcıları', '—', '0'], ['Toplam', '5', '1']]
    apps = [[row.cells[1].text for row in t.rows[1:]] for t in word.tables
            if [c.text for c in t.rows[0].cells] == ['Müdürlük', 'Adı', 'Kullanım amacı']]
    assert apps == [['A', 'C'], ['B']]


@pytest.mark.postgres
def test_incomplete_and_zero_counts(section_client, sample):
    client, docs, _, _ = section_client
    unit = docs[f"birim:{sample['department'].id}"]
    token = login(client, sample['user'].email)
    for kind, rows in [('age', [dict(category='18-25', count=0)]),
                       ('gender', [dict(category='Kadın', count=None), dict(category='Erkek', count=4)]),
                       ('staffing', [dict(category='Memur', count=0, vacant_count=None)])]:
        assert resource(client, token, unit, kind, rows).status_code == 200
    _, word = export(client, unit)
    assert grid(word, 'Yaş Grubu')[-1] == ['Toplam', '0', '—']
    assert grid(word, 'Cinsiyet')[1:] == [['Kadın', '—', '—'], ['Erkek', '4', '—'], ['Toplam', '4', '—']]
    assert grid(word, 'Kadro Türü')[-1] == ['Toplam', '0', '—', '—']


@pytest.mark.postgres
def test_pre_guide_approval_stays_unchanged_and_can_roll_up(section_client, db, sample, monkeypatch):
    client, docs, _, _ = section_client
    unit = docs[f"birim:{sample['department'].id}"]
    user = sample['user']
    sections.save_resources(db, user, unit.id, 'employment', [dict(category='memur', count=4)], unit.revision)
    sections.save_resources(db, user, unit.id, 'vehicles', [dict(category='Binek', ownership='kira', count=1)], unit.revision)
    ready_unit(db, unit, user)
    current_data = sections.report_data
    def legacy_data(*args, **kwargs):
        data = current_data(*args, **kwargs)
        for kind in ('age', 'service_years', 'staffing'):
            del data['resources'][kind], data['_typeset']['resources'][kind]
        for table in data['resources'].values():
            table.pop('layout', None)
            table.pop('category_order', None)
        data['resources']['hardware']['title'] = 'Donanım'
        data['resources']['software']['columns'] = [('name','Adı'), ('purpose','Kullanım amacı')]
        return data
    with monkeypatch.context() as patch:
        patch.setattr(sections, 'report_data', legacy_data)
        approval = approve_unit(db, unit, user)
    original = approval.payload_json
    login(client, sample['strategy'].email)
    with monkeypatch.context() as patch:
        patch.setattr(sections, 'resources', lambda *_: pytest.fail('read mutable resources'))
        assert client.get(f'/activity-sections/reports/{unit.id}?code=I.C.4').status_code == 200
        _, word = export(client, unit)
        assert grid(word, 'İstihdam türü') == [['İstihdam türü', 'Kişi sayısı'], ['memur', '4']]
        assert 'Taşıt Durumu' not in [p.text for p in word.paragraphs]
    data = sections.report_data(db, sample['strategy'], docs['idare'].id, include_typeset=True)
    assert data['resources']['employment']['totals']['count']['value'] == 4
    assert not data['resources']['age']['rows'] and not data['_typeset']['resources']['age']
    assert original == approval.payload_json
