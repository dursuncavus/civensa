"""EK-1 HTML and API actions use the same authorization and transactions."""
import json
from fastapi import APIRouter, Depends, HTTPException, Request
import re
import unicodedata
from fastapi.responses import RedirectResponse, JSONResponse, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StrictInt, StrictBool, StrictStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from .db import get_db
from .models import ARDocument, ARSectionDefinition, ARContentEvent, Organization, ReportingPeriod
from . import activity_sections_service as service
from . import ar_similarity
from .numbers import parse_number, format_number
from .time_display import turkey_time


class NewYear(BaseModel):
    organization_id: StrictInt
    period_id: StrictInt
    copy_previous: StrictBool = False


class SectionSave(BaseModel):
    expected_revision: StrictInt = Field(ge=0)
    blocks: list[dict]
    status: StrictStr
    reason: StrictStr = ''
    table_keys: list[dict] | None = None


class ResourceSave(BaseModel):
    expected_revision: StrictInt = Field(ge=0)
    rows: list[dict]


class Freeze(BaseModel):
    expected_revision: StrictInt = Field(ge=0)


class Reopen(Freeze):
    reason: StrictStr = ''



GENERIC_SECTION_HINT = 'Bölüm içeriğini gözden geçirip Hazır veya gerekçeli Uygulanamaz seçin.'
OWNER_ORDER = ('strategy', 'finance', 'directorate')
SMALL_GROUP = 3  # filtered or short lists stay open; folding them only hides content


def fold_department_messages(messages, department_names):
    """CIV-199: show "<Müdürlük>: <sorun>" lines once per problem.

    Messages whose prefix is not a known department name stay as they are, in
    their original order. A problem repeated for two or more departments is
    returned as one entry with the department list for a toggle."""
    folded, groups = [], {}
    for message in messages:
        name, sep, problem = message.partition(': ')
        if sep and (name in department_names or name.endswith('Müdürlüğü')):
            if problem not in groups:
                groups[problem] = {'problem': problem, 'departments': []}
                folded.append(groups[problem])
            groups[problem]['departments'].append(name)
        else:
            folded.append({'text': message})
    return [item if 'text' in item or len(item['departments']) > 1
            else {'text': f"{item['departments'][0]}: {item['problem']}"} for item in folded]


def completion_view(matches, department_names):
    """CIV-199: per-report summary and owner groups for the completion view."""
    status_counts, owner_counts, groups = {}, {}, {}
    for section in matches:
        status_counts[section['status']] = status_counts.get(section['status'], 0) + 1
        owner_counts[section['owner']] = owner_counts.get(section['owner'], 0) + 1
        missing = [m for m in section['missing'] if m != GENERIC_SECTION_HINT]
        row = dict(section=section, needs_review=len(missing) != len(section['missing']),
                   problems=fold_department_messages(missing, department_names),
                   warnings=fold_department_messages([w.replace(GENERIC_SECTION_HINT, 'bölümü gözden geçirmeli.') for w in section.get('warnings') or []], department_names))
        groups.setdefault(section['owner'], []).append(row)
    ordered = [owner for owner in OWNER_ORDER if owner in groups] + [o for o in groups if o not in OWNER_ORDER]
    owner_groups = []
    for owner in ordered:
        rows = groups[owner]
        counts = {}
        for row in rows:
            counts[row['section']['status']] = counts.get(row['section']['status'], 0) + 1
        problem_rows = sum(1 for row in rows if row['problems'] or row['warnings'])
        owner_groups.append(dict(owner=owner, rows=rows, status_counts=counts, problem_rows=problem_rows,
                                 open=len(counts) > 1 or len(rows) <= SMALL_GROUP))
    return dict(status_counts=status_counts, owner_counts=owner_counts, owner_groups=owner_groups)

def transact(db, operation):
    try:
        result=operation();db.commit();return result
    except HTTPException:
        db.rollback();raise
    except (IntegrityError,OperationalError):
        db.rollback()
        raise HTTPException(409,'Faaliyet raporu kaydedilemedi; eşzamanlı kayıt veya bağlantı sorunu oluştu. Sayfayı yenileyip son sürümü kontrol edin.') from None


def form_blocks(text):
    blocks=[];paragraph=[];bullets=[];rows=[]
    def flush():
        if paragraph:blocks.append({'type':'paragraph','text':'\n'.join(paragraph)});paragraph.clear()
        if bullets:blocks.append({'type':'bullets','items':list(bullets)});bullets.clear()
        if rows:blocks.append({'type':'table','rows':list(rows)});rows.clear()
    for line in text.splitlines():
        if not line.strip():flush()
        elif line.startswith('- '):
            if paragraph or rows:flush()
            bullets.append(line[2:])
        elif line.startswith('|') and line.endswith('|'):
            if paragraph or bullets:flush()
            rows.append([cell.strip() for cell in line[1:-1].split('|')])
        else:
            if rows or bullets:flush()
            paragraph.append(line)
    flush();return blocks


def blocks_text(blocks):
    return '\n\n'.join(b['text'] if b['type']=='paragraph' else '\n'.join('- '+s for s in b['items']) if b['type']=='bullets' else
        '\n'.join('| '+' | '.join(row)+' |' for row in b['rows']) for b in blocks)


class TurkishValidationRoute(APIRoute):
    def get_route_handler(self):
        original=super().get_route_handler()
        async def handler(request):
            try:
                return await original(request)
            except RequestValidationError as error:
                labels={'expected_revision':'Rapor sürümü','organization_id':'Kurum','period_id':'Raporlama yılı',
                    'blocks':'Bölüm içeriği','status':'Durum','reason':'Gerekçe','rows':'Kaynak satırları',
                    'copy_previous':'Önceki yıldan kopyalama','document_id':'Faaliyet raporu',
                    'lower_rate':'Alt gerçekleşme oranı','upper_rate':'Üst gerçekleşme oranı',
                    'metadata':'Malî tablo bilgileri','file':'Dosya','import_id':'İçe aktarma önizlemesi',
                    'statement_id':'Malî tablo','kind':'Tablo türü','version':'Yayın sürümü',
                    'approval_id':'Birim onayı','table_keys':'Tablo ve satır anahtarları',
                    'photo_id':'Fotoğraf','thumbnail':'Küçük önizleme','action':'Fotoğraf işlemi',
                    'no_projects':'Bu yıl proje yok'}
                fields=[]
                for issue in error.errors():
                    location=issue.get('loc',())
                    fields.append(' / '.join(labels.get(str(part),str(part)) for part in location if part not in {'body','query','path'}))
                return JSONResponse({'detail':'Faaliyet raporu kaydedilemedi. '+', '.join(fields)+
                    ': Alan biçimini kontrol edin; yıl ve sürüm için tam sayı, içerik için metin veya tablo kullanın.'},status_code=422)
        return handler


def register(app):
    router=APIRouter(route_class=TurkishValidationRoute)
    from .main import require_user, templates
    from .sunum.middleware import SunumSecurityHeaders
    from .sunum.photos_routes import register as register_photos
    register_photos(app)
    from .sunum_highlights import register as register_highlights
    register_highlights(app)
    app.add_middleware(SunumSecurityHeaders)
    from . import strategic_plan
    templates.env.filters['ar_number']=format_number
    templates.env.filters['ar_time']=turkey_time
    templates.env.filters['ar_text']=blocks_text

    @router.post('/api/activity-sections/years')
    def create(data:NewYear,db:Session=Depends(get_db),user=Depends(require_user)):
        docs=transact(db,lambda:service.create_year(db,user,**data.model_dump()))
        return {'documents':[d.id for d in docs]}

    @router.get('/api/activity-sections/reports/{document_id}')
    def data(document_id:int,version:int|None=None,db:Session=Depends(get_db),user=Depends(require_user)):
        return service.report_data(db,user,document_id,version=version)

    @router.get('/api/activity-sections/reports/{document_id}/typeset-keys')
    def data_keys(document_id:int,db:Session=Depends(get_db),user=Depends(require_user)):
        from .ar_typeset_source import require_keys
        payload=service.report_data(db,user,document_id,include_typeset=True)
        require_keys(payload)
        return {key:payload['_typeset'][key] for key in ('sections','resources','entries','figures')}

    def export_document(document_id,db,user):
        doc=service.document(db,user,document_id)
        if user.role!='strategy' and (doc.department_id is None or doc.department_id!=user.department_id):
            service.fail('Bu faaliyet raporunu indiremezsiniz. Kendi birim raporunuzu açın; idare raporu için Strateji ile iletişime geçin.',403)
        return doc

    def export_payload(document_id,db,user,version=None):
        doc=export_document(document_id,db,user)
        payload=service.report_data(db,user,doc.id,version=version)
        slug='idare'
        if payload['department_id']:
            name=payload['department'].translate(str.maketrans('ıİşŞğĞüÜöÖçÇ','iIsSgGuUoOcC'))
            name=unicodedata.normalize('NFKD',name).encode('ascii','ignore').decode().lower()
            slug=re.sub(r'[^a-z0-9]+','-',name).strip('-') or 'birim'
        state='onayli' if payload['frozen'] else 'taslak'
        filename=f"{payload['year']}-faaliyet-raporu-{slug}-{state}"
        return payload,filename

    def sunum_code(db,doc,payload,version=None):
        if not payload.get('frozen'):
            return 'TASLAK'
        from .sunum import verification_code
        # Match export.json exactly. Approved unit exports include workflow
        # metadata, whereas historical idare exports use stored release bytes.
        release=service.latest_release(db,doc,version) if version is not None else service.frozen(db,doc)
        canonical=release.payload_json if release else service.numeric_canonical(payload)
        return verification_code(payload,canonical)

    @router.get('/activity-sections/reports/{document_id}/sunum')
    @router.get('/activity-sections/reports/{document_id}/sunum.html')
    def sunum(document_id:int,request:Request,version:int|None=None,db:Session=Depends(get_db),user=Depends(require_user)):
        from .sunum import activity_report, render_deck
        from .sunum.engine import DeckTooLarge
        payload,filename=export_payload(document_id,db,user,version)
        doc=service.document(db,user,document_id)
        slides=activity_report(payload) if doc.department_id is not None else None
        if doc.department_id is None:
            from .sunum.recipes_idare import idare_activity_report
            from .ar_unit_workflow_service import verified_payload
            from .models import ARUnitWorkflowEvent
            sources=[]
            for unit in payload.get('unit_manifest',[]):
                # Bind summaries to this export/release, never to today's latest
                # unit report. The flattened İdare indicator list has no unit IDs.
                approval=db.get(ARUnitWorkflowEvent,unit['approval_id'])
                if (not approval or approval.action!='approve' or approval.document_id!=unit['document_id']
                        or approval.sha256!=unit['sha256']):
                    service.fail('İdare sunumunun onaylı birim kaynağı doğrulanamadı. Strateji ile rapor sürümünü kontrol edin.',409)
                snapshot=verified_payload(approval)
                if (snapshot.get('department_id')!=unit['department_id']
                        or snapshot.get('organization_id')!=payload['organization_id']
                        or snapshot.get('period_id')!=payload['period_id']):
                    service.fail('İdare sunumunun onaylı birim kaynağı raporla eşleşmiyor. Strateji ile rapor sürümünü kontrol edin.',409)
                sources.append(dict(department_id=unit['department_id'],department=unit['department'],core=snapshot.get('core',{})))
            from .sunum_photos_service import deck_slides
            from .sunum_highlights import deck_items
            slides=idare_activity_report(dict(payload,unit_indicator_sources=sources), photos=deck_slides(db,doc),
                highlights=deck_items(db,doc))
        try:
            content=render_deck(slides,
                title=f"{payload['department']} · {payload['year']} Faaliyet Raporu sunumu",
                code=sunum_code(db,doc,payload,version),
                **({'max_bytes':8_000_000} if doc.department_id is None else {}))
        except DeckTooLarge:
            limit=8 if doc.department_id is None else 3
            advice=('Seçili fotoğraf sayısını azaltın veya Strateji ile rapordaki uzun tablo ve metinleri gözden geçirip yeniden deneyin.'
                if doc.department_id is None else
                'Strateji ile rapordaki uzun tablo ve metinleri gözden geçirip yeniden deneyin.')
            service.fail(f'{payload["year"]} {payload["department"]} faaliyet raporunun sunumu {limit} MB sınırını aşıyor. '
                +advice,422)
        except OSError:
            service.fail(f'{payload["year"]} {payload["department"]} faaliyet raporunun sunum dosyaları açılamadı. '
                'Sistem sorumlusundan sunum kütüphanelerini, logo ve yazı tiplerini kontrol etmesini isteyin.',503)
        disposition='attachment' if request.url.path.endswith('.html') else 'inline'
        return Response(content,media_type='text/html',headers={
            'Content-Disposition':f'{disposition}; filename="{filename}-sunum.html"',
            'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @router.get('/activity-sections/reports/{document_id}/export.docx')
    def export_docx(document_id:int,version:int|None=None,db:Session=Depends(get_db),user=Depends(require_user)):
        from .ar_export import build_activity_report_docx, TEMPLATE_PATH
        from docx.opc.exceptions import PackageNotFoundError
        payload,filename=export_payload(document_id,db,user,version)
        from .ar_unit_tables_service import with_export_photos
        payload=with_export_photos(db,payload)
        try:
            content=build_activity_report_docx(payload,TEMPLATE_PATH)
        except (FileNotFoundError,PackageNotFoundError):
            service.fail('Faaliyet raporu Word şablonu açılamadı. Sistem sorumlusundan faaliyet_raporu.docx dosyasını kontrol etmesini isteyin.',503)
        except ValueError as error:
            service.fail(str(error),503)
        return Response(content,
            media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            headers={'Content-Disposition':f'attachment; filename="{filename}.docx"',
                     'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @router.get('/activity-sections/reports/{document_id}/export.pdf')
    def export_pdf(document_id:int,version:int|None=None,db:Session=Depends(get_db),user=Depends(require_user)):
        from .ar_pdf_export import build_activity_report_pdf
        from reportlab.pdfbase.ttfonts import TTFError
        payload,filename=export_payload(document_id,db,user,version)
        from .ar_unit_tables_service import with_export_photos
        payload=with_export_photos(db,payload)
        try:
            content=build_activity_report_pdf(payload)
        except (OSError,TTFError):
            service.fail('Faaliyet raporu PDF yazı tipleri açılamadı. Sistem sorumlusundan app/fonts dosyalarını kontrol etmesini isteyin.',503)
        return Response(content,media_type='application/pdf',
            headers={'Content-Disposition':f'attachment; filename="{filename}.pdf"',
                     'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @router.get('/activity-sections/reports/{document_id}/export.json')
    def export_json(document_id:int,version:int|None=None,db:Session=Depends(get_db),user=Depends(require_user)):
        payload,filename=export_payload(document_id,db,user,version)
        doc=service.document(db,user,document_id)
        release=service.latest_release(db,doc,version) if version is not None else service.frozen(db,doc)
        content=release.payload_json if release else service.numeric_canonical(payload)
        return Response(content,media_type='application/json',headers={
            'Content-Disposition':f'attachment; filename="{filename}.json"',
            'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @router.get('/activity-sections/reports/{document_id}/typeset.json')
    def export_typeset(document_id:int,version:int|None=None,approval_id:int|None=None,db:Session=Depends(get_db),user=Depends(require_user)):
        from .ar_typeset_download import download
        doc=export_document(document_id,db,user)
        content=download(db,user,doc,version,approval_id)
        return Response(content,media_type='application/json',headers={
            'Content-Disposition':f'attachment; filename="faaliyet-raporu-{doc.id}-dizgi.json"',
            'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @router.get('/activity-sections/reports/{document_id}/approvals/{approval_id}.json')
    def approved_copy(document_id:int,approval_id:int,db:Session=Depends(get_db),user=Depends(require_user)):
        from .models import ARUnitWorkflowEvent
        from .ar_unit_workflow_service import verified_payload
        doc=export_document(document_id,db,user)
        approval=db.get(ARUnitWorkflowEvent,approval_id)
        if not doc.department_id or not approval or approval.document_id!=doc.id or approval.action!='approve':
            service.fail('Birim raporu onayı bulunamadı. Kendi raporunuzun sürüm geçmişini kullanın.',404)
        verified_payload(approval)
        return Response(approval.payload_json,media_type='application/json',headers={
            'Content-Disposition':f'attachment; filename="birim-raporu-{doc.id}-onay-{approval.revision}.json"',
            'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @router.post('/api/activity-sections/reports/{document_id}/reopen')
    def reopen(document_id:int,data:Reopen,db:Session=Depends(get_db),user=Depends(require_user)):
        doc=transact(db,lambda:service.reopen_document(db,user,document_id,**data.model_dump()))
        return {'revision':doc.revision}

    @router.post('/api/activity-sections/reports/{document_id}/sections/{code}')
    def save(document_id:int,code:str,data:SectionSave,db:Session=Depends(get_db),user=Depends(require_user)):
        doc=transact(db,lambda:service.save_section(db,user,document_id,code,**data.model_dump()))
        return {'revision':doc.revision}

    @router.post('/api/activity-sections/reports/{document_id}/resources/{kind}')
    def resource(document_id:int,kind:str,data:ResourceSave,db:Session=Depends(get_db),user=Depends(require_user)):
        doc=transact(db,lambda:service.save_resources(db,user,document_id,kind,**data.model_dump()))
        return {'revision':doc.revision}

    @router.post('/api/activity-sections/reports/{document_id}/freeze')
    def freeze(document_id:int,data:Freeze,db:Session=Depends(get_db),user=Depends(require_user)):
        result=transact(db,lambda:service.freeze_document(db,user,document_id,**data.model_dump()))
        return {'freeze_id':result.id,'sha256':result.sha256}

    def listing(db,user,period_id=None,section='',status=''):
        # CIV-224: one structure/name cache and one listing memo for the whole
        # page, so period-wide rows are read once, not once per directorate.
        from .listing_memo import listing_memo
        from .structure_service import structure_read_context
        with listing_memo(db),structure_read_context(db):
            return _listing(db,user,period_id,section,status)

    def _listing(db,user,period_id=None,section='',status=''):
        service.actor(user)
        query=select(ARDocument).order_by(ARDocument.period_id,ARDocument.id)
        if period_id:query=query.where(ARDocument.period_id==period_id)
        reports=[];report_errors=[];baseline_cache={}
        from .models import Department, User
        departments=db.scalars(select(Department)).all()
        names={d.name for d in departments}
        # Strong references keep these rows in the (weak) identity map, so the
        # per-directorate db.get() calls below do not go back to the database.
        keep=(departments,db.scalars(select(ReportingPeriod)).all(),db.scalars(select(Organization)).all(),
              db.scalars(select(User)).all())
        docs=list(db.scalars(query))
        visible=[d for d in docs if user.role=='strategy' or d.department_id in {None,user.department_id}]
        service.prefetch_listing(db,visible)
        for doc in docs:
            if user.role!='strategy' and doc.department_id not in {None,user.department_id}:continue
            try:report=service.report_data(db,user,doc.id)
            except HTTPException as error:
                if error.status_code==403:continue
                if error.status_code==409:
                    report_errors.append({'year':db.get(ReportingPeriod,doc.period_id).year,
                        'document_id':doc.id,'message':error.detail})
                    continue
                raise
            matches=[s for s in report['sections'] if (not section or s['code']==section) and (not status or s['status']==status)]
            if matches:reports.append({'report':report,'matches':matches,'similarities':ar_similarity.for_report(
                db,user,report,visible_sections=matches,baseline_cache=baseline_cache),
                'view':completion_view(matches,names)})
        return reports,report_errors

    @router.get('/activity-sections')
    def index(request:Request,period_id:str='',section:str='',status:str='',db:Session=Depends(get_db),user=Depends(require_user)):
        period_id=integer(period_id) if period_id else None
        reports,report_errors=listing(db,user,period_id,section,status)
        return templates.TemplateResponse(request,'activity_sections_index.html',{'user':user,
            'directorate_finance_info':user.role=='department' and not service.finance(db,user),
            'reports':reports,'report_errors':report_errors,'statuses':service.STATUSES,
            'owners':{'directorate':'Müdürlük','strategy':'Strateji','finance':'Mali Hizmetler'},
            'definitions':db.scalars(select(ARSectionDefinition).order_by(ARSectionDefinition.version.desc(),ARSectionDefinition.position)).all(),
            'organizations':db.scalars(select(Organization).order_by(Organization.name)).all(),
            'periods':db.scalars(select(ReportingPeriod).order_by(ReportingPeriod.year.desc())).all(),
            'selected_period':period_id,'selected_section':section,'selected_status':status})

    def error_page(request,user,error,back):
        return templates.TemplateResponse(request,'activity_contract_error.html',{'user':user,
            'message':error.detail,'blockers':[],'back':back},status_code=error.status_code)

    def integer(raw):
        try:return int(raw)
        except (ValueError,TypeError):service.fail('Yıl veya sürüm numarası geçersiz. Sayfayı yenileyip listedeki kaydı seçin.')

    @router.post('/activity-sections/years')
    async def create_form(request:Request,db:Session=Depends(get_db),user=Depends(require_user)):
        form=await request.form()
        try:
            transact(db,lambda:service.create_year(db,user,integer(form.get('organization_id')),integer(form.get('period_id')),form.get('copy_previous')=='on'))
            return RedirectResponse('/activity-sections',303)
        except HTTPException as error:return error_page(request,user,error,'/activity-sections')

    def editor_context(db,user,document_id,code):
        doc=service.document(db,user,document_id)
        report=service.report_data(db,user,doc.id)
        section=next((s for s in report['sections'] if s['code']==code),None)
        if not section:service.fail('Bu raporda bölüm bulunamadı. Soldaki EK-1 listesinden bir bölüm seçin.',404)
        definition=None
        if not report['frozen']:
            definition,_=service.section_pair(db,doc,code)
        from .activity_financial_routes import financial_context
        from .released_permissions import require_strategy_director
        reopen_allowed=False
        if not doc.department_id and report['frozen']:
            try:
                require_strategy_director(user)
                from .models import Department
                dep=db.get(Department,user.department_id)
                reopen_allowed=bool(dep and dep.is_active and dep.organization_id==doc.organization_id)
            except HTTPException:pass
        from .ar_typeset_keys import section_keys
        from .models import ARResourceRow, ARSectionContent, ARUnitWorkflowEvent, User
        tables = {k: {**report['resources'][k], 'kind': k} for k, spec in service.TABLES.items()
                  if spec[0] == code and k in report['resources']}
        keys=[];resource_keys={}
        if not report['frozen']:
            _,content=service.section_pair(db,doc,code)
            keys=section_keys(db,content)
            for kind in tables:
                resource_keys[kind]=list(db.scalars(select(ARResourceRow.stable_key).where(
                    ARResourceRow.document_id==doc.id,ARResourceRow.table_kind==kind).order_by(ARResourceRow.position,ARResourceRow.id)))
        approvals=list(db.scalars(select(ARUnitWorkflowEvent).where(ARUnitWorkflowEvent.document_id==doc.id,
            ARUnitWorkflowEvent.action=='approve').order_by(ARUnitWorkflowEvent.revision))) if doc.department_id else []
        events=db.scalars(select(ARContentEvent).where(ARContentEvent.document_id==doc.id,
            ARContentEvent.section_code==code).order_by(ARContentEvent.id.desc())).all()
        actor_ids={event.actor_id for event in events}
        event_actor_names=dict(db.execute(select(User.id,User.full_name).where(User.id.in_(actor_ids))).all()) if actor_ids else {}
        return {**financial_context(db,user,doc,report), 'event_actor_names':event_actor_names, 'section_table_keys_json':json.dumps(keys),
            'sunum_code':sunum_code(db,doc,report),
            'directorate_finance_info':user.role=='department' and not service.finance(db,user),
            'resource_key_map':resource_keys, 'typeset_approvals':approvals, 'user':user,'report':report,'section':section,'statuses':service.STATUSES,
            'reopen_allowed':reopen_allowed,'similarities':ar_similarity.for_report(db,user,report),
            'editable':not report['frozen'] and service.can_edit(db,user,doc,definition),
            'tables':tables,
            'category_options':service.CATEGORY_OPTIONS, 'category_suggestions':service.CATEGORY_SUGGESTIONS,
            'resource_numbers':service.RESOURCE_NUMBERS,
            'owners':{'directorate':'Müdürlük','strategy':'Strateji','finance':'Mali Hizmetler'},
            'sp':strategic_plan,
            'events':[e for e in events if user.role == 'strategy' or not e.action.startswith('sp_')]}

    @router.post('/activity-sections/reports/{document_id}/strategic-plan')
    async def plan_form(document_id:int, request:Request, db:Session=Depends(get_db), user=Depends(require_user)):
        from starlette.concurrency import run_in_threadpool
        from .actual_import_service import MAX_FILE
        back = f'/activity-sections/reports/{document_id}?code=III.B.3'
        try:
            form = await request.form()
            args = (db, user, document_id, integer(form.get('expected_revision')))
            if form.get('action') == 'evaluate':
                texts = {key[5:]: str(value).strip() for key, value in form.items() if key.startswith('text_')}
                await run_in_threadpool(transact, db, lambda: strategic_plan.evaluate(*args, texts))
            else:
                uploads = []
                for key in ('excel', 'aims', 'programs'):
                    file = form.get(key)
                    uploads.append(await file.read(MAX_FILE + 1) if hasattr(file, 'read') else b'')
                await run_in_threadpool(transact, db, lambda: strategic_plan.upload(*args, *uploads))
            return RedirectResponse(back, 303)
        except HTTPException as error:
            return error_page(request, user, error, back)

    @router.get('/activity-sections/reports/{document_id}')
    def editor(document_id:int,request:Request,code:str='I.A',db:Session=Depends(get_db),user=Depends(require_user)):
        try:return templates.TemplateResponse(request,'activity_sections_editor.html',editor_context(db,user,document_id,code))
        except HTTPException as error:return error_page(request,user,error,'/activity-sections')

    def form_section_keys(db,user,document_id,code,form):
        from .ar_typeset_forms import align_section_keys
        doc=service.document(db,user,document_id)
        _,content=service.section_pair(db,doc,code)
        return align_section_keys(content.blocks_json,form_blocks(str(form.get('text',''))),str(form.get('table_keys','[]')))

    @router.post('/activity-sections/reports/{document_id}/sections/{code}')
    async def section_form(document_id:int,code:str,request:Request,db:Session=Depends(get_db),user=Depends(require_user)):
        form=await request.form()
        try:
            transact(db,lambda:service.save_section(db,user,document_id,code,form_blocks(str(form.get('text',''))),
                str(form.get('status','draft')),str(form.get('reason','')),integer(form.get('expected_revision')),
                form_section_keys(db,user,document_id,code,form)))
            return RedirectResponse(f'/activity-sections/reports/{document_id}?code={code}',303)
        except HTTPException as error:
            if error.status_code in {422,409}:
                context=editor_context(db,user,document_id,code);context.update(form_error=error.detail,attempted=dict(form))
                return templates.TemplateResponse(request,'activity_sections_editor.html',context,status_code=error.status_code)
            return error_page(request,user,error,'/activity-sections')

    @router.post('/activity-sections/reports/{document_id}/resources/{kind}')
    async def resource_form(document_id:int,kind:str,request:Request,db:Session=Depends(get_db),user=Depends(require_user)):
        form=await request.form()
        code=service.TABLES[kind][0] if kind in service.TABLES else 'I.C'
        try:
            if kind not in service.TABLES:service.fail('Kaynak tablosu bulunamadı. Bölüm listesini kullanın.',404)
            rows=[]
            for i in range(2000):
                if form.get(f'include_{i}')!='on':continue
                row={key:str(form.get(f'{key}_{i}','')) for key,_ in service.TABLES[kind][2]}
                if f'stable_key_{i}' in form:row['stable_key']=str(form.get(f'stable_key_{i}',''))
                for key in service.RESOURCE_NUMBERS:
                    if key in row:
                        try:row[key]=parse_number(row[key])
                        except ValueError:service.fail(f'{service.TABLES[kind][1]}, {i+1}. satır: Sayı okunamadı. Örneğin 12.500 veya 12.500,23 girin.')
                rows.append(row)
            transact(db,lambda:service.save_resources(db,user,document_id,kind,rows,integer(form.get('expected_revision'))))
            return RedirectResponse(f'/activity-sections/reports/{document_id}?code={code}',303)
        except HTTPException as error:
            if error.status_code in {422,409}:
                context=editor_context(db,user,document_id,code)
                context.update(form_error=error.detail,resource_attempt=dict(form),resource_kind=kind,
                    resource_count=min(2000,max([int(k.rsplit('_',1)[1])+1 for k in form if k.startswith('include_') and k.rsplit('_',1)[1].isdigit()]+[3])))
                return templates.TemplateResponse(request,'activity_sections_editor.html',context,status_code=error.status_code)
            return error_page(request,user,error,'/activity-sections')

    @router.post('/activity-sections/reports/{document_id}/freeze')
    async def freeze_form(document_id:int,request:Request,db:Session=Depends(get_db),user=Depends(require_user)):
        form=await request.form()
        try:
            transact(db,lambda:service.freeze_document(db,user,document_id,integer(form.get('expected_revision'))))
            return RedirectResponse(f'/activity-sections/reports/{document_id}',303)
        except HTTPException as error:return error_page(request,user,error,f'/activity-sections/reports/{document_id}')

    @router.post('/activity-sections/reports/{document_id}/reopen')
    async def reopen_form(document_id:int,request:Request,db:Session=Depends(get_db),user=Depends(require_user)):
        form=await request.form()
        try:
            transact(db,lambda:service.reopen_document(db,user,document_id,
                integer(form.get('expected_revision')),str(form.get('reason',''))))
            return RedirectResponse(f'/activity-sections/reports/{document_id}',303)
        except HTTPException as error:
            context=editor_context(db,user,document_id,'I.A')
            context.update(reopen_error=error.detail,reopen_reason=str(form.get('reason','')))
            return templates.TemplateResponse(request,'activity_sections_editor.html',context,status_code=error.status_code)

    app.include_router(router)
