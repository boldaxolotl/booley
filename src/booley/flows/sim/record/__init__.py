"""Public seam for durable Simulation Record execution and resume."""

from .artifact_reference import (
    ArtifactReferenceError,
    build_artifact_reference,
    encode_artifact_reference,
    resolve_artifact_reference,
)
from .checkpoint import (
    CHECKPOINT_MAX_BYTES,
    SIMULATION_CHECKPOINT_SCHEMA,
    CheckpointRecovery,
    CheckpointWorkItemRecovery,
    SimulationCheckpointWriter,
    checkpoint_manifest,
    decode_simulation_checkpoint,
    read_existing_checkpoint_payload,
    recover_simulation_checkpoint,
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
    SimulationRecordCancellationError,
    SimulationRecordOutcome,
    SimulationRecordPolicy,
    SimulationRecordRecoveryStatus,
)
from .facts import AcceptanceFacts
from .inspection import SimulationRecordWorkItemError, authenticate_work_item
from .manifest_view import ManifestTarget, SimulationRecordManifestView
from .model import SimulationRecordManifest, SimulationRecordPlan
from .outcome_view import OutcomeObservation, SimulationRecordOutcomeView
from .pre_sim_collection import collect_pre_sim_firings
from .projection import (
    SIMULATION_PROJECTION_SCHEMA,
    SimulationProjection,
    decode_simulation_projection,
)
from .resume import ValidatedResumeManifest, validate_resume_manifest

__all__ = [
    "CHECKPOINT_MAX_BYTES",
    "SIMULATION_CHECKPOINT_SCHEMA",
    "SIMULATION_PROJECTION_SCHEMA",
    "AcceptanceFacts",
    "ArtifactReferenceError",
    "CheckpointRecovery",
    "CheckpointWorkItemRecovery",
    "ManifestTarget",
    "NewSimulationRecordPreview",
    "NewSimulationRecordPreviewRequest",
    "NewSimulationRecordRunRequest",
    "OutcomeObservation",
    "SimulationCheckpointWriter",
    "SimulationProjection",
    "SimulationRecord",
    "SimulationRecordBatchError",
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
    "ValidatedResumeManifest",
    "authenticate_work_item",
    "build_artifact_reference",
    "checkpoint_manifest",
    "collect_pre_sim_firings",
    "decode_simulation_checkpoint",
    "decode_simulation_projection",
    "decode_simulation_record_manifest",
    "encode_artifact_reference",
    "encode_simulation_record_manifest",
    "read_existing_checkpoint_payload",
    "recover_simulation_checkpoint",
    "resolve_artifact_reference",
    "validate_resume_manifest",
]
