"""III.B.3 uses immutable source events and the idare report's approved unit facts."""
import json
import re
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from . import activity_sections_service as sections
from .activity_contract_service import digest
from .actual_import_service import normalized
from .indicator_monitoring import actual_value, assessment
from .models import ARContentEvent, Department, Program, ReportingPeriod, SubProgram
from .numbers import format_number
from .strategic_plan_import import best_matches, department, parse, pg_name
from .sunum.recipes import indicator_comparison

CODE = 'III.B.3'
OUTSIDE = 'Program bütçede yer almıyor'
EXCEL = "Strateji Excel'i"
CIVENSA = 'Civensa'
CENT = Decimal('.01')


def latest(db, doc, action):
    return db.scalar(select(ARContentEvent).where(ARContentEvent.document_id == doc.id,
        ARContentEvent.section_code == CODE, ARContentEvent.action == action)
        .order_by(ARContentEvent.id.desc()).limit(1))


def snapshot(db, doc):
    record = latest(db, doc, 'sp_import')
    if not record:
        return None
    envelope = json.loads(record.after_json, parse_float=Decimal)
    source = envelope['source']
    if digest(sections.numeric_canonical(source)) != envelope['sha256']:
        sections.fail('III.B.3 kaynak verisi doğrulanamadı. Sistem sorumlusuyla iletişime geçin.', 409)
    return dict(source, sha256=envelope['sha256'], id=record.id)


def document(db, user, document_id):
    doc = sections.document(db, user, document_id)
    if doc.department_id or user.role != 'strategy':
        sections.fail('Bu işlem için Strateji hesabıyla idare raporunu açın.', 403)
    unit = db.get(Department, user.department_id) if user.department_id else None
    if user.department_id and (not unit or unit.organization_id != doc.organization_id):
        sections.fail('Farklı kurumun stratejik planı değiştirilemez. Kendi kurumunuzun raporunu açın.', 403)
    return doc


def editable(db, user, doc, expected_revision):
    definition, content = sections.section_pair(db, doc, CODE)
    sections.writable(db, user, doc, expected_revision, definition)
    return doc, content


def touch(doc, content, user):
    doc.revision += 1
    content.edited_by = user.id
    content.edited_at = datetime.now(UTC)


def upload(db, user, document_id, expected_revision, excel, aims, programs):
    doc = document(db, user, document_id)
    year = db.get(ReportingPeriod, doc.period_id).year
    if not 2025 <= year <= 2029:
        sections.fail('Bu plan 2025–2029 dönemine aittir. İlgili yılın idare raporunu açın.')
    source = parse(year, excel, aims, programs)
    # Parse before taking the organization-wide freeze lock. Recheck revision under lock.
    doc, content = editable(db, user, doc, expected_revision)
    # Pin the period's alt program text, also for rows with no actual yet.
    subgoals = {}
    for program, subprogram, goal in db.execute(select(Program.name, SubProgram.name, SubProgram.goal)
            .join(SubProgram, SubProgram.program_id == Program.id)
            .where(Program.period_id == doc.period_id, SubProgram.period_id == doc.period_id)):
        if goal:
            subgoals.setdefault((program_key(program), program_key(subprogram)), set()).add(goal)
    for goal in source['goals']:
        for row in goal['indicators']:
            for link in row['programs']:
                key = program_key(link['program']), program_key(link['subprogram'])
                choices = subgoals.get(key, set())
                link['goal'] = next(iter(choices)) if len(choices) == 1 else ''
    previous = latest(db, doc, 'sp_import')
    sections.event(db, user, doc, CODE, 'sp_import', {'previous_id': previous.id if previous else None},
                   {'source': source, 'sha256': digest(sections.numeric_canonical(source))})
    content.status, content.reason = 'draft', ''
    touch(doc, content, user)
    db.flush()


def evaluations(db, doc, plan):
    record = latest(db, doc, 'sp_evaluate')
    if record and record.id > plan['id']:
        return json.loads(record.after_json)['texts']
    return {}


def evaluate(db, user, document_id, expected_revision, texts):
    doc, content = editable(db, user, document(db, user, document_id), expected_revision)
    plan = snapshot(db, doc)
    if not plan or set(texts) != {goal['code'] for goal in plan['goals']}:
        sections.fail('Hedef listesi değişti. III.B.3 sayfasını yenileyip her hedefi kontrol edin.', 409)
    for key, text in texts.items():
        if len(text) > 10000 or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', text):
            sections.fail(f'{key} değerlendirmesini kontrol edin. Geçerli metinle en fazla 10.000 karakter yazın.')
    sections.event(db, user, doc, CODE, 'sp_evaluate', evaluations(db, doc, plan),
                   {'snapshot_id': plan['id'], 'texts': texts})
    touch(doc, content, user)
    db.flush()


def program_key(value):
    return normalized(re.sub(r'^\s*\(\d+\)', '', value or ''))


def bind(row, pool):
    """Duplicate cards never count twice. Keep disagreements visible."""
    matches, _ = best_matches(row['name'], pool)
    if not matches and row['programs']:
        for link in row['programs']:
            matches, _ = best_matches(link['name'], pool)
            if matches:
                break
    for link in row['programs']:
        goals = {item['subprogram_goal'] for item in matches if item.get('subprogram_goal')
                 and program_key(item.get('subprogram')) == program_key(link['subprogram'])}
        if len(goals) == 1:
            link['goal'] = next(iter(goals))
    verified = {(actual_value(item), item.get('direction') or 'higher') for item in matches
                if actual_value(item) is not None}
    row.update(source=EXCEL, actual=row['total'], direction='higher', warning='')
    if len(verified) == 1:
        actual, direction = verified.pop()
        row.update(source=CIVENSA, actual=actual, direction=direction)
    elif verified:
        row['warning'] = 'Birden fazla doğrulanmış değer veya yön var. Gösterge kartlarını kontrol edin.'
    elif len({item.get('direction') for item in matches}) == 1:
        row['direction'] = matches[0].get('direction') or 'higher'


def calculate(goal):
    contributions = []
    for row in goal['indicators']:
        target, actual, direction = row['target'], row['actual'], row['direction']
        if target is not None:
            target = Decimal(target)
        if actual is not None:
            actual = Decimal(actual)
        _, rate = indicator_comparison(actual, target, direction)
        shown, status = assessment(dict(actual=actual, actual_state='verified', direction=direction,
                                        targets=[dict(value=target, state='verified')]))
        contribution = min(rate, Decimal(100)) * row['weight'] if rate is not None else None
        row.update(rate=shown, status=status, contribution=contribution.quantize(CENT)
                   if contribution is not None else None)
        if row['weight']:
            contributions.append(contribution)
    goal['performance'] = None if None in contributions else sum(contributions).quantize(CENT)


def report_plan(db, doc, approved):
    plan = snapshot(db, doc)
    if not plan:
        return None
    texts = evaluations(db, doc, plan)
    from .structure_service import import_department_map
    aliases = import_department_map(db, doc.organization_id, plan['year'], normalized)
    pools = {}
    by_name = {}
    for _, payload in approved:
        pool = [dict(item, key=pg_name(item['name'])) for item in payload['core'].get('indicators', [])]
        pools[payload['department_id']] = pool
        by_name.setdefault(department(payload['department']), set()).add(payload['department_id'])
    for goal in plan['goals']:
        goal['evaluation'] = texts.get(goal['code'], '')
        for row in goal['indicators']:
            ids = aliases.get(normalized(row['department'])) or by_name.get(department(row['department']), set())
            pool = [item for unit_id in ids for item in pools.get(unit_id, [])]
            bind(row, pool)
        calculate(goal)
    return plan


def display(goal):
    programs, targets, units = {}, {}, {}
    for row in goal['indicators']:
        units[row['department']] = None
        if not row['programs']:
            programs[OUTSIDE] = None
        for link in row['programs']:
            programs[f"{link['program']} / {link['subprogram']}"] = None
            if link.get('goal'):
                targets[link['goal']] = None
    return [
        ('AMAÇ', f"{goal['aim']['code']} · {goal['aim']['title']}"),
        ('Hedef', f"{goal['code']} · {goal['title']}"),
        ('Amacın ilgili olduğu Program/Alt Program', '\n'.join(programs)),
        ('İlişkili alt program hedefi', '\n'.join(targets) or '—'),
        ('H performansı (%)', format_number(goal['performance'])),
        ('Sorumlu Birim', '\n'.join(units)),
    ]


def columns(year):
    return ['Performans Göstergesi', 'Hedefe Etkisi (%)', f'{year} Hedef', f'{year} Gerç.',
            'Gerç. Oranı (%)', 'Ağırlıklı Katkı (%)']


def cells(row):
    name = f"{row['pg']} · {row['name']} ({row['unit']})"
    if not row['programs']:
        name += '\n' + OUTSIDE
    if row['direction'] == 'lower':
        name += '\nDüşük değer daha iyi'
    return [name, format_number(row['weight'] * 100), format_number(row['target']),
            f"{format_number(row['actual'])}\n{row['source']}",
            '\n'.join(filter(None, [format_number(row['rate']), row['status']])),
            format_number(row['contribution'])]
