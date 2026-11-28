from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class ClusterCase(Base):
    """同型合查单工作流状态，按运行冻结的同版快照归簇。"""

    __tablename__ = 'cluster_cases'
    __table_args__ = (UniqueConstraint('run_id', name='uq_cluster_case_run'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    version: Mapped[int] = mapped_column(default=1)
    state: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[str] = mapped_column(String(32))


class ClusterEvent(Base):
    """补录、撤桥、接单、回执等事件流水，保证重试不重复派活。"""

    __tablename__ = 'cluster_events'
    __table_args__ = (UniqueConstraint('case_id', 'idempotency_key', name='uq_cluster_event_key'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey('cluster_cases.id'), index=True)
    event_type: Mapped[str] = mapped_column(String(24))
    idempotency_key: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[int] = mapped_column(ForeignKey('accounts.id'))
    created_at: Mapped[str] = mapped_column(String(32))
