"""Reconcile queued jobs with their calculation parents in the same transaction."""
from collections import defaultdict
from functools import lru_cache
from graphlib import TopologicalSorter
import logging
from time import perf_counter

from sqlalchemy import and_, case, exists, func, inspect, or_, select, update

from orm_import.database_declaration import Distributed_Multipoles, ISA_Weights, KLD, Molecular_Polarizability
from orm_import.database_declaration import MOL_ESP_SRF, Molecular_Multipoles
from orm_import.qcAPI_database import RecordStatus
from orm_import.utils import object_mapper
from .timing import cascade_finished


QUEUED = (RecordStatus.pending, RecordStatus.worker_lost, RecordStatus.waiting_for_parent, RecordStatus.failed_parent)
log = logging.getLogger(__name__)


def parent_conditions(table, tables):
    # Follow the full constraint, including shared surface IDs on comparison jobs.
    parents = defaultdict(set)
    waiting, missing = [], []
    for constraint in table.foreign_key_constraints:
        parent = constraint.referred_table
        if parent not in tables:
            continue
        parents[parent].update(fk.parent for fk in constraint.elements if fk.column.primary_key)
        required = and_(*(fk.parent.is_not(None) for fk in constraint.elements))
        matches = and_(*(fk.parent == fk.column for fk in constraint.elements))

        # Optional source IDs may be null. A selected but absent parent blocks the job.
        failed = parent.c.status.in_((RecordStatus.failed, RecordStatus.failed_parent))
        missing.append(required & ~exists().where(matches, ~failed))
        waiting.append(required & ~exists().where(matches, parent.c.status > RecordStatus.failed))

    # These integrations also require a stored solution, which has no status column.
    if table in (KLD.__table__, Distributed_Multipoles.__table__):
        parents[ISA_Weights.__table__].add(table.c.partitioning_id)
        waiting.append(~exists().where(ISA_Weights.id == table.c.partitioning_id))

    # Molecular moments are a result table. Only sums have an upstream DMP job.
    if table is MOL_ESP_SRF.__table__:
        moments = Molecular_Multipoles.__table__
        parent = Distributed_Multipoles.__table__
        key = table.c.molecular_multipoles_id
        parents[moments].add(key)
        source = moments.outerjoin(parent, parent.c.id == moments.c.distributed_multipoles_id)
        direct = moments.c.distributed_multipoles_id.is_(None)
        linked = select(1).select_from(source).where(moments.c.id == key)
        failed = parent.c.status.in_((RecordStatus.failed, RecordStatus.failed_parent))
        missing.append(~linked.where(direct | ~failed).exists())
        ready = direct | ((parent.c.status > RecordStatus.failed) & (func.json_array_length(moments.c.multipoles) > 0))
        waiting.append(~linked.where(ready).exists())
    return parents, waiting, missing


@lru_cache
def dependency_plan():
    # Psi4 can produce its own wave function during the polarizability job.
    tables = {model.__table__ for model in object_mapper.values() if "status" in model.__table__.c}
    graph = TopologicalSorter()
    graph.add(Molecular_Multipoles.__table__, Distributed_Multipoles.__table__)
    plans = {}
    for table in tables - {Molecular_Polarizability.__table__}:
        parents, waiting, missing = parent_conditions(table, tables)
        if not parents:
            continue
        graph.add(table, *parents)
        # A healthy parent must not promote a lost worker's job ahead of fresh work.
        target = case((or_(*missing), RecordStatus.failed_parent), (or_(*waiting), RecordStatus.waiting_for_parent),
                      (table.c.status == RecordStatus.worker_lost, RecordStatus.worker_lost),
                      else_=RecordStatus.pending)
        plans[table] = parents, target
    return {table: plans[table] for table in graph.static_order() if table in plans}


def ensure_dependency_indexes(connection):
    # Reuse leftmost columns of existing nonpartial indexes, including unique job keys.
    # SQLite's pragmas expose partial indexes and expression indexes without reflection warnings.
    indexed = connection.exec_driver_sql("""
        SELECT t.name, c.name FROM sqlite_master AS t
        JOIN pragma_index_list(t.name) AS i JOIN pragma_index_info(i.name) AS c
        WHERE t.type = 'table' AND i.partial = 0 AND c.seqno = 0
    """).all()
    covered = defaultdict(set)
    for table_name, column in indexed:
        covered[table_name].add(column)
    for table, (parents, _) in dependency_plan().items():
        columns = {column.name for group in parents.values() for column in group}
        for name in sorted(columns - covered[table.name]):
            connection.exec_driver_sql(f'CREATE INDEX IF NOT EXISTS "ix_dep_{table.name}_{name}" '
                                       f'ON "{table.name}" ("{name}")')

    # The pending queue uses timestamp order, with the primary key breaking ties.
    tables = {model.__table__ for model in object_mapper.values() if "status" in model.__table__.c}
    for table in tables:
        connection.exec_driver_sql(f'CREATE INDEX IF NOT EXISTS "ix_queue_{table.name}" '
                                   f'ON "{table.name}" (status, timestamp, id)')


def refresh_dependencies(connection, changed=None):
    # Reconcile the entire queue at startup, then follow just the affected IDs.
    started = perf_counter()
    count = 0
    for table, (parents, target) in dependency_plan().items():
        statement = update(table).where(table.c.status.in_(QUEUED), table.c.status != target)
        if changed is not None:
            selectors = [column.in_(changed[parent]) for parent, columns in parents.items()
                         if changed.get(parent) for column in columns]
            # Follow changed DMP IDs through the stored molecular expansions.
            if table is MOL_ESP_SRF.__table__ and (ids := changed.get(Distributed_Multipoles.__table__)):
                sums = select(Molecular_Multipoles.id).where(Molecular_Multipoles.distributed_multipoles_id.in_(ids))
                selectors.append(table.c.molecular_multipoles_id.in_(sums))
            if changed.get(table):
                selectors.append(table.c.id.in_(changed[table]))
            if not selectors:
                continue
            statement = statement.where(or_(*selectors))

        # Only actual transitions propagate to the next level. Held and finished rows stay intact.
        keys = connection.execute(statement.values(status=target).returning(table.c.id)).scalars().all()
        count += len(keys)
        if keys and changed is not None:
            changed.setdefault(table, set()).update(keys)
    elapsed = perf_counter() - started
    cascade_finished(elapsed)
    log.debug("Dependency update changed %d jobs in %.2f ms", count, elapsed * 1000)
    return count


def track_insertions(session, table, keys):
    # Bulk inserts and ORM flushes feed a single transaction-local set of changed IDs.
    session.info.setdefault("changed_dependencies", defaultdict(set))[table].update(keys)


def track_changes(session, context):
    # Ignore worker heartbeats, files and unrelated metadata updates.
    changed = session.info.setdefault("changed_dependencies", defaultdict(set))
    for row in session.new | session.deleted:
        if hasattr(row, "status") or isinstance(row, (ISA_Weights, Molecular_Multipoles)):
            changed[row.__table__].add(row.id)
    for row in session.dirty:
        if not hasattr(row, "status"):
            continue

        # A claim leaves the parent unfinished. Keep retries from a failed
        # status and changes with unknown history on the normal cascade path.
        history = inspect(row).attrs.status.history
        if (row.status == RecordStatus.running and history.deleted
                and history.deleted[0] in (RecordStatus.pending, RecordStatus.worker_lost)):
            continue
        if history.has_changes():
            changed[row.__table__].add(row.id)


def refresh_before_commit(session):
    # Population can flush thousands of individual fits. Cascade once for the whole transaction.
    session.flush()
    changed = session.info.pop("changed_dependencies", None)
    if changed:
        refresh_dependencies(session.connection(), changed)
