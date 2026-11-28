import sys
sys.path.insert(0, '/workspace/backend')
from src.domain.project import analyze
from src.domain.inputs import normalize_rows
from src.domain.fixtures import demo_rows
from src.domain import caseflow

rows = normalize_rows(demo_rows())
snap = analyze(rows, {})['cluster_snapshot']
features = snap['features']
pmap = {p['change_id']: p for p in snap['primaries']}
mid = {k: (pmap['DH02-261125-02'][k] + pmap['DH02-261125-03'][k]) / 2 for k in features}

# 场景：两个簇先各自接单（不同人），再补桥接把它们连起来
st = caseflow.initial_state()
# 先接单（无桥时，全局接单，记录所有原始簇）
caseflow.record_acceptance(snap, st, 'alice@x', '2026-11-25T14:00:00+00:00')
# 补桥接：连接 02 与 03/04/01 两个已接单簇
caseflow.add_bridge(snap, st, 'DH02-261125-B1', mid, '冲洗班长', None, 'analyst@x', '2026-11-25T14:10:00+00:00')
cases, _ = caseflow.derive_cases(snap, st)
merged = next(c for c in cases if 'DH02-261125-B1' in c['change_ids'])
print('merged accepted_by:', merged['accepted_by'])
assert merged['accepted_by'] == 'alice@x'  # 最早接单者
# 其他人不能给桥接批派活
try:
    caseflow.add_receipt(snap, st, 'DH02-261125-B1', 'primary', 'bob@x', 't', '')
    raise AssertionError('bob 应被拒')
except PermissionError:
    print('only earliest acceptor alice can assign bridge work: OK')
# alice 可以
caseflow.add_receipt(snap, st, 'DH02-261125-B1', 'primary', 'alice@x', 't1', '')
print('earliest acceptor alice assigns bridge work: OK')

# 撤桥后同编号可重新补录（validate 只查 state.bridges 里存在的键，撤桥记录仍在 -> 当前会拒）
caseflow.withdraw_bridge(snap, st, 'DH02-261125-B1', 'analyst@x', '2026-11-25T15:00:00+00:00')
try:
    caseflow.add_bridge(snap, st, 'DH02-261125-B1', mid, '冲洗班长', None, 'analyst@x', 't')
    re_add = 'allowed'
except ValueError as e:
    re_add = f'rejected: {e}'
print('re-add withdrawn bridge id ->', re_add)
