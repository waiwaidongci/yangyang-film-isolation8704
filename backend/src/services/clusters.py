"""同型合查单工作流服务：并发补撤与回执按同一版归簇，重试幂等不重复派活。"""
import copy

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.constants.workflow import RunStatus
from src.domain import caseflow
from src.models.cluster import ClusterCase, ClusterEvent
from src.models.run import Run
from src.utils.time import utc_stamp


def _load_run(session, run_id):
    run = session.get(Run, run_id)
    if run is None:
        raise LookupError('找不到运行')
    if run.status != RunStatus.COMPLETED or not run.result or 'cluster_snapshot' not in run.result:
        raise HTTPException(409, '该运行没有可用的同型合查快照')
    return run


def _idempotent_event(session, case_id, idempotency_key):
    if not idempotency_key:
        return None
    return session.scalar(
        select(ClusterEvent).where(
            ClusterEvent.case_id == case_id,
            ClusterEvent.idempotency_key == idempotency_key,
        )
    )


def _run_locked(session, run_id, actor, idempotency_key, mutate):
    """串行化执行一次合查单变更。

    get-or-create 合查单、幂等键检查与状态变更放在同一写事务内；
    并发首次建单撞唯一约束时整体回滚重试，保证重试不重复派活。
    mutate(snapshot, state, actor_email, at) -> (event_type, event_payload)。
    """
    run = _load_run(session, run_id)
    snapshot = run.result['cluster_snapshot']

    for attempt in range(2):
        try:
            case = session.scalar(select(ClusterCase).where(ClusterCase.run_id == run.id))
            if case is None:
                now = utc_stamp()
                case = ClusterCase(
                    run_id=run.id, version=1, state=caseflow.initial_state(),
                    created_at=now, updated_at=now,
                )
                session.add(case)
                session.flush()
            # SQLite：对本行空更新取写锁，让并发补撤/回执排队，按同一版串行归簇。
            if session.bind.dialect.name == 'sqlite':
                session.execute(
                    ClusterCase.__table__.update().where(ClusterCase.id == case.id).values(version=case.version)
                )
            session.refresh(case)

            if _idempotent_event(session, case.id, idempotency_key) is not None:
                session.commit()
                return case_view(session, run_id, actor)

            state = copy.deepcopy(case.state)
            at = utc_stamp()
            event_type, event_payload = mutate(snapshot, state, actor.email, at)
            case.state = state
            case.version += 1
            case.updated_at = at
            session.add(ClusterEvent(
                case_id=case.id, event_type=event_type,
                idempotency_key=idempotency_key, payload=event_payload,
                actor_id=actor.id, created_at=at,
            ))
            session.commit()
            return case_view(session, run_id, actor)
        except IntegrityError:
            session.rollback()
            if attempt == 0:
                continue  # 并发首次建单撞唯一约束，重试走已存在的合查单
            raise


def case_view(session, run_id, actor):
    run = _load_run(session, run_id)
    case = session.scalar(select(ClusterCase).where(ClusterCase.run_id == run.id))
    snapshot = run.result['cluster_snapshot']
    if case is None:
        state = caseflow.initial_state()
    else:
        state = copy.deepcopy(case.state)
    cases, edges = caseflow.derive_cases(snapshot, state)
    return {
        'run_id': run.id,
        'version': case.version if case else 1,
        'distance_limit': snapshot['distance_limit'],
        'scales': snapshot.get('scales_display', snapshot['scales']),
        'edges': edges,
        'bridges': bridge_views(state),
        'cases': cases,
        'summary': summarize(cases),
    }


def bridge_views(state):
    return [
        {
            'change_id': change_id,
            'strip_id': item['record']['strip_id'],
            'owner': item['record']['owner'],
            'status': item['status'],
            'created_at': item['created_at'],
            'withdrawn_at': item['withdrawn_at'],
        }
        for change_id, item in sorted(state['bridges'].items())
    ]


def summarize(cases):
    return {
        'cluster_count': len(cases),
        'open_count': sum(item['case_status'] == caseflow.CASE_OPEN for item in cases),
        'active_count': sum(item['case_status'] == caseflow.CASE_ACTIVE for item in cases),
        'closed_count': sum(item['case_status'] == caseflow.CASE_CLOSED for item in cases),
    }


def add_bridge(session, run_id, payload, actor):
    def mutate(snapshot, state, actor_email, at):
        record = caseflow.add_bridge(
            snapshot, state, payload.change_id, payload.readings,
            payload.owner, payload.strip_id, actor_email, at,
        )
        return 'bridge_add', {'change_id': record['change_id'], 'owner': record['owner']}

    return _run_locked(session, run_id, actor, payload.idempotency_key, mutate)


def withdraw_bridge(session, run_id, payload, actor):
    def mutate(snapshot, state, actor_email, at):
        target, moved = caseflow.withdraw_bridge(snapshot, state, payload.change_id, actor_email, at)
        return 'bridge_withdraw', {
            'change_id': payload.change_id, 'receipt_target': target, 'moved_receipts': moved,
        }

    return _run_locked(session, run_id, actor, payload.idempotency_key, mutate)


def accept(session, run_id, payload, actor):
    def mutate(snapshot, state, actor_email, at):
        new_clusters = caseflow.record_acceptance(snapshot, state, actor_email, at)
        if not new_clusters:
            raise HTTPException(409, '当前簇均已接单，最早接单者之外不能派新活')
        return 'accept', {'cluster_nos': new_clusters}

    return _run_locked(session, run_id, actor, payload.idempotency_key, mutate)


def submit_receipt(session, run_id, payload, actor):
    def mutate(snapshot, state, actor_email, at):
        receipt = caseflow.add_receipt(
            snapshot, state, payload.change_id, payload.kind, actor_email, at, payload.note,
        )
        return 'receipt', {
            'receipt_id': receipt['receipt_id'], 'change_id': payload.change_id, 'kind': payload.kind,
        }

    return _run_locked(session, run_id, actor, payload.idempotency_key, mutate)
