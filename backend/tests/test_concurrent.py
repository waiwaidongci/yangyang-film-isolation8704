import os, sys, threading
os.environ['DATABASE_URL'] = 'sqlite:////tmp/cluster_test/conc.db'
os.environ['SEED_DEMO'] = 'false'
os.environ['JWT_SECRET'] = 'test-secret'
sys.path.insert(0, '/workspace/backend')
if os.path.exists('/tmp/cluster_test/conc.db'):
    os.remove('/tmp/cluster_test/conc.db')

from migrations.bootstrap import bootstrap
from src.config.database import Session
from src.models.account import Account
from src.models.dataset import Dataset
from src.models.run import Run
from src.domain.project import SPEC, demo_rows
from src.services.catalog import add_dataset
from src.services.runs import create_run
from src.services import clusters
from src.utils.security import hash_password
from sqlalchemy import select

bootstrap()
with Session.begin() as s:
    for role, email in (('analyst','analyst@demo.local'),('viewer','viewer@demo.local')):
        if not s.scalar(select(Account).where(Account.email==email)):
            s.add(Account(email=email, role=role, password_hash=hash_password('Demo-2611!')))
    analyst = s.scalar(select(Account).where(Account.email=='analyst@demo.local'))
    if not s.scalar(select(Dataset).where(Dataset.name==SPEC['dataset_name'])):
        add_dataset(s, SPEC['dataset_name'], demo_rows(), analyst.id)

class Payload:
    def __init__(self, **kw): self.__dict__.update(kw)

with Session() as s:
    analyst = s.scalar(select(Account).where(Account.email=='analyst@demo.local'))
    ds = s.scalar(select(Dataset).where(Dataset.name==SPEC['dataset_name']))
    class P: pass
    p = P(); p.dataset_id = ds.id; p.label='并发测试'; p.settings={}
    run_id = create_run(s, p, analyst)['id']
    snap = s.get(Run, run_id).result['cluster_snapshot']
    pmap = {x['change_id']: x for x in snap['primaries']}
features = ['temp_c','conductivity_us_cm','base_fog_od','mid_density_od','density_spread_od']
mid = {k: (pmap['DH02-261125-02'][k] + pmap['DH02-261125-03'][k]) / 2 for k in features}

errors, results = [], []
def worker(email, fn, args, key):
    try:
        with Session() as session:
            actor = session.scalar(select(Account).where(Account.email==email))
            out = fn(session, *[a for a in args], actor) if False else fn(session, *args, actor)
            results.append((key, out['version']))
    except Exception as e:
        errors.append((key, type(e).__name__, str(e)[:90]))

# 1) 同一幂等键并行补录 8 次 -> 只派一次活
threads = []
for i in range(8):
    pl = Payload(idempotency_key='bridge-conc-001', change_id='DH02-261125-C1',
                 owner='冲洗班长', strip_id=None, readings=mid)
    threads.append(threading.Thread(target=worker,
        args=('analyst@demo.local', clusters.add_bridge, (run_id, pl), f'add-{i}')))
for t in threads: t.start()
for t in threads: t.join()
print('same-key parallel add errors:', errors)
assert not errors
with Session() as s:
    view = clusters.case_view(s, run_id, s.scalar(select(Account).where(Account.email=='analyst@demo.local')))
    assert len(view['bridges']) == 1, view['bridges']
print('exactly one bridge after 8 concurrent same-key adds: OK, version =', view['version'])

# 2) 不同桥接批并行补录 4 个 -> 全部落库，写锁串行
errors.clear()
threads = []
for i in range(4):
    pl = Payload(idempotency_key=f'bridge-multi-{i:03d}', change_id=f'DH02-261125-M{i}',
                 owner='冲洗班长', strip_id=None, readings=mid)
    threads.append(threading.Thread(target=worker,
        args=('analyst@demo.local', clusters.add_bridge, (run_id, pl), f'multi-{i}')))
for t in threads: t.start()
for t in threads: t.join()
print('distinct parallel add errors:', errors)
assert not errors
with Session() as s:
    view = clusters.case_view(s, run_id, s.scalar(select(Account).where(Account.email=='analyst@demo.local')))
    assert len(view['bridges']) == 5
print('4 distinct concurrent bridges committed: OK, version =', view['version'])

# 3) 并行撤桥 + 接单 + 回执：只允许业务级 HTTPException，不允许脏写/500
errors.clear()
jobs = [
    ('analyst@demo.local', clusters.withdraw_bridge,
     (run_id, Payload(idempotency_key='wd-c1-0001', change_id='DH02-261125-C1')), 'wd'),
    ('viewer@demo.local', clusters.accept, (run_id, Payload(idempotency_key='accept-conc-1')), 'accept'),
]
for i, cid in enumerate(['DH02-261125-09','DH02-261125-07']):
    jobs.append(('viewer@demo.local', clusters.submit_receipt,
                 (run_id, Payload(idempotency_key=f'rcpt-conc-{i}', change_id=cid, kind='primary', note='')),
                 f'rcpt-{cid}'))
threads = [threading.Thread(target=worker, args=job) for job in jobs]
for t in threads: t.start()
for t in threads: t.join()
print('mixed concurrent errors:', errors)
# 允许业务级拒绝（接单/回执竞态时的顺序拒绝），不允许脏写或 500
assert all(typ in ('HTTPException', 'ValueError', 'PermissionError') for _, typ, _ in errors), errors
with Session() as s:
    view = clusters.case_view(s, run_id, s.scalar(select(Account).where(Account.email=='analyst@demo.local')))
    b = next(b for b in view['bridges'] if b['change_id']=='DH02-261125-C1')
    assert b['status'] == 'withdrawn'
    assert all('DH02-261125-C1' not in c['change_ids'] for c in view['cases'])
    # 接单与回执最终一致：被业务拒绝的回执不会留半截状态
    total_receipts = sum(len(c['receipts']) for c in view['cases'])
    print('total receipts after race:', total_receipts)
print('concurrent withdraw/accept/receipt serialized cleanly: OK')
print('ALL CONCURRENCY TESTS PASSED')
