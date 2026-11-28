from fastapi import APIRouter

from src.controllers.dependencies import Actor, Db, Writer
from src.schemas.clusters import AcceptCreate, BridgeCreate, BridgeWithdraw, ReceiptCreate
from src.services import clusters

router = APIRouter(prefix='/runs/{run_id}/clusters')


@router.get('')
def detail(run_id: int, session: Db, actor: Actor):
    return clusters.case_view(session, run_id, actor)


# 补录与撤桥是分析侧动作，仅 analyst/admin；接单与回执由接单工位（含 viewer）执行。
@router.post('/bridges', status_code=201)
def add_bridge(run_id: int, payload: BridgeCreate, session: Db, actor: Writer):
    return clusters.add_bridge(session, run_id, payload, actor)


@router.post('/bridges/withdraw')
def withdraw_bridge(run_id: int, payload: BridgeWithdraw, session: Db, actor: Writer):
    return clusters.withdraw_bridge(session, run_id, payload, actor)


@router.post('/accept', status_code=201)
def accept(run_id: int, payload: AcceptCreate, session: Db, actor: Actor):
    return clusters.accept(session, run_id, payload, actor)


@router.post('/receipts', status_code=201)
def receipt(run_id: int, payload: ReceiptCreate, session: Db, actor: Actor):
    return clusters.submit_receipt(session, run_id, payload, actor)
