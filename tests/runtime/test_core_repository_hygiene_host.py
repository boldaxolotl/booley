"""Cases from ``test_core_repository_hygiene.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("isolated_git_attributes")
