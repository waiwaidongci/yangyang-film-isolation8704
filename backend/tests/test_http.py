import os, sys
os.environ['DATABASE_URL'] = 'sqlite:////tmp/cluster_test/http.db'
os.environ['SEED_DEMO'] = 'false'
os.environ['JWT_SECRET'] = 'test-secret'
sys.path.insert(0, '/workspace/backend')

# 全新库
if os.path.exists('/tmp/cluster_test/http.db'):
    os.remove('/tmp/cluster_test/http.db')

from fastapi.testclient import TestClient
from src.main import app
from migrations.bootstrap import bootstrap
from scripts.seed_demo import seed
from src.config.database import Session
from src.models.account import Account
from src.models.dataset import Dataset
from src.domain.project import SPEC, demo_rows
from src.services.catalog import add_dataset
from src.utils.security import hash_password
from sqlalchemy import select

bootstrap()
with Session.begin() as s:
    for role, email in (('analyst','analyst@demo.local'),('admin','admin@demo.local'),('viewer','viewer@demo.local')):
        if not s.scalar(select(Account).where(Account.email==email)):
            s.add(Account(email=email, role=role, password_hash=hash_password('Demo-2611!')))
    admin = s.scalar(select(Account).where(Account.email=='admin@demo.local'))
    if not s.scalar(select(Dataset).where(Dataset.name==SPEC['dataset_name'])):
        add_dataset(s, SPEC['dataset_name'], demo_rows(), admin.id)

client = TestClient(app)

def login(email):
    r = client.post('/api/auth/login', json={'email': email, 'password': 'Demo-2611!'})
    assert r.status_code == 200, r.text
    return r.json()['access_token']

analyst = login('analyst@demo.local'); viewer = login('viewer@demo.local')
ah = {'Authorization': f'Bearer {analyst}'}; vh = {'Authorization': f'Bearer {viewer}'}

# 创建运行
ds = client.get('/api/datasets', headers=ah).json()[0]
r = client.post('/api/runs', headers=ah, json={'label':'合查链路测试','dataset_id':ds['id'],'settings':{}})
assert r.status_code == 201, r.text
run_id = r.json()['id']
print('run created', run_id)

# 初始合查单
r = client.get(f'/api/runs/{run_id}/clusters', headers=vh)
assert r.status_code == 200, r.text
view = r.json()
print('initial summary:', view['summary'])
assert view['summary']['cluster_count'] == 4
assert all(c['case_status'] == '待接单' for c in view['cases'])

# viewer 不能补录桥接（403）
snap = view
features = ['temp_c','conductivity_us_cm','base_fog_od','mid_density_od','density_spread_od']
# 取 02/03 中点读数
p = {x['change_id']: x for x in client.get(f'/api/runs/{run_id}', headers=ah).json()['result']['cluster_snapshot']['primaries']}
mid = {k: (p['DH02-261125-02'][k] + p['DH02-261125-03'][k]) / 2 for k in features}
body = {'idempotency_key':'bridge-b1-0001','change_id':'DH02-261125-B1','owner':'冲洗班长','readings':mid}
r = client.post(f'/api/runs/{run_id}/clusters/bridges', headers=vh, json=body)
assert r.status_code == 403, r.text
print('viewer bridge blocked: OK')

# analyst 补录
r = client.post(f'/api/runs/{run_id}/clusters/bridges', headers=ah, json=body)
assert r.status_code == 201, r.text
v1 = r.json()
assert any('DH02-261125-B1' in c['change_ids'] for c in v1['cases'])
# 幂等重试：同键不重复派活，版本不变
r2 = client.post(f'/api/runs/{run_id}/clusters/bridges', headers=ah, json=body)
assert r2.status_code == 201 and r2.json()['version'] == v1['version']
assert len(r2.json()['bridges']) == len(v1['bridges']) == 1
print('bridge add + idempotent retry: OK')

# 重复补录同批（不同键）被 422
body_dup = dict(body, idempotency_key='bridge-b1-dup02')
r = client.post(f'/api/runs/{run_id}/clusters/bridges', headers=ah, json=body_dup)
assert r.status_code == 422, r.text
print('duplicate bridge rejected:', r.json()['detail'])

# viewer 接单
r = client.post(f'/api/runs/{run_id}/clusters/accept', headers=vh, json={'idempotency_key':'accept-v-0001'})
assert r.status_code == 201, r.text
v2 = r.json()
assert all(c['case_status'] != '待接单' for c in v2['cases'])
# 重复接单幂等
r = client.post(f'/api/runs/{run_id}/clusters/accept', headers=vh, json={'idempotency_key':'accept-v-0001'})
assert r.json()['version'] == v2['version']
print('accept + idempotent retry: OK')

# 非最早接单者不能对桥接批收执（用 analyst 身份，邮箱不同）
r = client.post(f'/api/runs/{run_id}/clusters/receipts', headers=ah,
                json={'idempotency_key':'rcpt-wrong-1','change_id':'DH02-261125-B1','kind':'primary'})
assert r.status_code == 403, r.text
print('non-earliest bridge receipt blocked: OK')

# 最早接单者 viewer 收桥接批回执
r = client.post(f'/api/runs/{run_id}/clusters/receipts', headers=vh,
                json={'idempotency_key':'rcpt-b1-p-001','change_id':'DH02-261125-B1','kind':'primary','note':'桥接复测'})
assert r.status_code == 201, r.text
# 原批两类回执（任何人，viewer 即可）
base_ids = ['DH02-261125-01','DH02-261125-02','DH02-261125-03','DH02-261125-04']
n = 100
for cid in base_ids:
    for kind in ('primary','retest'):
        r = client.post(f'/api/runs/{run_id}/clusters/receipts', headers=vh,
                        json={'idempotency_key':f'rcpt-{cid}-{kind}-{n}','change_id':cid,'kind':kind})
        assert r.status_code == 201, (cid, kind, r.text)
        n += 1
v3 = client.get(f'/api/runs/{run_id}/clusters', headers=vh).json()
merged = next(c for c in v3['cases'] if 'DH02-261125-B1' in c['change_ids'])
assert merged['case_status'] == '已结案', merged['pending_receipts']
# 回执幂等
r = client.post(f'/api/runs/{run_id}/clusters/receipts', headers=vh,
                json={'idempotency_key':f'rcpt-{base_ids[0]}-primary-100','change_id':base_ids[0],'kind':'primary'})
assert r.json()['version'] == v3['version']
print('receipts, closure, idempotency: OK')

# 撤桥（analyst）
r = client.post(f'/api/runs/{run_id}/clusters/bridges/withdraw', headers=ah,
                json={'idempotency_key':'withdraw-b1-1','change_id':'DH02-261125-B1'})
assert r.status_code == 200, r.text
v4 = r.json()
assert all('DH02-261125-B1' not in c['change_ids'] for c in v4['cases'])
assert next(b for b in v4['bridges'] if b['change_id']=='DH02-261125-B1')['status'] == 'withdrawn'
# 撤桥幂等
r = client.post(f'/api/runs/{run_id}/clusters/bridges/withdraw', headers=ah,
                json={'idempotency_key':'withdraw-b1-1','change_id':'DH02-261125-B1'})
assert r.json()['version'] == v4['version']
# 换键重复撤桥被 422
r = client.post(f'/api/runs/{run_id}/clusters/bridges/withdraw', headers=ah,
                json={'idempotency_key':'withdraw-b1-2','change_id':'DH02-261125-B1'})
assert r.status_code == 422
print('withdraw + idempotency: OK')

# 当前合查单：簇恢复 4 个，含 02 的簇仍结案
v5 = client.get(f'/api/runs/{run_id}/clusters', headers=vh).json()
print('final summary:', v5['summary'])
assert v5['summary']['cluster_count'] == 4
c02 = next(c for c in v5['cases'] if c['change_ids'] == ['DH02-261125-02'])
assert c02['case_status'] == '已结案'
# 迁移回执可见
target_receipts = [r for c in v5['cases'] for r in c['receipts'] if r.get('migrated_from')=='DH02-261125-B1']
assert target_receipts
print('migrated receipt present on base batch: OK')

# 运行结果表新增 cluster_queue
tables = {t['key'] for t in client.get(f'/api/runs/{run_id}', headers=ah).json()['result']['tables']}
assert 'cluster_queue' in tables
print('cluster_queue table present: OK')
print('ALL HTTP TESTS PASSED')
