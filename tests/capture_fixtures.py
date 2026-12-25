import json
from core.field_tag_lookup import parse_field_tag_response


def tag_payload(*, entry=1, plan=1, row=None, number='A1', name='', population_id=1,
                group='群体甲', code=None, ck=False):
    return dict(schema_version=2, code=code or f'P{entry}', planting_entry_id=entry,
        planting_plan_id=plan, current_material_no='CK' if ck else number,
        row_no=str(row if row is not None else entry), year=2026, location='鸡泽', is_ck=ck,
        entry_type='ck' if ck else 'accession',
        global_material=None if ck else {'id':'00000000-0000-4000-8000-000000000001','name':name,'is_active':True},
        membership={'id':population_id,'accession_no':number,'population_id':population_id,'is_active':True} if population_id is not None and not ck else None,
        planting_population={'id':population_id,'name':group,'display':group,'is_active':True} if population_id is not None else None,
        section={'id':population_id or 99,'label':group,'replicate':None,'description':''},
        source_reference={'legacy_accession_id':99,'confirmed_accession_id':None,'basis':''},
        photographer={'id':1,'display_name':'张三'},
        material={'id':99,'accession_no':'旧编号','name':'旧备注'}, population={'id':99,'name':'旧群体'})


def tag_info(**kwargs):
    return parse_field_tag_response(json.dumps(tag_payload(**kwargs)))


def write_tag_database(path, *rows, people=((1, '张三'), (7, '张三'), (9, '王小禾'))):
    """只写虚构数据，结构与种质平台的挂牌库 v1 对齐。"""
    import sqlite3
    import zlib
    from contextlib import closing

    external = sum(row['source_reference'].get('kind') == 'external' for row in rows)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            PRAGMA application_id = 0x57465447;
            PRAGMA user_version = 1;
            CREATE TABLE manifest(exported_at TEXT, field_count INTEGER, external_count INTEGER, photographer_count INTEGER);
            CREATE TABLE photographers(id INTEGER PRIMARY KEY, display_name TEXT);
            CREATE TABLE tags(code TEXT PRIMARY KEY, payload BLOB) WITHOUT ROWID;
        """)
        db.execute("INSERT INTO manifest VALUES (?,?,?,?)",
                   ('2026-12-25T09:10:00+08:00', len(rows) - external, external, len(people)))
        db.executemany("INSERT INTO photographers VALUES (?,?)", people)
        for row in rows:
            payload = {k: v for k, v in row.items() if k not in ('material', 'population', 'entry_type', 'photographer')}
            data = zlib.compress(json.dumps(payload, ensure_ascii=False).encode())
            db.execute("INSERT INTO tags VALUES (?,?)", (row['code'], data))
    return path
