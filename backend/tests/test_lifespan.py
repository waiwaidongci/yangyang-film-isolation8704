import os, sys
os.environ['DATABASE_URL'] = 'sqlite:////tmp/cluster_test/life.db'
os.environ['SEED_DEMO'] = 'true'
os.environ['JWT_SECRET'] = 'life-secret'
sys.path.insert(0, '/workspace/backend')
if os.path.exists('/tmp/cluster_test/life.db'):
    os.remove('/tmp/cluster_test/life.db')

from fastapi.testclient import TestClient
from src.main import app

with TestClient(app) as client:  # 触发 lifespan：bootstrap + seed
    # 健康检查与 spec
    assert client.get('/api/health').json()['status'] == 'ok'
    spec = client.get('/api/spec').json()
    assert any(s['key'] == 'cluster_distance' for s in spec['settings'])

    tok = client.post('/api/auth/login', json={'email':'analyst@demo.local','password':'Demo-2611!'}).json()['access_token']
    h = {'Authorization': f'Bearer {tok}'}
    ds = client.get('/api/datasets', headers=h).json()[0]
    run = client.post('/api/runs', headers=h, json={'label':'生命周期','dataset_id':ds['id']}).json()
    rid = run['id']

    # 未复核前导出被拒（既有门禁仍生效）
    r = client.get(f'/api/runs/{rid}/export/cluster_queue', headers=h)
    assert r.status_code == 409, r.text

    # 合查单 GET 不需要复核
    v = client.get(f'/api/runs/{rid}/clusters', headers=h).json()
    assert v['summary']['cluster_count'] >= 1
    print('lifespan seed + cluster view OK; clusters =', v['summary'])

    # admin 复核通过
    atok = client.post('/api/auth/login', json={'email':'admin@demo.local','password':'Demo-2611!'}).json()['access_token']
    ah = {'Authorization': f'Bearer {atok}'}
    r = client.post(f'/api/runs/{rid}/review', headers=ah, json={'decision':'approved','note':'合查验收'})
    assert r.status_code == 201, r.text
    # 复核后可导出新表 CSV
    r = client.get(f'/api/runs/{rid}/export/cluster_queue', headers=h)
    assert r.status_code == 200 and r.text.startswith('﻿cluster_no')
    print('post-review CSV export OK, bytes =', len(r.text))

    # viewer 能看合查单（已批准运行）
    vtok = client.post('/api/auth/login', json={'email':'viewer@demo.local','password':'Demo-2611!'}).json()['access_token']
    vh = {'Authorization': f'Bearer {vtok}'}
    assert client.get(f'/api/runs/{rid}/clusters', headers=vh).status_code == 200
    # viewer 补录被拒
    r = client.post(f'/api/runs/{rid}/clusters/bridges', headers=vh,
                    json={'idempotency_key':'life-b-0001','change_id':'X-1','owner':'检片员',
                          'readings':{k:1.0 for k in v['scales']}})
    assert r.status_code == 403
    print('viewer read OK, writer-only bridge enforced')
print('LIFESPAN TEST PASSED')
