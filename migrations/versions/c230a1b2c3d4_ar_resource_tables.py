"""CIV-230: ministry staffing and personnel distributions."""
from alembic import op
import sqlalchemy as sa

revision = 'c230a1b2c3d4'
down_revision = 'c219b1c2d3e4'
branch_labels = None
depends_on = None

TABLE = 'ar_resource_rows'
KIND = 'ck_ar_resource_rows_table_kind'
VACANT = 'ck_ar_resource_rows_vacant_count'
OLD = "'employment','education','gender','buildings','vehicles','hardware','software'"
NEW = OLD + ",'staffing','age','service_years'"


def change(upgrading):
    bind = op.get_bind()
    postgres = bind.dialect.name == 'postgresql'
    if postgres:
        op.execute('LOCK TABLE ar_resource_rows IN ACCESS EXCLUSIVE MODE')
    if not upgrading and bind.execute(sa.text("""
        SELECT 1 FROM ar_resource_rows
        WHERE table_kind IN ('staffing','age','service_years') OR vacant_count IS NOT NULL
        LIMIT 1
    """)).first():
        raise RuntimeError('Yeni personel tablosu verisi var. Veriyi koruyan bir geçiş hazırlamadan sürüm düşürülemez.')

    triggers = []
    checks = []
    if postgres:
        # c037 left the name to PostgreSQL. Resolve by relation and column.
        old_name = bind.execute(sa.text("""
            SELECT c.conname FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND c.conkey = ARRAY[a.attnum]
            WHERE c.conrelid = 'ar_resource_rows'::regclass AND c.contype = 'c'
              AND a.attname = 'table_kind'
        """)).scalar_one()
    else:
        triggers = bind.execute(sa.text("""
            SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='ar_resource_rows'
        """)).scalars().all()
        # Like c086, restore unnamed checks omitted by SQLite batch reflection.
        checks = [sa.CheckConstraint(c['sqltext']) for c in sa.inspect(bind).get_check_constraints(TABLE)
                  if not c['name'] and 'table_kind' not in c['sqltext']]
        if not upgrading:
            checks.append(sa.CheckConstraint(f'table_kind IN ({OLD})'))

    with op.batch_alter_table(TABLE, table_args=tuple(checks)) as batch:
        if postgres or not upgrading:
            batch.drop_constraint(old_name if postgres else KIND, type_='check')
        if upgrading:
            batch.add_column(sa.Column('vacant_count', sa.Integer(), nullable=True))
            batch.create_check_constraint(KIND, f'table_kind IN ({NEW})')
            batch.create_check_constraint(VACANT, 'vacant_count IS NULL OR vacant_count >= 0')
        else:
            batch.drop_constraint(VACANT, type_='check')
            batch.drop_column('vacant_count')
            if postgres:
                batch.create_check_constraint(None, f'table_kind IN ({OLD})')
    for trigger in triggers:
        bind.exec_driver_sql(trigger)


def upgrade():
    change(True)


def downgrade():
    change(False)
