"""Both migrations must preserve resource facts, keys, and freeze guards."""
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError

from test_civ219_photo_removal_migration import migrate, seed

PARENT = 'c219b1c2d3e4'
REVISION = 'c230a1b2c3d4'


@pytest.mark.postgres
def test_postgres_resource_migration(postgres_templates):
    with postgres_templates.clone(PARENT) as engine:
        with engine.begin() as conn:
            # A database need not use PostgreSQL's default generated name.
            conn.exec_driver_sql('ALTER TABLE ar_resource_rows RENAME CONSTRAINT '
                                 'ar_resource_rows_table_kind_check TO custom_resource_check')
        roundtrip(engine)


def test_sqlite_resource_migration(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'resources.db'}")
    try:
        result = migrate(str(engine.url), 'upgrade', PARENT)
        assert result.returncode == 0, result.stderr
        roundtrip(engine)
    finally:
        engine.dispose()


def roundtrip(engine):
    url = engine.url.render_as_string(hide_password=False)
    with engine.begin() as conn:
        seed(conn)
        conn.exec_driver_sql("""INSERT INTO ar_resource_rows
            (document_id,table_kind,position,name,category,address,purpose,ownership,count)
            VALUES (1,'hardware',0,'','Telefon','','','',0)""")
        conn.exec_driver_sql("INSERT INTO ar_document_freezes(document_id,payload_json,sha256,created_by) "
                             "VALUES (1,'{}','hash',1)")
        original = conn.exec_driver_sql('SELECT * FROM ar_resource_rows').mappings().one()
    for action, revision in [('upgrade', REVISION), ('downgrade', PARENT), ('upgrade', REVISION)]:
        result = migrate(url, action, revision)
        assert result.returncode == 0, result.stderr
        with engine.connect() as conn:
            current = conn.exec_driver_sql('SELECT * FROM ar_resource_rows').mappings().one()
            assert current == ({**original, 'vacant_count': None} if action == 'upgrade' else original)
        checks = inspect(engine).get_check_constraints('ar_resource_rows')
        kinds = [check for check in checks if 'table_kind' in check['sqltext']]
        assert len(kinds) == 1
        if action == 'upgrade':
            assert kinds[0]['name'] == 'ck_ar_resource_rows_table_kind'
        else:
            assert 'staffing' not in kinds[0]['sqltext']
        for statement in ['UPDATE ar_resource_rows SET count=8', 'DELETE FROM ar_resource_rows',
                          'INSERT INTO ar_resource_rows(document_id,table_kind,position,name,category,address,purpose,ownership) '
                          "VALUES (1,'hardware',1,'','PC','','','')"]:
            with pytest.raises(DBAPIError, match='değiştirilemez'):
                with engine.begin() as conn:
                    conn.exec_driver_sql(statement)

    insert = text("""INSERT INTO ar_resource_rows
        (document_id,table_kind,position,name,category,address,purpose,ownership,count,vacant_count)
        VALUES (2,:kind,0,'',:category,'','','',3,:vacant)""")
    for kind, vacant in [('unknown', None), ('staffing', -1)]:
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(insert, dict(kind=kind, category='Memur', vacant=vacant))
    with engine.begin() as conn:
        for kind, category, vacant in [('staffing','Memur',4), ('age','46-50',None), ('service_years','0-5',None)]:
            conn.execute(insert, dict(kind=kind, category=category, vacant=vacant))
    result = migrate(url, 'downgrade', PARENT)
    assert result.returncode != 0 and 'Veriyi koruyan' in result.stderr
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one() == REVISION
        assert conn.exec_driver_sql('SELECT count(*), sum(vacant_count) FROM ar_resource_rows').one() == (4, 4)
