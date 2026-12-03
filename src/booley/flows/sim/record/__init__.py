"""Public seam for durable Simulation Record execution and resume."""

from .artifact_reference import (
    ArtifactReferenceError,
    build_artifact_reference,
    encode_artifact_reference,
    resolve_artifact_reference,
)
from .codec import (
    SimulationRecordIntegrityError,
    decode_simulation_record_manifest,
    encode_simulation_record_manifest,
)
from .coordinator import (
    NewSimulationRecordPreview,
    NewSimulationRecordPreviewRequest,
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordBatchError,
    SimulationRecordBatchPhase,
    SimulationRecordCancellationError,
    SimulationRecordOutcome,
    SimulationRecordPolicy,
    SimulationRecordRecoveryStatus,
)
from .facts import AcceptanceFacts
from .inspection import (
    SimulationRecordWorkItemError,
    SimulationRecordWorkItemEvidence,
    authenticate_work_item,
    collect_pre_sim_firings,
    read_durable_results,
)
from .manifest_view import ManifestTarget, SimulationRecordManifestView
from .model import SimulationRecordManifest, SimulationRecordPlan
from .outcome_view import OutcomeObservation, SimulationRecordOutcomeView
from .projection import (
    SIMULATION_PROJECTION_SCHEMA,
    SimulationProjection,
    decode_simulation_projection,
)
from .resume import ValidatedResumeManifest, validate_resume_manifest

__all__ = [
    "SIMULATION_PROJECTION_SCHEMA",
    "AcceptanceFacts",
    "ArtifactReferenceError",
    "ManifestTarget",
    "NewSimulationRecordPreview",
    "NewSimulationRecordPreviewRequest",
    "NewSimulationRecordRunRequest",
    "OutcomeObservation",
    "SimulationProjection",
    "SimulationRecord",
    "SimulationRecordBatchError",
    "SimulationRecordBatchPhase",
    "SimulationRecordCancellationError",
    "SimulationRecordIntegrityError",
    "SimulationRecordManifest",
    "SimulationRecordManifestView",
    "SimulationRecordOutcome",
    "SimulationRecordOutcomeView",
    "SimulationRecordPlan",
    "SimulationRecordPolicy",
    "SimulationRecordRecoveryStatus",
    "SimulationRecordWorkItemError",
    "SimulationRecordWorkItemEvidence",
    "ValidatedResumeManifest",
    "authenticate_work_item",
    "build_artifact_reference",
    "collect_pre_sim_firings",
    "decode_simulation_projection",
    "decode_simulation_record_manifest",
    "encode_artifact_reference",
    "encode_simulation_record_manifest",
    "read_durable_results",
    "resolve_artifact_reference",
    "validate_resume_manifest",
]
