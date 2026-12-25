"""Owned EK-1 text and resource facts; no dependency on finance or PP creation."""
import json
from datetime import datetime, UTC
from decimal import Decimal, InvalidOperation
from fastapi import HTTPException
from sqlalchemy import select, insert
from .models import (ARSectionDefinition, ARDocument, ARSectionContent, ARResourceRow,
    ARDocumentFreeze, ARContentEvent, Department, DepartmentScope, Organization,
    ReportingPeriod, User, ActivityReport, ActivityReportRevision, ReportIndicator,
    ActualRevision, PublicationIndicatorBinding, IndicatorDefinitionRevision)
from .activity_contract_service import canonical, digest
from .structure_service import period_name, structure_read_scope
from .pp_errors import pp_error

STATUSES = {'empty':'Boş', 'draft':'Taslak', 'ready':'Hazır', 'not_applicable':'Uygulanamaz'}
CORE = 'III.B.2.i'
EMPLOYMENT = ['memur','sözleşmeli personel','işçi — kadrolu','işçi — geçici','şirket personeli/hizmet alımı','diğer',
    'memur — Genel İdare Hizmetleri', 'memur — Teknik Hizmetler', 'memur — Sağlık Hizmetleri',
    'memur — Yardımcı Hizmetler', 'memur — Avukatlık Hizmetleri', '4/B sözleşmeli']
CATEGORY_OPTIONS = {
    'employment': EMPLOYMENT,
    'age': ['18-25', '26-30', '31-35', '36-40', '41-45', '46-50', '51-55', '56-60', '61 ve üzeri'],
    'service_years': ['0-5', '6-10', '11-15', '16-20', '21-25', '26 yıl ve üzeri'],
    'software': ['Akıllı Şehir Uygulamaları', 'Şehircilik Uygulamaları', 'Çevre Uygulamaları',
                 'Kurumsal Uygulamalar', 'Mobil Uygulamalar', 'Yapay Zekâ Uygulamaları', 'Diğer'],
}
CATEGORY_SUGGESTIONS = {
    'education': ['İlköğretim', 'Lise', 'Ön Lisans', 'Lisans', 'Lisans Üstü', 'Doktora'],
    'vehicles': ['Binek vb. Taşıtlar', 'İş makinaları', 'Yük taşıyıcıları', 'Diğer (İtfaiye, Cenaze, Ambulans, Traktör vb.)'],
}

# Column IDs are stable storage keys; labels are always Turkish.
TABLES = {
    'employment': ('I.C.4','İstihdam Türüne Göre Personel',[('category','İstihdam türü'),('count','Kişi sayısı')]),
    'education': ('I.C.4','Öğrenim Durumuna Göre Personel',[('category','Öğrenim düzeyi'),('count','Kişi sayısı')]),
    'gender': ('I.C.4','Cinsiyete Göre Personel',[('category','Cinsiyet'),('count','Kişi sayısı')]),
    'staffing': ('I.C.4','Dolu ve Boş Kadro Dağılımı',[('category','Kadro Türü'),('count','Dolu'),('vacant_count','Boş')]),
    'age': ('I.C.4','Belediye Personelinin Yaş Durumuna Göre Dağılımı',[('category','Yaş Grubu'),('count','Sayı')]),
    'service_years': ('I.C.4','Belediye Personelinin Hizmet Yılına Göre Dağılımı',[('category','Yıl Aralığı'),('count','Personel Sayısı')]),
    'buildings': ('I.C.1','Binalar ve Hizmet Birimleri',[('name','Adı'),('category','Türü'),('address','Adres / mahalle'),('area','Alan (m²)'),('ownership','Mülkiyet')]),
    'vehicles': ('I.C.1','Taşıtlar',[('category','Türü'),('count','Adet'),('ownership','Mülkiyet')]),
    'hardware': ('I.C.3','Kurum Donanım Envanteri',[('category','Türü'),('count','Adet')]),
    'software': ('I.C.3','Yazılım ve Sistemler',[('category','Uygulama grubu'),('name','Adı'),('purpose','Kullanım amacı')]),
}
RESOURCE_NUMBERS = ('count', 'area', 'vacant_count')
RESOURCE_FIELDS = ('name','category','address','purpose','ownership', *RESOURCE_NUMBERS)


def fail(message, status=422):
    raise HTTPException(status, message)


def actor(user):
    if not user.is_active or user.role not in {'strategy','department'}:
        fail('Faaliyet raporu yetkiniz bulunmuyor. Müdürlük veya Strateji hesabınızla giriş yapın.',403)


def finance(db, user):
    dep = db.get(Department,user.department_id) if user.department_id else None
    return bool(dep and dep.name.strip().casefold() == 'Mali Hizmetler Müdürlüğü'.casefold())


def document(db, user, document_id):
    actor(user)
    doc = db.get(ARDocument, document_id)
    if not doc:
        fail('Faaliyet raporu bulunamadı. Rapor listesinden geçerli bir rapor seçin.',404)
    if user.role != 'strategy':
        dep = db.get(Department,user.department_id)
        if not dep or dep.organization_id != doc.organization_id or (doc.department_id and doc.department_id != dep.id):
            fail('Bu müdürlüğün faaliyet raporuna erişemezsiniz. Kendi birim raporunuzu açın.',403)
    return doc


def latest_release(db, doc, version=None):
    query=select(ARDocumentFreeze).where(ARDocumentFreeze.document_id==doc.id)
    if version is not None:query=query.where(ARDocumentFreeze.version==version)
    else:
        from .listing_memo import memo
        return memo(db,('latest_freeze',doc.id),lambda:db.scalar(query.order_by(ARDocumentFreeze.version.desc()).limit(1)))
    return db.scalar(query.order_by(ARDocumentFreeze.version.desc()).limit(1))


def release_reopen(db, doc, release):
    if doc.department_id or not release:return None
    for item in db.scalars(select(ARContentEvent).where(ARContentEvent.document_id==doc.id,
            ARContentEvent.action=='reopen').order_by(ARContentEvent.id.desc())):
        if json.loads(item.after_json).get('freeze_id')==release.id:return item
    return None


def frozen(db, doc):
    release=latest_release(db,doc)
    return None if release_reopen(db,doc,release) else release


def release_history(db, doc):
    if doc.department_id:return {}
    releases=db.scalars(select(ARDocumentFreeze).where(ARDocumentFreeze.document_id==doc.id)
        .order_by(ARDocumentFreeze.version)).all()
    reopens={json.loads(e.after_json)['freeze_id']:(e,json.loads(e.after_json)) for e in db.scalars(
        select(ARContentEvent).where(ARContentEvent.document_id==doc.id,ARContentEvent.action=='reopen')
        .order_by(ARContentEvent.id))}
    rows=[]
    for index,release in enumerate(releases):
        row={'version':release.version,'sha256':release.sha256,'created_at':release.created_at.isoformat(),
            'label':f'Önceki sürüm — Sürüm {releases[index+1].version} ile değiştirildi' if index+1<len(releases)
                else f'Sürüm {release.version} · Güncel sürüm'}
        if release.id in reopens:
            e,data=reopens[release.id]
            row['reopen']={'actor_id':e.actor_id,'actor_name':data['actor_name'],
                'created_at':e.created_at.isoformat(),'reason':data['reason']}
        rows.append(row)
    return {'releases':rows,'reopened':bool(releases and releases[-1].id in reopens)}


def reopen_document(db,user,document_id,expected_revision,reason):
    doc=document(db,user,document_id)
    lock_documents(db,doc)
    user=db.get(User,user.id,populate_existing=True)
    from .released_permissions import require_strategy_director
    require_strategy_director(user)
    dep=db.get(Department,user.department_id,populate_existing=True)
    if not dep or not dep.is_active or dep.organization_id!=doc.organization_id:
        raise pp_error(403,'Bu kurumun idare faaliyet raporunu açamazsınız. Kendi kurumunuzun etkin Strateji Geliştirme Müdürü hesabını kullanın.','document_id')
    if doc.department_id:
        raise pp_error(409,'Birim faaliyet raporu bu ekrandan açılamaz. Birim raporunun gerekçeli yeniden açma işlemini kullanın.','document_id')
    if not isinstance(reason,str) or not reason.strip() or len(reason)>10000:
        raise pp_error(422,'İdare faaliyet raporu açılamadı. Gerekçe alanına düzeltilecek noktaları en fazla 10.000 karakterle yazın.','reason')
    if doc.revision!=expected_revision:
        raise pp_error(409,'İdare faaliyet raporu başka bir işlemle güncellendi. Sayfayı yenileyip güncel sürüm üzerinden yeniden açın.','expected_revision')
    release=frozen(db,doc)
    if not release:
        raise pp_error(409,'İdare faaliyet raporu dondurulmuş durumda değil. Güncel raporu kontrol edip düzeltmeden sonra yeni sürüm oluşturun.','document_id')
    event(db,user,doc,'','reopen',{'sha256':release.sha256},
        {'freeze_id':release.id,'version':release.version,'reason':reason.strip(),'actor_name':user.full_name})
    # The database guard must see the appended reopen before the mutable revision.
    db.flush()
    doc.revision+=1
    db.flush()
    return doc


def definitions(db, doc):
    kind = 'birim' if doc.department_id else 'idare'
    from .listing_memo import memo
    return memo(db, ('section_definitions', doc.definition_version, kind), lambda: db.scalars(select(ARSectionDefinition).where(
        ARSectionDefinition.version==doc.definition_version,
        ARSectionDefinition.applies_to.in_(['both',kind])).order_by(ARSectionDefinition.position)).all())


def owner(definition, doc):
    if doc.department_id and definition.code in {'III.A.3','III.A.4'}:return 'directorate'
    return definition.birim_owner if doc.department_id else definition.idare_owner


def can_edit(db, user, doc, definition):
    if doc.department_id:
        from .ar_unit_workflow_service import state
        if state(db,doc) in {'submitted','approved'}:
            return False
    if definition.code == CORE:
        return False
    if user.role == 'strategy':
        return True
    if user.role != 'department':
        return False
    owning = owner(definition,doc)
    if owning == 'finance':
        return finance(db,user) and (doc.department_id is None or doc.department_id==user.department_id)
    return bool(doc.department_id==user.department_id and owning=='directorate')


def lock_documents(db, doc):
    # Lock the complete source set in stable order: a freeze and resource save
    # cannot observe half of a consolidation. All callers are synchronous.
    db.execute(select(Organization).where(Organization.id==doc.organization_id).with_for_update()).scalar_one()
    db.execute(select(ARDocument).where(ARDocument.organization_id==doc.organization_id,
        ARDocument.period_id==doc.period_id).order_by(ARDocument.id).with_for_update()
        .execution_options(populate_existing=True)).scalars().all()


def writable(db,user,doc,expected_revision,definition=None):
    lock_documents(db,doc)
    if frozen(db,doc):
        fail('Bu faaliyet raporunun içeriği onaylanıp donduruldu. Onaylı kopya değiştirilemez.',409)
    if doc.department_id:
        from .ar_unit_workflow_service import state
        if state(db,doc) in {'submitted','approved'}:
            raise pp_error(409,'Birim faaliyet raporu incelemede veya onaylı. Düzenlemek için Strateji biriminden gerekçeli iade ya da yeniden açma isteyin.','status')
    if definition and not can_edit(db,user,doc,definition):
        fail('Bu bölümde düzenleme yetkiniz yok. Bölüm sahibi veya Strateji ile iletişime geçin.',403)
    if doc.revision!=expected_revision:
        fail('Faaliyet raporu başka bir kullanıcı tarafından güncellendi. Son sürümü açıp değişikliklerinizi yeniden uygulayın.',409)


def event(db,user,doc,code,action,before,after):
    db.add(ARContentEvent(document_id=doc.id, section_code=code, action=action,
        before_json=numeric_canonical(before), after_json=numeric_canonical(after),actor_id=user.id))


def create_year(db,user,organization_id,period_id,copy_previous=False):
    actor(user)
    if user.role!='strategy':
        fail('Yıl raporlarını Strateji oluşturabilir. Strateji ile iletişime geçin.',403)
    org=db.scalar(select(Organization).where(Organization.id==organization_id).with_for_update())
    period=db.get(ReportingPeriod,period_id)
    if not org or not period:
        fail('Kurum veya raporlama yılı bulunamadı. Listedeki kurum ve yılı seçin.',404)
    version=db.scalar(select(ARSectionDefinition.version).order_by(ARSectionDefinition.version.desc()).limit(1))
    if not version:
        fail('EK-1 bölüm tanımları yüklenmemiş. Sistem sorumlusundan veritabanı geçişini tamamlamasını isteyin.',409)
    deps=db.scalars(select(Department).join(DepartmentScope,DepartmentScope.department_id==Department.id).where(
        Department.organization_id==org.id,DepartmentScope.period_id==period.id,DepartmentScope.status!='excluded')
        .order_by(Department.id)).all()
    scopes=[None]+[d.id for d in deps]
    existing=db.scalars(select(ARDocument).where(ARDocument.organization_id==org.id,ARDocument.period_id==period.id)).all()
    existing_scopes={d.scope for d in existing}
    result=list(existing)
    previous_period=db.scalar(select(ReportingPeriod).where(ReportingPeriod.year==period.year-1))
    created_ids=[]
    section_definitions = db.scalars(select(ARSectionDefinition).where(
        ARSectionDefinition.version == version).order_by(ARSectionDefinition.position)).all()
    definitions_by_kind = {kind: [definition for definition in section_definitions
        if definition.applies_to in {'both', kind}] for kind in ('birim', 'idare')}
    for dep_id in scopes:
        scope=f'birim:{dep_id}' if dep_id else 'idare'
        if scope in existing_scopes:
            continue
        doc=ARDocument(organization_id=org.id,period_id=period.id,department_id=dep_id,scope=scope,
            definition_version=version,created_by=user.id,revision=0)
        db.add(doc);db.flush()
        created_ids.append(doc.id)
        previous=None
        previous_approval=None
        if copy_previous and previous_period:
            previous=db.scalar(select(ARDocumentFreeze).join(ARDocument,ARDocument.id==ARDocumentFreeze.document_id).where(
                ARDocument.organization_id==org.id,ARDocument.period_id==previous_period.id,ARDocument.scope==scope)
                .order_by(ARDocumentFreeze.version.desc()).limit(1))
            if dep_id and not previous:
                from .ar_unit_workflow_service import latest
                prior_doc=db.scalar(select(ARDocument).where(ARDocument.organization_id==org.id,
                    ARDocument.period_id==previous_period.id,ARDocument.scope==scope))
                previous_approval=latest(db,prior_doc,'approve') if prior_doc else None
        prior={}
        if previous:
            if digest(previous.payload_json)!=previous.sha256:
                fail('Önceki yılın onaylı kopyası doğrulanamadı. Sistem sorumlusuyla iletişime geçin.',409)
            prior=json.loads(previous.payload_json,parse_float=Decimal)
        elif previous_approval:
            from .ar_unit_workflow_service import verified_payload
            prior=verified_payload(previous_approval)
        content_rows = []
        for definition in definitions_by_kind['birim' if dep_id else 'idare']:
            old=next((s for s in prior.get('sections',[]) if s['code']==definition.code),None)
            copied=bool(old and definition.code!=CORE)
            content_rows.append(dict(document_id=doc.id,definition_id=definition.id,
                blocks_json=canonical(old['blocks']) if copied else '[]',status='draft' if copied else 'empty',
                reason=old['reason'] if copied else '',copied_from_id=previous.id if copied and previous else None,
                copied_from_approval_id=previous_approval.id if copied and previous_approval else None,
                copied_needs_review=copied,edited_by=user.id if copied else None,edited_at=datetime.now(UTC) if copied else None))
        if content_rows:
            db.execute(insert(ARSectionContent), content_rows, execution_options={'render_nulls': True})
        from .activity_financial_service import seed_statements
        seed_statements(db,doc)
        if dep_id:
            for kind,table in prior.get('resources',{}).items():
                for i,row in enumerate(table['rows']):
                    db.add(ARResourceRow(document_id=doc.id,table_kind=kind,position=i,
                        **{k:row.get(k) for k in RESOURCE_FIELDS}))
        event(db,user,doc,'','create',None,{'copied_from_id':previous.id if previous else None,
            'copied_from_approval_id':previous_approval.id if previous_approval else None})
        result.append(doc)
    db.flush()
    from .ar_typeset_keys import save_section_keys
    for content in db.scalars(select(ARSectionContent).where(ARSectionContent.document_id.in_(created_ids))):
        if any(b['type']=='table' for b in json.loads(content.blocks_json)):
            save_section_keys(db,content,json.loads(content.blocks_json))
    return result


def validate_blocks(blocks):
    if not isinstance(blocks,list) or len(blocks)>500 or len(canonical(blocks))>200000:
        fail('Bölüm metni çok uzun veya biçimi geçersiz. En fazla 500 paragraf, liste ya da tablo kullanın.')
    for block in blocks:
        if not isinstance(block,dict):
            fail('Bölüm içeriği okunamadı. Paragraf, liste veya tablo seçerek yeniden kaydedin.')
        kind=block.get('type')
        if kind=='paragraph' and set(block)=={'type','text'} and isinstance(block['text'],str):
            continue
        if kind=='bullets' and set(block)=={'type','items'} and isinstance(block['items'],list) and all(isinstance(x,str) for x in block['items']):
            continue
        if kind=='table' and set(block)=={'type','rows'} and isinstance(block['rows'],list) and block['rows']:
            rows=block['rows']
            if all(isinstance(row,list) and 0<len(row)==len(rows[0])<=30 and all(isinstance(x,str) for x in row) for row in rows):
                continue
        fail('Bölüm içeriğinin biçimi geçersiz. Paragraf, madde listesi veya eşit sütunlu basit tablo kullanın.')
    return blocks


def section_pair(db,doc,code):
    for definition in definitions(db,doc):
        if definition.code==code:
            content=db.scalar(select(ARSectionContent).where(ARSectionContent.document_id==doc.id,ARSectionContent.definition_id==definition.id))
            return definition,content
    fail('Bölüm bu raporda bulunamadı. EK-1 listesinden geçerli bir bölüm seçin.',404)


def content_data(content):
    return {'blocks':json.loads(content.blocks_json),'status':content.status,'reason':content.reason,
        'copied_from_id':content.copied_from_id,'copied_from_approval_id':content.copied_from_approval_id,
        'copied_needs_review':content.copied_needs_review,
        'edited_by':content.edited_by,'edited_at':content.edited_at.isoformat() if content.edited_at else None}


def save_section(db,user,document_id,code,blocks,status,reason,expected_revision,table_keys=None):
    doc=document(db,user,document_id)
    if code == 'EKLER':
        from .assurance_service import LOCK_ERROR
        fail(LOCK_ERROR)
    definition,content=section_pair(db,doc,code)
    writable(db,user,doc,expected_revision,definition)
    validate_blocks(blocks)
    reason=reason.strip()
    if status not in STATUSES or (status=='not_applicable' and not reason):
        fail(f'{definition.title}: Uygulanamaz durumu için gerekçe yazın ve geçerli bir durum seçin.')
    if len(reason)>10000:
        fail(f'{definition.title}: Gerekçe çok uzun. En fazla 10.000 karakter kullanın.')
    if status=='empty' and blocks:
        fail(f'{definition.title}: İçerik var. Taslak veya Hazır durumunu seçin.')
    has_plan = False
    if not doc.department_id and code == 'III.B.3':
        from .strategic_plan import latest
        has_plan = latest(db, doc, 'sp_import') is not None
        if has_plan and status in {'empty', 'not_applicable'}:
            fail('III.B.3 için gösterge tablosu yüklendi. Taslak veya Hazır durumunu seçin.')
    if status=='ready' and not has_plan and not has_text(blocks) and not has_resources(db,doc,code):
        fail(f'{definition.title}: Hazır işaretlemek için metin veya kaynak tablosu girin; uygulanmıyorsa gerekçe yazın.')
    before=content_data(content)
    from .ar_typeset_keys import save_section_keys
    save_section_keys(db,content,blocks,table_keys)
    content.blocks_json=canonical(blocks);content.status=status;content.reason=reason
    content.copied_needs_review=bool((content.copied_from_id or content.copied_from_approval_id) and status not in {'ready','not_applicable'})
    content.edited_by=user.id;content.edited_at=datetime.now(UTC)
    doc.revision+=1
    event(db,user,doc,code,'section_save',before,content_data(content))
    db.flush()
    return doc


def has_text(blocks):
    return any(b.get('text','').strip() or any(x.strip() for x in b.get('items',[])) or
        any(x.strip() for row in b.get('rows',[]) for x in row) for b in blocks)


def row_data(row):
    return {k:getattr(row,k) for k in RESOURCE_FIELDS if k != 'vacant_count' or row.table_kind == 'staffing'}


def resource_total(rows, field):
    known = [row[field] for row in rows if row[field] is not None]
    return {'value': sum(known) if known else None, 'missing': len(rows) - len(known)}


def resources(db,doc):
    docs=[doc] if doc.department_id else []
    result={k:{'section_code':v[0],'title':v[1],'columns':v[2],'rows':[],'totals':{},'source_documents':[]} for k,v in TABLES.items()}
    # Capture the layout with the facts. Pre-guide approvals retain their original columns.
    for kind in ('employment', 'education', 'gender', 'age', 'service_years'):
        result[kind]['layout'] = 'distribution'
    for kind in ('staffing', 'vehicles', 'software'):
        result[kind]['layout'] = kind
    for kind in ('age', 'service_years'):
        result[kind]['category_order'] = CATEGORY_OPTIONS[kind].copy()
    if not doc.department_id:
        from .ar_unit_workflow_service import approved_sources
        approved,_=approved_sources(db,doc)
        for approval,payload in approved:
            for kind,table in result.items():
                if kind not in payload['resources']:
                    continue
                table['rows'].extend(payload['resources'][kind]['rows'])
                table['source_documents'].append({'id':approval.document_id,'revision':payload['revision'],
                    'approval_id':approval.id,'sha256':approval.sha256})
        docs=[]
    for source in docs:
        from .listing_memo import memo
        rows=memo(db,('resource_rows',source.id),lambda:db.scalars(select(ARResourceRow).where(ARResourceRow.document_id==source.id).order_by(ARResourceRow.table_kind,ARResourceRow.position,ARResourceRow.id)).all())
        for row in rows:
            result[row.table_kind]['rows'].append({**row_data(row),'department_id':source.department_id,
                'department':period_name(db,doc.period_id,db.get(Department,source.department_id))})
        for table in result.values():
            table['source_documents'].append({'id':source.id,'revision':source.revision})
    for kind,table in result.items():
        columns = dict(table['columns'])
        for field in RESOURCE_NUMBERS:
            if field in columns:
                table['totals'][field] = resource_total(table['rows'], field)
        if 'count' not in columns:
            continue
        groups = {}
        for row in table['rows']:
            groups.setdefault((row['category'], row['ownership']), []).append(row)
        table['groups'] = []
        for (category, ownership), rows in groups.items():
            count = resource_total(rows, 'count')
            group = dict(category=category, ownership=ownership, count=count['value'], missing=count['missing'])
            if kind == 'staffing':
                vacant = resource_total(rows, 'vacant_count')
                group.update(vacant_count=vacant['value'], vacant_missing=vacant['missing'])
            table['groups'].append(group)
    return result


def has_resources(db,doc,code):
    return any(table['rows'] for kind,table in resources(db,doc).items() if TABLES[kind][0]==code)


def normalize_rows(kind,rows):
    if kind not in TABLES or not isinstance(rows,list) or len(rows)>2000:
        fail('Kaynak tablosu geçersiz veya çok uzun. Geçerli bir tablo ve en fazla 2.000 satır kullanın.')
    allowed=dict(TABLES[kind][2])
    result=[]
    for i,row in enumerate(rows,1):
        if not isinstance(row,dict) or set(row)-set(allowed)-{'stable_key'}:
            fail(f'{TABLES[kind][1]}, {i}. satır: Sütunlar geçersiz. Tablodaki alanları kullanın.')
        item={key:None if key in RESOURCE_NUMBERS else '' for key in RESOURCE_FIELDS}
        for key,label in allowed.items():
            value=row.get(key)
            if kind=='software' and key=='category' and value is None:
                value=''
            if key in RESOURCE_NUMBERS:
                if value is None:
                    item[key]=None;continue
                if isinstance(value,bool) or not isinstance(value,(int,float,Decimal)):
                    fail(f'{TABLES[kind][1]}, {i}. satır, {label}: Sayı girin veya alanı boş bırakın.')
                try:
                    number=Decimal(str(value))
                    limit, step = (Decimal('1e15'), Decimal('.01')) if key=='area' else (2147483648, Decimal(1))
                    if not number.is_finite() or not 0 <= number < limit or number != number.quantize(step):
                        raise ValueError()
                except (InvalidOperation,ValueError):
                    fail(f'{TABLES[kind][1]}, {i}. satır, {label}: Negatif olmayan geçerli bir sayı girin.')
                item[key]=int(number) if key!='area' else number
            else:
                if not isinstance(value,str) or len(value)>2000:
                    fail(f'{TABLES[kind][1]}, {i}. satır, {label}: En fazla 2.000 karakter metin girin.')
                item[key]=value.strip()
        if kind in CATEGORY_OPTIONS and item['category'] not in CATEGORY_OPTIONS[kind]:
            if kind != 'software' or item['category']:
                fail(f"{TABLES[kind][1]}, {i}. satır, {allowed['category']}: Listeden geçerli bir değer seçin.")
        if kind=='software' and not item['name']:
            fail(f'Yazılım ve Sistemler, {i}. satır: Yazılım adını girin.')
        if kind in {'buildings','vehicles'} and item['ownership'] not in (['mülk','kira','tahsis'] if kind=='buildings' else ['mülk','kira']):
            fail(f'{TABLES[kind][1]}, {i}. satır: Geçerli mülkiyet türünü seçin.')
        if not (item['category'] or item['name']):
            fail(f'{TABLES[kind][1]}, {i}. satır: Ad veya tür alanını doldurun.')
        result.append(item)
    return result


def save_resources(db,user,document_id,kind,rows,expected_revision):
    doc=document(db,user,document_id)
    if not doc.department_id:
        fail('İdare kaynakları müdürlüklerden hesaplanır. İlgili birim raporundaki kaynak tablosunu düzenleyin.',403)
    if kind not in TABLES:
        fail('Kaynak tablosu bulunamadı. Bölüm listesinden geçerli bir tablo seçin.',404)
    code=TABLES[kind][0]
    definition,content=section_pair(db,doc,code)
    writable(db,user,doc,expected_revision,definition)
    normalized=normalize_rows(kind,rows)
    existing=db.scalars(select(ARResourceRow).where(ARResourceRow.document_id==doc.id,ARResourceRow.table_kind==kind)).all()
    before=[row_data(r) for r in existing]
    from .ar_typeset_keys import match_rows,fingerprint
    incoming=[{**row,**({'stable_key':raw['stable_key']} if 'stable_key' in raw else {})} for row,raw in zip(normalized,rows)]
    def values(row):
        return fingerprint({k:(row.get(k) if isinstance(row,dict) else getattr(row,k)) for k in RESOURCE_FIELDS})
    matched,removed=match_rows(existing,incoming,values)
    for row in removed:db.delete(row)
    for i,(values,row) in enumerate(zip(normalized,matched)):
        if row is None:
            row=ARResourceRow(document_id=doc.id,table_kind=kind,position=i)
            db.add(row)
        for key,value in values.items():setattr(row,key,value)
        row.position=i
    content.status='draft';content.edited_by=user.id;content.edited_at=datetime.now(UTC)
    doc.revision+=1
    event(db,user,doc,code,'resource_save',{'table':kind,'rows':before},{'table':kind,'rows':normalized})
    db.flush()
    return doc


def prefetch_listing(db, docs):
    """CIV-225: load each per-document table once for the whole listing.

    Fills the listing memo under the same keys (and in the same row order)
    that the per-document helpers use, so report_data reads from memory.
    """
    from sqlalchemy import func, tuple_
    from .listing_memo import KEY, prefill
    from .models import ARFinancialEntry, ARUnitTable, ARUnitPhoto, ARUnitPhotoRemoval, ARUnitWorkflowEvent
    from .assurance_models import AssuranceStatement
    ids=[d.id for d in docs]
    if KEY not in db.info or not ids:return
    def grouped(rows,key=lambda r:r.document_id):
        out={i:[] for i in ids}
        for row in rows:out[key(row)].append(row)
        return out
    values={}
    newest=select(ARDocumentFreeze.document_id,func.max(ARDocumentFreeze.version)).where(
        ARDocumentFreeze.document_id.in_(ids)).group_by(ARDocumentFreeze.document_id)
    freezes={f.document_id:f for f in db.scalars(select(ARDocumentFreeze).where(
        tuple_(ARDocumentFreeze.document_id,ARDocumentFreeze.version).in_(newest)))}
    values.update({('latest_freeze',i):freezes.get(i) for i in ids})
    for i,rows in grouped(db.scalars(select(ARUnitWorkflowEvent).where(ARUnitWorkflowEvent.document_id.in_(ids))
                                     .order_by(ARUnitWorkflowEvent.id))).items():
        values[('workflow_events',i)]=rows
    for i,rows in grouped(db.scalars(select(ARResourceRow).where(ARResourceRow.document_id.in_(ids))
            .order_by(ARResourceRow.document_id,ARResourceRow.table_kind,ARResourceRow.position,ARResourceRow.id))).items():
        values[('resource_rows',i)]=rows
    for i,rows in grouped(db.scalars(select(ARSectionContent).where(ARSectionContent.document_id.in_(ids)))).items():
        values[('section_contents',i)]=rows
    for i,rows in grouped(db.scalars(select(AssuranceStatement).where(AssuranceStatement.document_id.in_(ids)))).items():
        values[('assurance_statements',i)]=rows
    for i,rows in grouped(db.scalars(select(ARUnitPhoto).where(ARUnitPhoto.document_id.in_(ids),
            ~select(ARUnitPhotoRemoval.id).where(ARUnitPhotoRemoval.photo_id==ARUnitPhoto.id).exists()))).items():
        values[('unit_photos',i)]=rows
    for i,rows in grouped(db.scalars(select(ARUnitTable).where(ARUnitTable.document_id.in_(ids)))).items():
        values[('unit_tables',i)]={t.kind:t for t in rows}
    entries={i:{} for i in ids}
    for row in db.scalars(select(ARFinancialEntry).where(ARFinancialEntry.document_id.in_(ids))
                          .order_by(ARFinancialEntry.document_id,ARFinancialEntry.kind,ARFinancialEntry.position)):
        entries[row.document_id].setdefault(row.kind,[]).append(row.payload_json)
    values.update({('financial_entries',i):entries[i] for i in ids})
    prefill(db,values)


def core_rows(db,revision_id,period_id):
    """(item, binding, definition, latest actual, direction) for a whole report revision."""
    from sqlalchemy import func, tuple_
    from .models import IndicatorDirection
    pairs=db.execute(select(ReportIndicator,PublicationIndicatorBinding).join(PublicationIndicatorBinding,
        PublicationIndicatorBinding.id==ReportIndicator.publication_binding_id)
        .where(ReportIndicator.report_revision_id==revision_id).order_by(ReportIndicator.id)).all()
    if not pairs:return []
    ids=[i.id for i,_ in pairs]
    newest=select(ActualRevision.report_indicator_id,func.max(ActualRevision.revision)).where(
        ActualRevision.report_indicator_id.in_(ids)).group_by(ActualRevision.report_indicator_id)
    latest={a.report_indicator_id:a for a in db.scalars(select(ActualRevision).where(
        tuple_(ActualRevision.report_indicator_id,ActualRevision.revision).in_(newest)))}
    definitions={d.id:d for d in db.scalars(select(IndicatorDefinitionRevision).where(
        IndicatorDefinitionRevision.id.in_({b.definition_revision_id for _,b in pairs})))}
    directions={}
    for row in db.execute(select(IndicatorDirection.indicator_id,IndicatorDirection.direction).where(
            IndicatorDirection.period_id==period_id,
            IndicatorDirection.indicator_id.in_({d.indicator_id for d in definitions.values()}))
            .order_by(IndicatorDirection.id.desc())):
        directions.setdefault(row.indicator_id,row.direction)
    return [(i,b,definitions[b.definition_revision_id],latest.get(i.id),
             directions.get(definitions[b.definition_revision_id].indicator_id) or 'higher') for i,b in pairs]


def year_end_estimate(data,latest):
    """Strateji (Ali, 25.12.2026): the Strateji Excel is the basis of the year-end
    estimate. Strateji enters every 2026 actual (D-479), by that workbook or on
    screen, so a pinned estimate wins and otherwise the verified actual is shown."""
    if data.get('year_end_estimate') is not None:
        return data.get('year_end_estimate')
    return latest.value if latest and latest.state=='verified' else None


def subprogram_info(db,subprogram_id):
    from .listing_memo import memo
    from .models import SubProgram
    def load():
        sub=db.get(SubProgram,subprogram_id) if subprogram_id else None
        if not sub:return {'program':'','subprogram':'','goal':''}
        return {'program':sub.program.name if sub.program else '','subprogram':sub.name,'goal':sub.goal or ''}
    return memo(db,('subprogram_info',subprogram_id),load)


def core_summary(db,doc):
    from .activity_contract_service import indicator_direction
    from .listing_memo import memo
    def load():
        report=db.scalar(select(ActivityReport).where(ActivityReport.organization_id==doc.organization_id,ActivityReport.period_id==doc.period_id))
        return report,(db.scalar(select(ActivityReportRevision).where(ActivityReportRevision.report_id==report.id,
            ActivityReportRevision.revision==report.current_revision)) if report else None)
    report,revision=memo(db,('core_report',doc.organization_id,doc.period_id),load)
    if not report:
        return {'status':'empty','total':0,'verified':0,'link':'/activity-reports','message':'Gösterge raporu henüz oluşturulmadı. Gerçekleşme ekranında raporu oluşturun.'}
    if not revision:
        return {'status':'empty','total':0,'verified':0,'link':'/activity-reports','message':'Güncel gösterge revizyonu bulunamadı. Gerçekleşme raporunu kontrol edin.'}
    from .listing_memo import KEY
    if KEY in db.info:
        # CIV-225: the listing reads every directorate's indicator rows in four queries.
        rows=[r for r in memo(db,('core_rows',revision.id),lambda:core_rows(db,revision.id,doc.period_id))
              if not doc.department_id or r[1].department_id==doc.department_id]
    else:
        query=select(ReportIndicator).join(PublicationIndicatorBinding,PublicationIndicatorBinding.id==ReportIndicator.publication_binding_id).where(ReportIndicator.report_revision_id==revision.id)
        if doc.department_id:
            query=query.where(PublicationIndicatorBinding.department_id==doc.department_id)
        rows=[]
        for item in db.scalars(query.order_by(ReportIndicator.id)).all():
            latest=db.scalar(select(ActualRevision).where(ActualRevision.report_indicator_id==item.id).order_by(ActualRevision.revision.desc()).limit(1))
            binding=db.get(PublicationIndicatorBinding,item.publication_binding_id)
            definition=db.get(IndicatorDefinitionRevision,binding.definition_revision_id)
            rows.append((item,binding,definition,latest,indicator_direction(db,definition.indicator_id,doc.period_id)))
    items=[r[0] for r in rows];verified=0;indicators=[]
    for item,binding,definition,latest,direction in rows:
        verified+=bool(latest and latest.state=='verified' and json.loads(latest.evidence_json))
        if digest(definition.definition_json)!=definition.sha256:
            fail('Gösterge tanımı doğrulanamadı. Strateji ile gösterge raporunu kontrol edin.',409)
        data=json.loads(definition.definition_json)
        sub=subprogram_info(db,data.get('subprogram_id'))
        indicators.append({'name':data['name'],'unit':data.get('unit'),'targets':data.get('targets',[]),
            # CIV-229: Bakanlık izleme formu grouping; 2026 is the first program-budget
            # year, so the previous-period actual stays empty (kılavuz 23.12.2026).
            'program':sub['program'],'subprogram':sub['subprogram'],'subprogram_goal':sub['goal'],
            'previous_actual':None,'year_end_estimate':year_end_estimate(data,latest),
            'direction':direction,
            'data_source':data.get('data_source',''), 'actual':latest.value if latest else None,
            'actual_state':latest.state if latest else 'missing','raw_text':latest.raw_text if latest else '',
            'evidence':json.loads(latest.evidence_json) if latest else [],
            'explanation':latest.explanation if latest else '',
            'deviation':json.loads(latest.deviation_json) if latest else {}})
    return {'revision_id':revision.id,'status':'ready' if items and verified==len(items) else 'draft',
        'total':len(items),'verified':verified,'indicators':indicators,'link':f'/activity-reports/revisions/{revision.id}',
        'message':f'{len(items)} göstergenin {verified} tanesinde doğrulanmış, kaynaklı gerçekleşme var.'}


@structure_read_scope
def report_data(db,user,document_id,use_freeze=True,version=None,include_typeset=False):
    doc=document(db,user,document_id)
    freeze=latest_release(db,doc,version) if version is not None else frozen(db,doc)
    if version is not None and not freeze:
        raise pp_error(404,'Faaliyet raporu sürümü bulunamadı. Sürüm geçmişinden mevcut bir sürüm seçin.','version')
    if freeze and use_freeze:
        if digest(freeze.payload_json)!=freeze.sha256:
            fail('Onaylı faaliyet raporu kopyası doğrulanamadı. Sistem sorumlusuyla iletişime geçin.',409)
        result=json.loads(freeze.payload_json,parse_float=Decimal)
        if not include_typeset:result.pop('_typeset',None)
        result.update(frozen=True,sha256=freeze.sha256)
        # Presentation metadata for pre-CIV-046 freezes; never replace stored facts.
        for kind, table in result.get('resources',{}).items():
            if kind in TABLES:table.setdefault('section_code',TABLES[kind][0])
        from .assurance_service import slot
        for row in result['sections']:
            if row['code'] == 'EKLER': slot(db,doc,row,frozen=True)
        result.update(release_history(db,doc),release_version=freeze.version,revision=doc.revision)
        if not doc.department_id and user.role != 'strategy':
            result.pop('unit_tables', None)
            result.pop('strategic_plan', None)
        return result
    if doc.department_id and use_freeze:
        from .ar_unit_workflow_service import latest, verified_payload, view
        current=latest(db,doc)
        if current and current.to_status in {'submitted','approved'}:
            result=verified_payload(current)
            if not include_typeset:result.pop('_typeset',None)
            result.update(revision=doc.revision,workflow=view(db,doc),frozen=current.to_status=='approved')
            if current.to_status=='approved':result['sha256']=current.sha256
            return result
    core=core_summary(db,doc) if doc.department_id else {}
    result={'id':doc.id,'organization_id':doc.organization_id,'period_id':doc.period_id,
        'year':db.get(ReportingPeriod,doc.period_id).year,'organization':db.get(Organization,doc.organization_id).name,
        'scope':doc.scope,'department_id':doc.department_id,
        'department':period_name(db,doc.period_id,db.get(Department,doc.department_id)) if doc.department_id else 'İdare',
        'definition_version':doc.definition_version,'revision':doc.revision,'frozen':False,
        'sections':[],'resources':resources(db,doc),'core':core}
    if doc.department_id:
        from .ar_unit_workflow_service import view
        result['workflow']=view(db,doc)
    else:
        from .ar_unit_workflow_service import approved_sources
        approved,missing_units=approved_sources(db,doc)
        result['unit_manifest']=[{'document_id':a.document_id,'approval_id':a.id,'sha256':a.sha256,
            'revision':p['revision'],'department_id':p['department_id'],'department':p['department']} for a,p in approved]
        result['missing_units']=missing_units
        indicators=[i for _,p in approved for i in p['core'].get('indicators',[])]
        core={'status':'ready' if approved and not missing_units and all(p['core']['status']=='ready' for _,p in approved) else 'empty',
            'total':sum(p['core']['total'] for _,p in approved),'verified':sum(p['core']['verified'] for _,p in approved),
            'indicators':indicators,'link':'/activity-reports',
            'message':'Gösterge sonuçları onaylı birim sürümlerinden alınır. Eksik birimlerin onayını tamamlayın.'}
        result['core']=core
        if user.role == 'strategy':
            from .strategic_plan import report_plan
            plan = report_plan(db, doc, approved)
            if plan:
                result['strategic_plan'] = plan
    from .activity_financial_service import financial_data, has_slot_data
    result['financial']=financial_data(db,doc)
    from .ar_unit_tables_service import report_data as unit_tables_data
    if doc.department_id or user.role == 'strategy':
        result['unit_tables']=unit_tables_data(db,doc)
    from .listing_memo import memo
    contents={c.definition_id:c for c in memo(db,('section_contents',doc.id),lambda:db.scalars(select(ARSectionContent).where(ARSectionContent.document_id==doc.id)).all())}
    for definition in definitions(db,doc):
        content=contents[definition.id]
        row={'code':definition.code,'title':definition.title,'position':definition.position,
            'parent_id':definition.parent_id,'depth':definition.code.count('.'),
            'owner':owner(definition,doc),'content_kind':definition.content_kind,**content_data(content)}
        missing=[]
        warnings=list(result['financial']['warnings'].get(definition.code,[]))
        if definition.code==CORE:
            row['status']=core['status']
            if core['status']!='ready':missing.append(core['message'])
        else:
            # D-367: the directorate cannot complete centrally owned content.
            # Keep its open content in the existing finance warning channel.
            content_issues=[]
            if content.status in {'empty','draft'}:content_issues.append('Bölüm içeriğini gözden geçirip Hazır veya gerekçeli Uygulanamaz seçin.')
            if content.copied_needs_review:content_issues.append('Geçen yıldan kopyalandı — gözden geçirin')
            if doc.department_id and row['owner']=='finance':
                warnings.extend('Mali Hizmetler: '+issue+' Bu içerik birim raporunun gönderimini engellemez, Mali Hizmetler\'e bildirin.' for issue in content_issues)
            else:missing+=content_issues
        if content.status!='not_applicable' or has_slot_data(result['financial'],definition.code):
            missing+=result['financial']['missing'].get(definition.code,[])
        row['missing']=missing
        row['warnings']=warnings
        row['editor_name']=db.get(User,content.edited_by).full_name if content.edited_by else '—'
        if definition.code == 'EKLER':
            from .assurance_service import slot
            slot(db,doc,row)
        result['sections'].append(row)
    if use_freeze:result.update(release_history(db,doc))
    if include_typeset:
        from .ar_typeset_source import enrich
        enrich(db,doc,result)
    return result


def freeze_document(db,user,document_id,expected_revision):
    doc=document(db,user,document_id)
    if doc.department_id:
        from .ar_unit_workflow_service import transition
        return transition(db,user,document_id,'approve',expected_revision)
    if user.role!='strategy':
        fail('Faaliyet raporu içeriğini Strateji onaylayabilir. Strateji ile iletişime geçin.',403)
    writable(db,user,doc,expected_revision)
    previous=latest_release(db,doc)
    payload=report_data(db,user,doc.id,use_freeze=False,include_typeset=True)
    from .ar_typeset_source import require_keys
    require_keys(payload)
    if payload['missing_units']:
        raise pp_error(409,'İdare faaliyet raporu dondurulamadı. Onaylı birim sürümü eksik: '+
            '; '.join(u['department'] for u in payload['missing_units'])+'. Birim raporlarını gönderip bağımsız onayını tamamlayın.','unit_versions')
    from .ar_unit_workflow_service import completeness
    missing=completeness(payload)
    if missing:
        raise pp_error(409,'İçerik onaylanmadı. Şu bölümleri tamamlayın: '+'; '.join(missing),'sections')
    # Every release advances the edit token, including the first freeze: a
    # waiting request read while draft must not reopen a newly frozen release.
    doc.revision+=1
    payload['revision']=doc.revision
    db.flush()
    text=numeric_canonical(payload)
    freeze=ARDocumentFreeze(document_id=doc.id,version=previous.version+1 if previous else 1,
        payload_json=text,sha256=digest(text),created_by=user.id)
    db.add(freeze)
    event(db,user,doc,'','freeze',None,{'sha256':freeze.sha256})
    db.flush()
    return freeze


def numeric_canonical(value):
    # Resource quantities remain JSON numbers in the frozen, renderable payload.
    # Decimal area is bounded to 2 places / < 1e15, so a decimal token is exact.
    if isinstance(value,Decimal):return format(value,'f')
    if isinstance(value,dict):return '{'+','.join(json.dumps(k,ensure_ascii=False)+':'+numeric_canonical(value[k]) for k in sorted(value))+'}'
    if isinstance(value,(list,tuple)):return '['+','.join(numeric_canonical(v) for v in value)+']'
    return json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False)
