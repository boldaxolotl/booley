"""Project Initialization composition for Sandbox refresh."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

from booley.harness import image_lifecycle, init_cmd, nangate_pdk
from booley.runtime import session_issuance as issuance
from booley.runtime import session_refresh as runtime_refresh
from booley.runtime.image_lifecycle import Intent, ProjectImageScope
from booley.runtime.lifecycle_lock import LifecycleLockError, host_lifecycle_lock
from booley.runtime.session_admission import Sandbox
from booley.runtime.session_runtime import SessionError


class _RuntimeImages:
    def __init__(self) -> None:
        self._request: issuance.IssuanceRequest | None = None
        self._preview: issuance.IssuancePreview | None = None

    def inspect(self, project_root: Path) -> None:
        init_cmd.inspect_refreshable_runtime_image(project_root)

    def converge(self, project_root: Path, *, verbose: bool) -> runtime_refresh.RefreshImage:
        """Converge the image graph with host init's engine: tags change only on success."""
        init_cmd.report_project_requirements(project_root, query_base_image=True)
        result = image_lifecycle.reconcile_planned(
            ProjectImageScope(project_root), Intent.ENSURE, verbose=verbose
        )
        if result.selected_id is None:
            raise SessionError("image refresh did not return an immutable Sandbox Image ID")
        return runtime_refresh.RefreshImage(
            result.selected_id,
            result.wheel_source_fingerprint or result.payload_fingerprint,
            result.wheel_sha256,
            bool(result.changed_images),
        )

    def prepare_spec(self, project_root: Path, image: runtime_refresh.RefreshImage) -> None:
        self._request = issuance.IssuanceRequest(
            project_root, image.selected_id, nangate_pdk_root=nangate_pdk.ready_cache_root()
        )
        self._preview = issuance.preview_issuance(self._request)
        init_cmd.report_mask_paths_warning(self._preview.mounts)

    def spec_is_current(self, project_root: Path) -> bool:
        del project_root  # the preview already judged this Project
        assert self._preview is not None
        return self._preview.issued is not None

    def finalize(self, project_root: Path) -> None:
        runtime_refresh.finalize_project(project_root)

    def reissue(self, project_root: Path) -> None:
        del project_root  # the request carries it
        assert self._request is not None and self._preview is not None
        issuance.issue(self._request, expected=self._preview)


def _initialize_refreshed_project(
    project_root: Path, result: runtime_refresh.RefreshResult
) -> None:
    """Re-apply Project Initialization after the Sandbox replacement has settled.

    A failure keeps the Sandbox and fails the command with the container outcome in the
    message. Tracked files are never rewritten.
    """
    prefix = f"Sandbox refreshed ({result.message}), but Project Initialization failed"
    try:
        facts = init_cmd.ProjectFacts(init_cmd.sandbox_git_version(result.image.selected_id))
        with host_lifecycle_lock("session refresh"):
            outcomes = init_cmd.reinitialize_project(project_root, facts)
    except (OSError, subprocess.SubprocessError, ValueError, LifecycleLockError) as exc:
        raise SessionError(f"{prefix}: {exc}; run `booley init` on the host") from exc
    failed = [f"{step.name}: {step.detail}" for step in outcomes if step.status == "err"]
    if failed:
        raise SessionError(f"{prefix}: {'; '.join(failed)}; run `booley init` on the host")


def refresh(
    project_root: Path,
    *,
    verbose: bool = False,
    before_stop: Callable[[Sandbox], None] | None = None,
) -> runtime_refresh.RefreshResult:
    """Refresh the selected image and replace its Sandbox, then re-apply Project files."""
    result = runtime_refresh.refresh(
        project_root, _RuntimeImages(), verbose=verbose, before_stop=before_stop
    )
    _initialize_refreshed_project(project_root, result)
    return result
