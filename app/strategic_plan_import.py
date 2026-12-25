"""CIV-232. Read the three Strateji sources without changing PP or actuals."""
import hashlib
import re
from decimal import Decimal
from difflib import SequenceMatcher
from io import BytesIO
from zipfile import ZipFile

from docx import Document
from fastapi import HTTPException
from openpyxl import load_workbook

from .actual_import_service import HEADERS, MAX_FILE, fail, indicator_name, normalized, numeric

CONFIRMED = {'SH10': 'S.A.2', 'SH24': 'S.A.5', 'SH45': 'S.A.7'}
# Directorate names in the 2026 Word tables, before renames and consolidations.
ALIASES = {
    'afet işleri': 'afet işleri ve risk yönetimi',
    'emlak ve istimlak': 'emlak istimlak',
    'kültür işleri': 'kültür sanat ve sosyal işler',
    'etüt ve proje': 'etüd proje',
    'plan ve proje': 'harita ve planlama',
    'gençlik ve spor hizmetleri': 'gençlik ve spor işleri',
    'sosyal destek hizmetleri': 'sosyal hizmetler',
    'teftiş kurulu': 'rehberlik ve teftiş kurulu',
    'destek hizmetleri': 'destek hizmetler',
    'basin ve yayin': 'basin yayin ve halkla ilişkiler',
    'halkla ilişkiler': 'basin yayin ve halkla ilişkiler',
    'koordinasyon işleri': 'basin yayin ve halkla ilişkiler',
}


def department(value):
    name = normalized(value).removesuffix(' müdürlüğü')
    return ALIASES.get(name, name)


def pg_name(value):
    return indicator_name(str(value).lstrip(' ('))


def similarity(left, right):
    if left == right:
        return 1
    score = SequenceMatcher(None, left, right, autojunk=False).ratio()
    # Long names often differ in a trailing qualification. Give a common
    # prefix a limited bonus only for already close candidates.
    if score >= .8 and len(left) >= 10 and left[:10] == right[:10]:
        score += .2 * (1 - score)
    return score


def best_matches(name, pool):
    key = pg_name(name)
    exact = [item for item in pool if item['key'] == key]
    if exact:
        return exact, 1
    ranked = [(similarity(key, item['key']), item) for item in pool]
    best = max((score for score, _ in ranked), default=0)
    return [item for score, item in ranked if score == best and score >= .85], best


def read_source(data, label, reader):
    if not data or len(data) > MAX_FILE:
        fail(f'{label} eksik veya çok büyük. En fazla {MAX_FILE // 1048576} MB boyutunda dosya seçin.')
    try:
        with ZipFile(BytesIO(data)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 50 * 1024 * 1024:
                fail(f'{label} açıldığında 50 MB sınırını aşıyor. Daha küçük bir dosya seçin.')
        return reader(BytesIO(data))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, f'{label} okunamadı. Dosya biçimini ve tablo başlıklarını kontrol edin.') from exc


def word_rows(stream):
    for table in Document(stream).tables:
        for row in table.rows:
            cells = [' '.join(cell.text.split()) for cell in row.cells]
            if len(cells) == 4:
                yield cells


def read_aims(stream):
    links, titles = dict(CONFIRMED), {}
    for code, title, target, _ in word_rows(stream):
        if not re.fullmatch(r'S\.A\.\d+', code) or not title:
            continue
        if titles.setdefault(code, title) != title:
            fail(f'{code} için farklı amaç metinleri bulundu. Amaç ve Hedefler belgesini düzeltin.')
        match = re.search(r'\bSH\s*0*(\d{1,2})$', target)
        if match:
            key = f'SH{int(match[1]):02d}'
            if links.setdefault(key, code) != code:
                fail(f'{key} birden fazla amaca bağlı. Amaç ve Hedefler belgesini düzeltin.')
    return {key: {'code': code, 'title': titles[code]} for key, code in links.items() if code in titles}


def read_programs(stream):
    directory = {}
    for program, subprogram, name, unit in word_rows(stream):
        if normalized(name) == 'performans göstergeleri' or not all((program, subprogram, name, unit)):
            continue
        directory.setdefault(department(unit), []).append(
            dict(program=program, subprogram=subprogram, name=name, key=pg_name(name)))
    if not directory:
        fail('Program tablosu bulunamadı. Sorumlu Birimler belgesindeki dört sütunu kontrol edin.')
    return directory


def headers(year):
    return {
        'theme': ('Ana Hizmet Alanları', 'Ana Hizmet Alanı'), 'title': ('Stratejik Hedef',),
        'code': ('Stratejik Hedef Kodu', 'SH Kodu'), 'department': HEADERS['department'],
        'pg': ('Performans Göstergesi Kodu', 'PG Kodu'),
        'name': (*HEADERS['name'], 'Performans Göstergeleri'),
        'method': HEADERS['method'], 'unit': HEADERS['unit'],
        'weight': ('Hed. Etki (%)', 'Hedefe Etkisi (%)', 'Hedef etkisi'),
        'target': (f'{year} Hedef Değeri', f'{year} Hedef'),
        'total': (f'{year} Yılı Gerçekleşen Toplamı', f'{year} Yılı 4. Çeyrek Gerçekleşen Toplamı',
                  'Gerçekleşen Toplamı', 'Q4 Gerçekleşen Toplamı'),
        'explanation': HEADERS['explanation'],
    }


def source_value(value):
    # Preserve raw columns for audit, including prior years and quarters.
    if isinstance(value, float):
        return numeric(value)
    return value if value is None or isinstance(value, (str, int)) else str(value)


def workbook(stream, year):
    book = load_workbook(stream, data_only=True, read_only=True, keep_links=False)
    try:
        if 'veriler' not in book.sheetnames:
            fail('veriler sayfası bulunamadı. Ana Excel dosyasını seçin.')
        sheet = book['veriler']
        if (sheet.max_row or 0) > 5001 or (sheet.max_column or 0) > 100:
            fail('veriler sayfası çok büyük. En fazla 5.000 satır ve 100 sütun yükleyin.')
        rows = sheet.iter_rows()
        first = [source_value(cell.value) for cell in next(rows, ())]
        columns = {}
        for key, labels in headers(year).items():
            names = {normalized(label) for label in labels}
            matches = [i for i, cell in enumerate(first) if normalized(cell) in names]
            if not matches and key == 'explanation':
                continue
            if len(matches) != 1:
                fail(f'veriler sayfasında {labels[0]} başlığı eksik veya yinelenmiş. Başlığı düzeltin.')
            columns[key] = matches[0]
        result, seen = {}, set()
        for line, row in enumerate(rows, 2):
            if line > 5001 or len(row) > 100:
                fail('veriler sayfasını 5.000 satır ve 100 sütunla sınırlayın.')
            values = [c.value for c in row]
            data = {key: values[i] if i < len(values) else None for key, i in columns.items()}
            if all(v is None for v in data.values()):
                continue
            for key in ('theme', 'code', 'title', 'pg', 'name', 'department', 'method', 'unit', 'explanation'):
                data[key] = str(data.get(key) or '').strip()
            code = data.pop('code')
            if not re.fullmatch(r'SH\d{2}', code) or not all((data['pg'], pg_name(data['name']), data['department'])):
                fail(f'veriler {line}. satırda hedef kodu, PG kodu, gösterge adı veya müdürlük eksik. Satırı düzeltin.')
            identity = (code, normalized(data['pg']))
            if identity in seen:
                fail(f'{code} için {data["pg"]} yinelenmiş. veriler {line}. satırı kontrol edin.')
            seen.add(identity)
            goal = result.setdefault(code, dict(code=code, indicators=[]))
            for key in ('theme', 'title'):
                value = data.pop(key)
                if value and goal.setdefault(key, value) != value:
                    fail(f'{code} için farklı tema veya hedef metni var. veriler {line}. satırı kontrol edin.')
            for key in ('weight', 'target', 'total'):
                value = data[key]
                if value is None and key != 'weight':
                    continue
                number = numeric(value)
                if number is None or abs(number) >= Decimal('1e20') or (key == 'weight' and not 0 <= number <= 1):
                    fail(f'veriler {line}. satırda {first[columns[key]]} geçersiz. Sayı ve yüzde biçimini kontrol edin.')
                # Excel may mix percentage-formatted fractions and literal percentage points.
                data[key] = number * (100 if key != 'weight' and '%' in row[columns[key]].number_format else 1)
            data.update(line=line, cells=[source_value(v) for v in values])
            goal['indicators'].append(data)
        if not result:
            fail('veriler sayfası boş. Gösterge satırlarını ekleyin.')
        for code, goal in result.items():
            if not goal.get('theme') or not goal.get('title'):
                fail(f'{code} için tema veya hedef metni eksik. veriler sayfasını tamamlayın.')
            if abs(sum(i['weight'] for i in goal['indicators']) - 1) > Decimal('0.00000001'):
                fail(f'{code} için hedefe etki toplamı %100 olmalı. Excel yüzdelerini düzeltin.')
        return first, list(result.values())
    finally:
        book.close()


def parse(year, excel, aims, programs):
    first, goals = read_source(excel, 'Performans Excel dosyası', lambda stream: workbook(stream, year))
    mapping = read_source(aims, 'Amaç ve Hedefler belgesi', read_aims)
    directory = read_source(programs, 'Sorumlu Birimler belgesi', read_programs)
    if not any(department(r['department']) in directory for g in goals for r in g['indicators']):
        fail('Sorumlu Birimler belgesinde Excel ile ortak müdürlük yok. Belgeyi ve yılı kontrol edin.')
    for goal in goals:
        code = goal['code']
        if code not in mapping:
            fail(f'{code} için amaç bulunamadı. Amaç ve Hedefler belgesinde kod ve metni kontrol edin.')
        goal['aim'] = mapping[code]
        for row in goal['indicators']:
            matches, score = best_matches(row['name'], directory.get(department(row['department']), []))
            row['programs'] = [dict(program=m['program'], subprogram=m['subprogram'],
                                    name=m['name'], similarity=round(score, 5)) for m in matches]
    files = {'excel': excel, 'aims': aims, 'programs': programs}
    return dict(year=year, headers=first, goals=sorted(goals, key=lambda g: g['code']),
                hashes={k: hashlib.sha256(v).hexdigest() for k, v in files.items()})
