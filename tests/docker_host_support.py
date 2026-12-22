"""Fakes of the Docker host's memory readings, for Sandbox specs with ``[sandbox].memory``."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.runtime.images import project_image as pi

_GIB = 1024**3


def fake_docker_host(
    monkeypatch: pytest.MonkeyPatch, *, memory_gib: int = 32, swap_gib: int = 16
) -> list[str]:
    """Answer the Docker-host memory probe without Docker; return the images it was asked."""
    images: list[str] = []

    def probe(image: str) -> SimpleNamespace:
        images.append(image)
        return SimpleNamespace(memory_bytes=memory_gib * _GIB, swap_bytes=swap_gib * _GIB)

    monkeypatch.setattr(pi, "probe_docker_host_memory", probe, raising=False)
    return images


def fake_sandbox_meminfo(
    monkeypatch: pytest.MonkeyPatch, directory: Path, *, memory_gib: int = 32, swap_gib: int = 16
) -> None:
    """Answer the memory reading Doctor takes inside the Sandbox, from a file in *directory*."""
    meminfo = directory / "meminfo"
    kib = _GIB // 1024
    meminfo.write_bytes(
        f"MemTotal: {memory_gib * kib} kB\nSwapTotal: {swap_gib * kib} kB\n".encode()
    )
    owner = importlib.import_module("booley.runtime.sandbox_resources")
    monkeypatch.setattr(owner, "_PROC_MEMINFO", meminfo)  # boundary: the host's /proc/meminfo
