"""Borrow the admitted outer lane and acquire per-item child lanes, each under its own claim."""

from __future__ import annotations

import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.memory_admission import fixed_job_threads, job_threads_at_start
from booley.runtime.cpu_budget import available_cpu_count
from booley.runtime.execution_records import ExecutionId
from booley.runtime.job_slots import (
    CLASS_MEMORY,
    ClaimAbortedError,
    MemoryClaim,
    SlotStore,
    SlotToken,
)
from booley.runtime.resource_history import HistoryKey
from booley.runtime.supervised_execution import SupervisedExecutionScope

from .child_protocol import ChildExecutionRegistry, PreparedChild
from .model import SimulationRecordManifest

_MAX_CHILD_ACQUIRE_POLL_SECONDS = 0.01


class PlannedMemory(Protocol):
    """A work item's claim and how it is planned again while it waits (``PlannedClaim``)."""

    @property
    def claim(self) -> MemoryClaim: ...

    @property
    def keys(self) -> tuple[HistoryKey, ...] | None: ...

    def replan(self, current: MemoryClaim, /) -> MemoryClaim: ...


_SHUTDOWN_POLL_SLICES = 10


class SimulationRecordCapacityError(RuntimeError):
    """The record can no longer safely use its admitted capacity."""


@dataclass(frozen=True, slots=True)
class OuterPermit:
    """The borrowed outer lane; it is never released by this module."""

    execution_id: ExecutionId | None


@dataclass(frozen=True, slots=True)
class ChildPermit:
    """One exact child lease acquired for one Simulation Work Item."""

    work_item_id: str
    child_execution_id: ExecutionId
    token: SlotToken
    scope: SupervisedExecutionScope


class SimulationRecordCapacity:
    """Deep adapter from an admitted endpoint context to record permits."""

    def __init__(
        self,
        admission: AdmissionContext,
        manifest: SimulationRecordManifest,
        project_data: Path,
        item_claim: Callable[[Mapping[str, object]], PlannedMemory | None] | None = None,
    ) -> None:
        self._admission = admission
        self._item_claim = item_claim
        self._target = str(cast(Mapping[str, object], manifest.document["target"])["selector"])
        self._coverage = (
            cast(Mapping[str, object], manifest.document["workload"])["coverage"] is True
        )
        self._lanes = ChildExecutionRegistry.from_project_data(manifest, project_data)
        self._shutdown = threading.Event()
        self._outer_entered = False
        # Lanes an ``admitted_lane`` took on: it marks them terminal, not ``child_lane``.
        self._admitted: set[ExecutionId] = set()
        self._waiting: dict[str, SlotToken] = {}
        # Child permits inside their work.
        self._held: dict[str, ChildPermit] = {}
        self._gate = threading.Lock()
        self._cause: str | None = None

    @property
    def items_admitted(self) -> bool:
        """True when each work item takes its own Memory Reservation (memory admission)."""
        return self._item_claim is not None

    @property
    def max_lanes(self) -> int:
        """Lanes the record may start: the container's cores when each item is admitted
        by memory (admission decides how many run at once), else one.

        A coverage record runs one lane: its Test Runs share one instrumented build
        and an infrastructure abort stops the Test Runs after it.
        """
        return available_cpu_count() if self.items_admitted and not self._coverage else 1

    @property
    def managed(self) -> bool:
        return self._admission.mode == "managed"

    @property
    def parent_execution_id(self) -> ExecutionId:
        return self._admission.parent_execution_id

    @property
    def shutdown_requested(self) -> bool:
        return self._cancelled()

    @property
    def shutdown_timeout_seconds(self) -> float:
        return self._admission.timeout_seconds or 30.0

    @contextmanager
    def outer_permit(self) -> Iterator[OuterPermit]:
        """Lend the already-held outer permit exactly once."""
        if self._outer_entered:
            raise SimulationRecordCapacityError("outer record permit may be borrowed exactly once")
        self._outer_entered = True
        if self.managed and (
            self._admission.slot_store is None or self._admission.outer_token is None
        ):
            raise SimulationRecordCapacityError("managed admission is missing its outer token")
        yield OuterPermit(self._admission.execution_id)

    def outer_scope(self, stopped: Callable[[], bool]) -> SupervisedExecutionScope:
        """The supervised scope of the outer lane's items."""
        return SupervisedExecutionScope(
            None,
            self._lanes.project_data,
            lambda: stopped() or self.shutdown_requested,
            self.cancellation_cause,
        )

    def work_item_claim(self, item: Mapping[str, object]) -> PlannedMemory | None:
        """The Memory Reservation *item* takes itself; ``None`` while it runs under the Flow's."""
        return None if self._item_claim is None else self._item_claim(item)

    @contextmanager
    def child_permit(
        self,
        work_item_id: str,
        *,
        attempt_id: str,
        attempt_ordinal: int,
        attempt_directory: Path,
        publish: Callable[[ExecutionId], None],
        memory: PlannedMemory,
        tests: Sequence[str] = (),
    ) -> Iterator[ChildPermit]:
        """Give one lane its identity and slot, retiring both on exit.

        The lane (``child_lane``) and its admission (``admitted_lane``) entered in sequence.
        """
        with (
            self.child_lane(
                work_item_id,
                attempt_id=attempt_id,
                attempt_ordinal=attempt_ordinal,
                attempt_directory=attempt_directory,
                publish=publish,
            ) as prepared,
            self.admitted_lane(prepared, work_item_id, memory=memory, tests=tests) as permit,
        ):
            yield permit

    @contextmanager
    def child_lane(
        self,
        work_item_id: str,
        *,
        attempt_id: str,
        attempt_ordinal: int,
        attempt_directory: Path,
        publish: Callable[[ExecutionId], None],
    ) -> Iterator[PreparedChild]:
        """Give one lane its execution identity, before it has a slot.

        ``publish`` gets the lane ID. A lane that no ``admitted_lane`` took on is
        marked terminal on exit (``completed``, or ``record_error`` when the work
        raised); an admitted one is marked by ``admitted_lane``.
        """
        store = self._admission.slot_store
        if not self.managed or store is None:
            raise SimulationRecordCapacityError("unmanaged records cannot acquire child permits")
        child_id = ExecutionId(uuid.uuid4().hex)
        prepared = self._lanes.prepare(
            child_id,
            work_item_id=work_item_id,
            attempt_id=attempt_id,
            attempt_ordinal=attempt_ordinal,
            attempt_directory=attempt_directory,
            parent_execution_id=self.parent_execution_id,
        )
        try:
            publish(child_id)
            yield prepared
        except BaseException:
            if child_id not in self._admitted:
                self._lanes.mark_terminal(prepared, "record_error")
            self._admitted.discard(child_id)
            raise
        if child_id in self._admitted:
            self._admitted.discard(child_id)
        else:
            self._lanes.mark_terminal(prepared, "completed")

    @contextmanager
    def admitted_lane(
        self,
        prepared: PreparedChild,
        work_item_id: str,
        *,
        memory: PlannedMemory,
        tests: Sequence[str] = (),
    ) -> Iterator[ChildPermit]:
        """Acquire the slot of a prepared lane, run on it, then retire both.

        A *memory* claim is the item's Memory Reservation; it fixes the item's thread count
        at its share of the cores for everything it runs.
        *tests* are the item's test names, shown beside its run, Flow and Target
        in queue reports.
        """
        store = self._admission.slot_store
        if not self.managed or store is None:
            raise SimulationRecordCapacityError("unmanaged records cannot acquire child permits")
        child_id = prepared.execution_id
        self._admitted.add(child_id)  # from here this method marks the lane terminal
        try:
            if self._cancelled():
                raise ClaimAbortedError("record shutdown requested")
            token = self._acquire_child(store, child_id, memory, tests)
        except BaseException:
            self._lanes.mark_terminal(prepared, "record_error")
            raise
        try:
            threads = self._item_thread_count(store)
        except BaseException:
            # The lane never started: prove it terminal first, so retiring releases the claim.
            self._lanes.mark_terminal(prepared, "record_error")
            self._retire(store, child_id, token)
            raise
        with (
            self._held_lane(store, work_item_id, prepared, token) as permit,
            fixed_job_threads(threads),
            self._admission.holding(token, keys=memory.keys),
        ):
            yield permit
        if not store.token_absent(token):
            raise SimulationRecordCapacityError(
                f"child token remained after terminal proof: {child_id}"
            )

    def _item_thread_count(self, store: SlotStore) -> int:
        """The item's share of the cores, counted now that its own claim is admitted.

        The item's Flow holds a zero reservation by now, so its token is left out.
        """
        flow_token = self._admission.outer_token
        if not isinstance(flow_token, SlotToken):
            raise SimulationRecordCapacityError("a memory-admitted record holds a Flow token")
        return job_threads_at_start(store, available_cpu_count(), own_flow=flow_token)

    @contextmanager
    def _held_lane(
        self, store, work_item_id: str, prepared: PreparedChild, token: SlotToken
    ) -> Iterator[ChildPermit]:
        """Run one lane's work on its slot; mark the lane terminal, then release the slot."""
        child_id = prepared.execution_id
        scope = SupervisedExecutionScope(
            child_id,
            self._lanes.project_data,
            lambda: self.shutdown_requested,
            self.cancellation_cause,
        )
        permit = ChildPermit(work_item_id, child_id, token, scope)
        with self._gate:
            self._held[token.lease_id] = permit
        try:
            try:
                # A claim admitted as the record was cancelled never starts its item.
                if self._cancelled():
                    raise ClaimAbortedError("record cancellation requested")
                yield permit
                self._lanes.mark_terminal(prepared, "completed")
                if self._cancelled():
                    raise ClaimAbortedError("record cancellation requested")
            finally:
                self._retire(store, child_id, token)
        except BaseException:
            # Marking terminal first failed, or the work did: the lane's own cause.
            self._lanes.mark_terminal(prepared, "record_error")
            raise

    def _retire(self, store, child_id: ExecutionId, token: SlotToken) -> None:
        with self._gate:
            self._held.pop(token.lease_id, None)
        if not self._lanes.is_terminal(child_id):
            store.begin_token_recovery(token)
            self._lanes.cancel(child_id)
        if self._lanes.is_terminal(child_id):
            store.release(token)

    def _acquire_child(
        self, store, child_execution_id: ExecutionId, memory: PlannedMemory, tests: Sequence[str]
    ) -> SlotToken:
        submitted: list[SlotToken] = []

        def register(token: SlotToken) -> None:
            with self._gate:
                self._waiting[token.lease_id] = token
            submitted.append(token)

        try:
            token = store.acquire(
                CLASS_MEMORY,
                pid=store.pid,
                argv=list(sys.argv),
                role=self._admission.role,
                timeout_s=self._admission.timeout_seconds,
                poll_interval=min(
                    _MAX_CHILD_ACQUIRE_POLL_SECONDS,
                    self.shutdown_timeout_seconds / _SHUTDOWN_POLL_SLICES,
                ),
                should_abort=self._cancelled,
                execution_id=child_execution_id,
                on_submitted=register,
                memory=memory.claim,
                replan=memory.replan,
                job=self._admission.work_item_label(self._target, tests),
            )
        except BaseException:
            with self._gate:
                for queued in submitted:
                    self._waiting.pop(queued.lease_id, None)
            raise
        with self._gate:
            self._waiting.pop(token.lease_id, None)  # granted: no longer a queued claim
        return token

    def cancellation_cause(self) -> str | None:
        """Why the record was first cancelled, or ``None`` while it was not."""
        with self._gate:
            return self._cause

    def _latch_cause(self, cause: str | None) -> None:
        """Record the first cancellation cause; later triggers never overwrite it."""
        if cause is None:
            return
        with self._gate:
            if self._cause is None:
                self._cause = cause

    def cancel_waiters(self, cause: str | None = None) -> None:
        """Stop admission and withdraw only this record's queued claims.

        ``cause`` is latched before shutdown is signalled; calls without one
        never mask the cause that triggered them.
        """
        self._latch_cause(cause)
        self._shutdown.set()
        store = self._admission.slot_store
        if store is None:
            return
        with self._gate:
            waiting = tuple(self._waiting.values())
            held = tuple(self._held.values())
        for token in waiting:
            if store.cancel_waiter_token(token):
                continue
            if token.execution_id is not None:
                # Promoted behind the snapshot: recover it and cancel its execution.
                store.begin_token_recovery(token)
                self._lanes.cancel(token.execution_id)
        for permit in held:  # a held lane keeps its lease; only its execution is cancelled
            self._lanes.cancel(permit.child_execution_id)

    def hold_outer_until(self, exited: threading.Event) -> None:
        """Keep the outer slot held until ``exited`` is set (the last lane left)."""
        store = self._admission.slot_store
        token = self._admission.outer_token
        if store is None or not isinstance(token, SlotToken):
            return
        store.defer_release_until(token, exited)

    def _cancelled(self) -> bool:
        if self._shutdown.is_set():
            return True
        if not self._admission.cancellation():
            return False
        self._latch_cause(
            self._admission.cancellation_cause() or "admission cancellation requested"
        )
        return True


__all__ = [
    "ChildPermit",
    "OuterPermit",
    "SimulationRecordCapacity",
    "SimulationRecordCapacityError",
]
