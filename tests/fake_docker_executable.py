"""The shared fake of the Docker CLI boundary: a ``docker`` program on ``PATH``.

Its per-test state holds images, tags,
containers, networks and volumes. A ``run`` container reports the ``Config.Image``,
``User``, ``WorkingDir``, ``HostConfig`` hardening and memory, and mount ``RW`` and
volume ``Name`` that Docker derives from its options. This module is also that program, run as
``python -I <module> <state folder> <docker arguments>``.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # the program imports the standard library only
    from types import ModuleType

    import pytest

_State = dict[str, Any]
_Result = tuple[int, str, str]
_which = shutil.which  # tests patch ``shutil.which``; the Windows launcher lookup must not
_LABEL_FIELD = re.compile(r'\{\{\.Label "([^"]+)"\}\}')
_JSON_LABEL = re.compile(r'\{\{json \(index \.Config\.Labels "([^"]+)"\)\}\}')
_IN_PROCESS_LOCK = threading.Lock()
_FAKE_IN_PROCESS_PID = 4_194_305
_SAFE_STREAMS = (None, subprocess.DEVNULL, subprocess.PIPE)


def _record(value: Any) -> _State:
    return {"Image": value} if isinstance(value, str) else value


def _network(value: Any) -> _State:
    """A network is its labels, or a record with ``Labels``, ``Internal`` and ``Options``."""
    return value if {"Labels", "Internal", "Options"} & set(value) else {"Labels": value}


def image_row(repository: str, tag: str, image_id: str, eol: str = "\n") -> str:
    """One ``docker image ls --format '{{json .}}'`` row, escaped as Docker escapes it."""
    row = json.dumps({"ID": image_id, "Repository": repository, "Tag": tag}, separators=(",", ":"))
    return row.replace("<", "\\u003c").replace(">", "\\u003e") + eol


def registry_image(
    reference: str, labels: Mapping[str, str], *, index: str = "a" * 64, image: str = "b" * 64
) -> dict[str, Any]:
    """``imagetools inspect`` documents of one image by reply words: index, manifest, config."""
    name = reference.partition("@")[0]
    repository = name.rpartition(":")[0] if ":" in name.rpartition("/")[2] else name
    child_reference = f"{repository}@sha256:{image}"
    oci, platform = "application/vnd.oci.image", {"os": "linux", "architecture": "amd64"}
    child = {"mediaType": f"{oci}.manifest.v1+json", "digest": f"sha256:{image}"}
    top = {"schemaVersion": 2, "mediaType": f"{oci}.index.v1+json", "digest": f"sha256:{index}"}
    config = {"mediaType": f"{oci}.config.v1+json", "digest": f"sha256:{'c' * 64}"}
    manifest = {"schemaVersion": 2, "mediaType": f"{oci}.manifest.v1+json", "config": config}
    return {
        f"imagetools inspect {reference} {{{{json .Manifest}}}}": top
        | {"manifests": [child | {"platform": platform}]},
        f"imagetools inspect {child_reference} --raw": manifest,
        f"imagetools inspect {child_reference} {{{{json .Image}}}}": platform
        | {"config": {"Labels": dict(labels)}},
    }


def registry_replies(documents: Mapping[str, Any]) -> dict[str, tuple[int, str]]:
    """``install_fake_docker`` rules serving *documents*; a ``str`` is served as it is."""
    return {k: (0, v if isinstance(v, str) else json.dumps(v)) for k, v in documents.items()}


def _id(value: Any) -> str:
    return value if isinstance(value, str) else value["Id"]


def _find(images: _State, reference: str) -> str | None:
    if reference in images:
        return reference
    return next((key for key, value in images.items() if _id(value) == reference), None)


def _layers(value: Any) -> list[str]:
    return [value] if isinstance(value, str) else value.get("Layers", [value["Id"]])


def _container(containers: _State, reference: str) -> str | None:
    """A container's name, given its name or ``Id``."""
    if reference in containers:
        return reference
    return next((n for n, v in containers.items() if _record(v).get("Id") == reference), None)


def _container_document(name: str, record: _State) -> _State:
    """``container inspect``; an ``Inspect`` document overrides what the record derives."""
    inspect = record.get("Inspect", {})
    running = {"Running": record.get("Running", True)}
    return {
        "Id": record.get("Id", name),
        "Name": f"/{name}",
        "Created": "2026-01-01T00:00:00Z",
        "Image": record["Image"],
        "Config": {"Labels": record.get("Labels", {})}
        | record.get("RunConfig", {})
        | ({"Env": record["Env"]} if "Env" in record else {}),
        **({"HostConfig": record["HostConfig"]} if "HostConfig" in record else {}),
        "Mounts": record.get("Mounts", []),
        **inspect,
        "State": {"StartedAt": "2026-01-01T00:00:01Z", **inspect.get("State", {}), **running},
        "NetworkSettings": {"Networks": {net: {} for net in record.get("Networks", [])}},
    }


def _container_answers(name: str, value: Any, template: str | None) -> dict[str | None, str]:
    record = _record(value)
    document = _container_document(name, record)
    image = record["Image"]
    answers: dict[str | None, str] = {
        None: json.dumps([document]),
        "{{json .}}": json.dumps(document),
    }
    labels = json.dumps(document["Config"].get("Labels", {}))
    answers |= {"{{.Image}}": image, "{{json .Image}}": json.dumps(image)}
    answers["{{.State.Running}}"] = json.dumps(document["State"]["Running"])
    answers["{{json .Config.Labels}}"] = labels
    answers["{{json .NetworkSettings.Networks}}"] = json.dumps(
        document["NetworkSettings"]["Networks"]
    )
    return answers | _label_answer(document["Config"], template)


def _label_answer(config: _State, template: str | None) -> dict[str | None, str]:
    """The answer to a one-label template; a raw map renders a missing key as ``null``."""
    label = _JSON_LABEL.fullmatch(template or "")
    return {template: json.dumps(config.get("Labels", {}).get(label.group(1)))} if label else {}


def _image_answers(_key: str, value: Any, template: str | None) -> dict[str | None, str]:
    record = {} if isinstance(value, str) else value
    layers = _layers(value)
    config = {"Labels": record.get("Labels", {}), "Env": record.get("Env", [])}
    document = {"Id": _id(value), "Config": config, "RootFS": {"Layers": layers}}
    answers: dict[str | None, str] = {
        None: json.dumps([document]),
        "{{json .}}": json.dumps(document),
        "{{.Id}}": _id(value),
        "{{json .Id}}": json.dumps(_id(value)),
        "{{len .RootFS.Layers}}": str(len(layers)),
        "{{json .RepoDigests}}": "[]",
    }
    return answers | _label_answer(config, template)


def _inspect(state: _State, args: list[str]) -> _Result:
    template = None
    for flag in ("--format", "-f"):
        if flag in args:
            at = args.index(flag)
            template = args[at + 1]
            del args[at : at + 2]
    reference = next(word for word in args[2:] if not word.startswith("-"))
    if "<none>" in reference:
        return 1, "", f"Error response from daemon: invalid reference format: {reference}\n"
    containers = args[0] == "container"
    values = state["containers" if containers else "images"]
    key = (_container if containers else _find)(values, reference)
    if key is None and not containers:  # a listed ``name:latest`` also names ``name``
        key = _find(values, reference.removesuffix(":latest"))
    if key is None:
        return 1, "", f"Error: No such {'container' if containers else 'image'}: {reference}\n"
    answers = (_container_answers if containers else _image_answers)(key, values[key], template)
    if template in answers:
        return 0, answers[template] + "\n", ""
    return 2, "", f"fake docker: unsupported {args[0]} inspect template: {template}\n"


def _list_images(state: _State, args: list[str]) -> _Result:
    images, eol = state["images"], state["eol"]
    ids = [_id(value) for value in images.values()]

    def shown(image_id: str) -> str:  # Docker shortens IDs unless asked not to
        return image_id if "--no-trunc" in args else image_id.removeprefix("sha256:")[:12]

    if "--quiet" in args:
        return 0, "".join(f"{shown(image_id)}{eol}" for image_id in sorted(set(ids))), ""
    template = args[args.index("--format") + 1] if "--format" in args else "{{json .}}"
    out = ""
    for reference, value in sorted(images.items()):
        if reference == _id(value):  # an image no tag names
            if ids.count(reference) > 1:
                continue
            repository, tag = "<none>", "<none>"
        else:
            repository, tag = (reference if ":" in reference else f"{reference}:latest").rsplit(
                ":", 1
            )
        if template == "{{json .}}":
            out += image_row(repository, tag, shown(_id(value)), eol)
            continue
        size = "1GB" if isinstance(value, str) else value.get("Size", "1GB")
        fields = {"ID": shown(_id(value)), "Repository": repository, "Tag": tag, "Size": size}
        line = template
        for name, text in fields.items():
            line = line.replace("{{." + name + "}}", text)
        out += line + eol
    return 0, out, ""


def _matching(state: _State, kind: str, args: list[str]) -> list[tuple[str, _State]] | _Result:
    """The ``kind`` records the ``--filter`` words select, or the failure answer."""
    filters = [args[at + 1] for at, word in enumerate(args) if word == "--filter"]
    found = []
    for name, value in state[kind + "s"].items():
        if kind == "container":
            record = _record(value)
            if not {"-a", "-aq", "--all"} & set(args) and not record.get("Running", True):
                continue
        else:
            record = _network(value) if kind == "network" else {"Labels": value}
        matches = True
        for text in filters:
            key, _, wanted = text.partition("=")
            if key == "label":
                label, equals, expected = wanted.partition("=")
                labels = record.get("Labels", {})
                matches &= label in labels and (not equals or labels[label] == expected)
            elif key == "volume":
                matches &= wanted in record.get("Volumes", ())
            else:
                return 2, "", f"fake docker: unsupported filter: {text}\n"
        if matches:
            found.append((name, record))
    return found


def _list_named(state: _State, args: list[str]) -> _Result:
    """``container ls``, ``volume ls`` and ``network ls`` with label and volume filters."""
    found = _matching(state, args[0], args)
    if isinstance(found, tuple):
        return found
    return 0, "".join(name + state["eol"] for name, _ in found), ""


def _list_processes(state: _State, args: list[str]) -> _Result:
    """``ps``: the ``{{.ID}}``, ``{{.Names}}``, ``{{.State}}`` and ``{{.Label}}`` fields."""
    found = _matching(state, "container", args)
    if isinstance(found, tuple):
        return found
    out = ""
    for name, record in sorted(found):
        status = record.get("State") or ("running" if record.get("Running", True) else "exited")
        line = args[args.index("--format") + 1]
        for field, text in (("ID", record.get("Id", name)), ("Names", name), ("State", status)):
            line = line.replace("{{." + field + "}}", text)
        for label in _LABEL_FIELD.findall(line):
            line = line.replace(
                f'{{{{.Label "{label}"}}}}', record.get("Labels", {}).get(label, "")
            )
        out += line + state["eol"]
    return 0, out, ""


def _pairs(args: list[str], flag: str) -> dict[str, str]:
    """The ``key=value`` words that follow each *flag*."""
    return dict(a.split("=", 1) for p, a in itertools.pairwise(args) if p == flag)


_RUN_FLAGS = {
    "-d",
    "--detach",
    "--rm",
    "--init",
    "--read-only",
    "-i",
    "-t",
    "--privileged",
}  # `run` options without a value


def _run(state: _State, args: list[str], environ: Mapping[str, str] | None = None) -> _Result:
    """``run [OPTIONS] IMAGE [COMMAND...]``: a running container of a stored image."""
    source_env = os.environ if environ is None else environ
    at = 1
    while args[at].startswith("-"):
        at += 1 if args[at] in _RUN_FLAGS or "=" in args[at] else 2
    key = _find(state["images"], args[at])
    if key is None:
        return 1, "", f"Unable to find image {args[at]!r} locally\n"
    networks = [args[at + 1] for at, word in enumerate(args) if word == "--network"]
    record = {"Image": _id(state["images"][key]), "Labels": _pairs(args, "--label")}
    mounts = [
        dict(w.partition("=")[::2] for w in a.split(","))
        for p, a in itertools.pairwise(args)
        if p == "--mount"
    ]
    record["Mounts"] = [
        {"Type": m["type"], "Source": m["source"], "Destination": m["target"]}
        | ({"Name": m["source"]} if m["type"] == "volume" else {})
        | {"RW": "readonly" not in m}
        for m in mounts
    ]
    words = [word for flag, word in itertools.pairwise(args) if flag == "-e"]
    env = [w if "=" in w else f"{w}={source_env[w]}" for w in words if "=" in w or w in source_env]
    if env:
        record["Env"] = env
    record |= _run_configuration(args[1:at], args[at])
    edits, state["after_run"] = state["after_run"], {}
    created = record | {"Networks": networks} | edits
    state["containers"][args[args.index("--name") + 1]] = created
    return 0, "", ""


_UNITS = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _bytes(size: str) -> int:
    """A ``--memory`` value such as ``8g`` in bytes."""
    unit = size[-1].lower()
    return int(size[:-1]) * _UNITS[unit] if unit in _UNITS else int(size)


def _run_configuration(options: list[str], image: str) -> _State:
    """The ``Config`` and ``HostConfig`` Docker derives from ``run`` options."""
    values: dict[str, list[str]] = {}
    for flag, value in itertools.pairwise(options):
        if flag.startswith("--") and flag not in _RUN_FLAGS:
            values.setdefault(flag, []).append(value)
    config = {"Image": image}
    for flag, key in (("--user", "User"), ("--workdir", "WorkingDir")):
        if flag in values:
            config[key] = values[flag][-1]
    host: _State = {
        "Init": True if "--init" in options else None,
        "CapDrop": values.get("--cap-drop", []),
        "SecurityOpt": values.get("--security-opt", []),
        "Privileged": "--privileged" in options,
        "PublishAllPorts": False,
    }
    for flag, key in (("--memory", "Memory"), ("--memory-swap", "MemorySwap")):
        host[key] = _bytes(values[flag][-1]) if flag in values else 0
    if "--pids-limit" in values:
        host["PidsLimit"] = int(values["--pids-limit"][-1])
    return {"RunConfig": config, "HostConfig": host}


def _change_container(state: _State, args: list[str]) -> _Result:
    """``rm [-f]``, ``start`` and ``stop`` of one container."""
    name = _container(state["containers"], args[-1])
    if name is None:
        return 1, "", f"Error: No such container: {args[-1]}\n"
    if args[0] == "rm":
        del state["containers"][name]
    else:
        record = _record(state["containers"][name]) | {"Running": args[0] == "start"}
        state["containers"][name] = record
    return 0, args[-1] + "\n", ""


def _rename(state: _State, args: list[str]) -> _Result:
    """``rename <container> <new name>``."""
    containers, (source, target) = state["containers"], args[1:]
    name = _container(containers, source)
    if name is None:
        return 1, "", f"Error response from daemon: No such container: {source}\n"
    if target in containers:
        conflict = f'Conflict. The container name "/{target}" is already in use'
        return 1, "", f"Error response from daemon: {conflict}\n"
    containers[target] = containers.pop(name)
    return 0, "", ""


def _create_container(state: _State, args: list[str]) -> _Result:
    """``container create``: a stopped container holding the image's ``Files``."""
    key = _find(state["images"], args[-1])
    if key is None:
        return 1, "", f"Error: No such image: {args[-1]}\n"
    image = state["images"][key]
    state["counter"] += 1
    name = f"inert-{state['counter']}"
    record = {} if isinstance(image, str) else image
    # An image's declared VOLUME paths each get an anonymous volume, as Docker does.
    anonymous = [f"{name}-anonymous-{index}" for index, _ in enumerate(record.get("Volumes", ()))]
    for volume in anonymous:
        state["volumes"][volume] = {}
    state["containers"][name] = {
        "Image": _id(image),
        "Running": False,
        "Files": record.get("Files", {}),
        "Anonymous": anonymous,
    }
    return 0, name + "\n", ""


def _copy_out(state: _State, args: list[str]) -> _Result:
    """``container cp <container>:<path> <destination>``: out of a container only."""
    reference, _, source = args[-2].partition(":")
    name = _container(state["containers"], reference)
    if name is None:
        return 1, "", f"Error: No such container: {reference}\n"
    files = _record(state["containers"][name]).get("Files", {})
    if source not in files:
        missing = f"Could not find the file {source} in container {reference}"
        return 1, "", f"Error response from daemon: {missing}\n"
    Path(args[-1]).write_bytes(files[source].encode("utf-8"))
    return 0, "", ""


def _remove_container(state: _State, args: list[str]) -> _Result:
    name = _container(state["containers"], args[-1])
    anonymous = [] if name is None else _record(state["containers"][name]).get("Anonymous", [])
    result = _change_container(state, args[1:])
    if result[0] == 0 and "-v" in args:
        for volume in anonymous:
            state["volumes"].pop(volume, None)
    return result


def _network_command(state: _State, args: list[str]) -> _Result:
    """``network create``, ``rm``, ``connect`` and ``inspect``."""
    verb, networks = args[1], state["networks"]
    name = args[-1]
    if verb == "create":
        record = {"Internal": "--internal" in args, "Options": _pairs(args, "--opt")}
        networks[name] = record | {"Labels": _pairs(args, "--label")}
        return 0, name + "\n", ""
    if verb == "connect":
        name = args[-2]
    elif verb == "inspect":
        name = next(word for word in args[2:] if not word.startswith("-"))
    if name not in networks:
        return 1, "", f"Error response from daemon: network {name} not found\n"
    if verb == "rm":
        del networks[name]
    elif verb == "connect":
        container = _record(state["containers"][args[-1]])
        container["Networks"] = [*container.get("Networks", []), name]
        state["containers"][args[-1]] = container
    else:
        record = _network(networks[name])
        fields = {
            "{{.Internal}}": record.get("Internal", False),
            "{{json .Labels}}": record.get("Labels", {}),
            "{{json .Options}}": record.get("Options", {}),
        }
        for template, value in fields.items():
            if template in args:
                return 0, json.dumps(value) + "\n", ""
        attached = {
            f"id-{n}": {"Name": n}
            for n, value in state["containers"].items()
            if _record(value).get("Running", True) and name in _record(value).get("Networks", [])
        }
        document = {"Internal": record.get("Internal", False), "Containers": attached}
        document["Options"] = record.get("Options", {})
        return 0, json.dumps(document) + "\n", ""
    return 0, "", ""


def _pull(state: _State, args: list[str]) -> _Result:
    if args[-1] not in state["images"]:
        state["counter"] += 1
        state["images"][args[-1]] = f"sha256:{state['counter']:064x}"
    return 0, "", ""


def _tag(state: _State, args: list[str]) -> _Result:
    source, target = args[-2:]
    key = _find(state["images"], source)
    if key is None:
        return 1, "", f"Error: No such image: {source}\n"
    state["images"][target] = state["images"][key]
    return 0, "", ""


def _remove(state: _State, args: list[str]) -> _Result:
    images, reference = state["images"], args[-1]
    key = _find(images, reference)
    if key is None:
        return 1, "", f"Error: No such image: {reference}\n"
    used = [c if isinstance(c, str) else c["Image"] for c in state["containers"].values()]
    if key == reference and reference != _id(images[key]):  # a tag: untag only
        image_id = _id(images[reference])
        has_other_tag = any(
            _id(value) == image_id and name not in (reference, image_id) and "<none>" not in name
            for name, value in images.items()
        )
        if not has_other_tag and image_id in used and not ({"-f", "--force"} & set(args)):
            return 1, "", f"conflict: unable to delete {reference} (used by a container)\n"
        images.pop(reference)
        if not has_other_tag:
            images.pop(image_id, None)  # the last tag of an image deletes it
        return 0, "", ""
    if reference in used:
        return 1, "", f"conflict: unable to delete {reference} (used by a container)\n"
    if sum(_id(value) == reference for name, value in images.items() if name != reference) > 1:
        return 1, "", "must be forced: image is referenced in multiple repositories\n"
    state["images"] = {name: v for name, v in images.items() if _id(v) != reference}
    return 0, "", ""


def _build(state: _State, args: list[str]) -> _Result:
    images = state["images"]
    labels = _pairs(args, "--label")
    recipe = Path(args[args.index("-f") + 1]).read_text(encoding="utf-8")
    final = [line.split()[1] for line in recipe.splitlines() if line.startswith("FROM ")][-1]
    parent = _pairs(args, "--build-context").get(final, final).removeprefix("docker-image://")
    state["counter"] += 1
    number = state["counter"]
    key = _find(images, parent) or _find(images, parent.removesuffix(":latest"))
    layers = _layers(images[key]) if key else [f"sha256:layer-{number}"]
    manifest_id = f"sha256:{number:064x}"
    built = {"Id": manifest_id, "Labels": labels, "Layers": layers, "Parent": parent}
    output = manifest_id if "--iidfile" in args else args[args.index("-t") + 1]
    iid_value = f"sha256:c{number:063x}" if state.get("containerd_store") else output
    if "--iidfile" in args:
        Path(args[args.index("--iidfile") + 1]).write_text(iid_value, encoding="utf-8")
    if "--metadata-file" in args:
        metadata = {
            "containerimage.digest": manifest_id,
            "containerimage.config.digest": iid_value,
        }
        Path(args[args.index("--metadata-file") + 1]).write_text(
            json.dumps(metadata), encoding="utf-8"
        )
    images[output] = built
    edits, state["after_build"] = state["after_build"], {}
    for reference, fields in edits.items():
        target = output if reference == "<output>" else reference
        if fields is None:
            images.pop(target, None)
        else:
            images[target].update(fields)
    return 0, "", ""


def _remove_volume(state: _State, args: list[str]) -> _Result:
    name = args[-1]
    if name not in state["volumes"]:
        return 1, "", f"Error response from daemon: get {name}: no such volume\n"
    records = [c for c in state["containers"].values() if not isinstance(c, str)]
    if any(name in record.get("Volumes", ()) for record in records):
        return 1, "", f"Error response from daemon: remove {name}: volume is in use\n"
    del state["volumes"][name]
    return 0, name + state["eol"], ""


def _exec(state: _State, args: list[str]) -> _Result:
    """``exec [OPTIONS] <container> python3 ...``, run here by this interpreter.

    The options are ``-i``, ``-e KEY=VALUE``, ``--workdir DIR`` and ``--user NAME``. The
    command sees this program's environment plus the ``-e`` pairs and starts in the
    ``--workdir`` folder; ``--user`` is ignored. A container has no other command.
    With ``-i`` the command is left in ``state["stream"]`` to run on this program's stdio.
    """
    environment, folder, at = dict(os.environ), None, 1
    while args[at] in {"-i", "-e", "--user", "--workdir"}:
        if args[at] == "-e":
            key, _, value = args[at + 1].partition("=")
            environment[key] = value
        elif args[at] == "--workdir":
            folder = args[at + 1]
        at += 1 if args[at] == "-i" else 2
    reference, command = args[at], args[at + 1 :]
    if reference.startswith("-"):
        return 2, "", f"fake docker: unsupported exec option: {reference}\n"
    name = _container(state["containers"], reference)
    if name is None:
        return 1, "", f"Error response from daemon: No such container: {reference}\n"
    if not _record(state["containers"][name]).get("Running", True):
        return 1, "", f"Error response from daemon: container {reference} is not running\n"
    if command[:1] != ["python3"]:
        return 2, "", f"fake docker: unsupported exec command: {shlex.join(command)}\n"
    if "-i" in args[1:at]:
        state["stream"] = {"command": command[1:], "env": environment, "cwd": folder}
        return 0, "", ""
    # Kept on run: the fake is a stdlib-only program and cannot import the shared helper.
    done = subprocess.run(
        [sys.executable, *command[1:]],
        env=environment,
        cwd=folder,
        capture_output=True,
        text=True,
        timeout=60,  # only stops a hang of a command whose caller was killed
        check=False,
    )
    return done.returncode, done.stdout, done.stderr


def _stream(command: list[str], env: dict[str, str], cwd: str | None) -> int:
    """Run an ``exec -i`` command on this program's stdin, stdout and stderr."""
    argv = [sys.executable, *command]
    if os.name != "nt":
        if cwd:
            os.chdir(cwd)
        os.execve(sys.executable, argv, env)  # killing ``docker`` then ends the command too
    # Windows has no exec that keeps the process.
    return subprocess.run(argv, env=env, cwd=cwd, check=False).returncode


def _disk_usage(state: _State, args: list[str]) -> _Result:
    """``system df --verbose --format '{{json .}}'``, as far as the volume sizes."""
    volumes = [{"Name": name, "Size": "1GB"} for name in state["volumes"]]
    return 0, json.dumps({"Volumes": volumes}) + "\n", ""


_VERBS = {
    ("image", "inspect"): _inspect,
    ("container", "inspect"): _inspect,
    ("image", "ls"): _list_images,
    ("container", "ls"): _list_named,
    ("container", "create"): _create_container,
    ("container", "run"): lambda state, args: _run(state, args[1:]),
    ("container", "cp"): _copy_out,
    ("container", "rm"): _remove_container,
    ("volume", "ls"): _list_named,
    ("network", "ls"): _list_named,
    ("image", "tag"): _tag,
    ("image", "rm"): _remove,
    ("volume", "rm"): _remove_volume,
    ("system", "df"): _disk_usage,
    ("network", "create"): _network_command,
    ("network", "rm"): _network_command,
    ("network", "connect"): _network_command,
    ("network", "inspect"): _network_command,
    ("tag",): _tag,
    ("build",): _build,
    ("pull",): _pull,
    ("ps",): _list_processes,
    ("exec",): _exec,
    ("run",): _run,
    ("rename",): _rename,
    ("rm",): _change_container,
    ("start",): _change_container,
    ("stop",): _change_container,
}


def _holds(words: str, command: list[str]) -> bool:
    """Whether *command* holds every word, also as a word inside one argument."""
    return set(words.split()) <= set(" ".join(command).split())


def _answer(
    here: Path, state: _State, command: list[str], environ: Mapping[str, str] | None = None
) -> _Result:
    path = here / "fake_docker_replies.json"
    replies = json.loads(path.read_text(encoding="utf-8"))
    matching = [key for key in replies if _holds(key, command)]
    if matching:  # the most words win, then the later rule
        best = max(reversed(matching), key=lambda key: len(key.split()))
        rule = replies[best]
        if isinstance(rule[0], list):  # answers in turn; the last one repeats
            replies[best] = rule[1:] or rule
            path.write_bytes(json.dumps(replies).encode("utf-8"))
            rule = rule[0]
        code, *texts = rule
        if len(texts) == 2:
            return code, texts[0], texts[1]
        text = texts[0] + "\n" if texts[0] else ""
        return (code, text, "") if code == 0 else (code, "", text)
    if not state["serve"]:
        return 0, "", ""
    verb = tuple(command[:2])
    if verb == ("container", "run") or command[:1] == ["run"]:
        return _run(state, list(command[1:] if verb == ("container", "run") else command), environ)
    serve = _VERBS.get(verb) or _VERBS.get(tuple(command[:1]))
    if serve:
        return serve(state, list(command))
    return 2, "", f"fake docker: unsupported command: {' '.join(command)}\n"


def _serve_in_process(
    here: Path, command: list[str], environ: Mapping[str, str] | None = None
) -> tuple[int, bytes, bytes] | None:
    """Serve *command* in-process when safe; return ``None`` to fall back to a subprocess."""
    if command[:1] == ["exec"]:
        return None
    source_env = os.environ if environ is None else environ
    with _IN_PROCESS_LOCK:
        state_path = here / "fake_docker_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state["pause"] and _holds(" ".join(state["pause"]), command):
            return None
        with (here / "fake_docker_calls.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(command) + "\n")
        seen = {name: value for name, value in source_env.items() if name.startswith("DOCKER_")}
        with (here / "fake_docker_environments.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(seen) + "\n")
        if command[:1] == ["build"]:
            (here / "build-started").touch()
        try:
            code, out, err = _answer(here, state, command, source_env)
        except Exception:  # noqa: BLE001 — match subprocess crash (exit 1 + traceback on stderr)
            return 1, b"", traceback.format_exc().encode("utf-8", "replace")
        state_path.write_bytes(json.dumps(state).encode("utf-8"))
        if state["remove_after"] and _holds(state["remove_after"], command):
            for name in ("docker", "docker.cmd"):
                (here / name).unlink(missing_ok=True)
    return code, out.encode("utf-8", "surrogateescape"), err.encode("utf-8", "surrogateescape")


def _wait_for(marker: Path, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not marker.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"no {marker.name} marker within {seconds} s")
        time.sleep(0.01)


def _serve_call(here: Path, command: list[str]) -> int:
    with (here / "fake_docker_calls.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(command) + "\n")
    seen = {name: value for name, value in os.environ.items() if name.startswith("DOCKER_")}
    with (here / "fake_docker_environments.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(seen) + "\n")
    if command[:1] == ["build"]:
        (here / "build-started").touch()
    state_path = here / "fake_docker_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    code, out, err = _answer(here, state, command)
    pause = bool(state["pause"]) and _holds(" ".join(state["pause"]), command)
    if pause:
        state["pause"] = []
    stream = state.pop("stream", None)
    state_path.write_bytes(json.dumps(state).encode("utf-8"))
    if stream:
        return _stream(**stream)
    # bytes: Docker's line ends on Windows too, and a reply may hold a byte that is not UTF-8
    sys.stdout.buffer.write(out.encode("utf-8", "surrogateescape"))
    sys.stderr.buffer.write(err.encode("utf-8", "surrogateescape"))
    if state["remove_after"] and _holds(state["remove_after"], command):
        for name in ("docker", "docker.cmd"):
            (here / name).unlink(missing_ok=True)
    if pause:
        (here / "paused").touch()
        _wait_for(here / "resumed", state["deadline"])
    return code


class _Section(MutableMapping[str, Any]):
    """A JSON file, or one section of it; set and delete persist, nested edits do not."""

    def __init__(self, path: Path, section: str | None = None) -> None:
        self.path, self.section = path, section

    def _read(self) -> _State:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return data if self.section is None else data[self.section]

    def replace(self, value: Any) -> None:
        if self.section is not None:
            value = json.loads(self.path.read_text(encoding="utf-8")) | {self.section: value}
        self.path.write_bytes(json.dumps(value).encode("utf-8"))

    def __getitem__(self, key: str) -> Any:
        return self._read()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.replace(self._read() | {key: value})

    def __delitem__(self, key: str) -> None:
        data = self._read()
        del data[key]
        self.replace(data)

    def __iter__(self) -> Iterator[str]:
        return iter(self._read())

    def __len__(self) -> int:
        return len(self._read())


def _state_section(name: str) -> property:
    def read(self: FakeDocker) -> _Section:
        return _Section(self.state_path, name)

    def assign(self: FakeDocker, value: Mapping[str, Any]) -> None:
        read(self).replace(dict(value))

    return property(read, assign)


def _setting(name: str) -> property:
    def read(self: FakeDocker) -> Any:
        return _Section(self.state_path)[name]

    def assign(self: FakeDocker, value: Any) -> None:
        _Section(self.state_path)[name] = value

    return property(read, assign)


def _program(folder: Path) -> list[str]:
    return [sys.executable, "-I", __file__, str(folder)]


class FakeDocker:
    """The installed fake: its program name and path, state, reply rules and call log."""

    images = _state_section("images")  # reference or ID -> ID, or an inspect record
    # name -> image ID, or Image/Running/Labels/Volumes/Networks/State/Id/Mounts/Inspect
    containers = _state_section("containers")
    networks = _state_section("networks")  # name -> labels, or Labels/Internal/Options
    volumes = _state_section("volumes")  # name -> labels
    eol = _setting("eol")  # the line end of every listing
    after_build = _setting("after_build")  # edits applied once after the next build
    after_run = _setting("after_run")  # fields merged once into the next ``run``'s container
    remove_after = _setting("remove_after")  # words of the last call before the CLI is gone
    containerd_store = _setting("containerd_store")  # write config digest to --iidfile

    def __init__(self, path: Path) -> None:
        self.path, self.name = path, path.name
        self.build_marker = path.parent / "build-started"
        self.replies_path = path.parent / "fake_docker_replies.json"  # reread on every call
        self.state_path = path.parent / "fake_docker_state.json"
        self.replies = _Section(self.replies_path)
        self._errors: list[tuple[str, Exception]] = []
        self._timeouts: dict[str, int] = {}

    @property
    def calls(self) -> list[list[str]]:
        """Every argument list the program was called with, in order."""
        log = (self.path.parent / "fake_docker_calls.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in log.splitlines()]

    @property
    def docker_environments(self) -> list[dict[str, str]]:
        """The ``DOCKER_*`` variables each call saw, in call order."""
        log = (self.path.parent / "fake_docker_environments.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in log.splitlines()]

    @property
    def built(self) -> bool:
        return self.build_marker.exists()

    def forget_calls(self) -> None:
        for log in ("fake_docker_calls.jsonl", "fake_docker_environments.jsonl"):
            (self.path.parent / log).write_bytes(b"")

    def removals(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["image", "rm"]]

    def answer(self, *words: str, code: int = 0, stdout: str = "", stderr: str = "") -> None:
        """Answer every call whose arguments hold all *words* instead of serving the state."""
        self.replies[" ".join(words)] = [code, stdout, stderr]

    def answer_in_turn(self, *words: str, answers: Iterable[tuple[int, str, str]]) -> None:
        """Answer successive calls holding all *words* with *answers*; the last one repeats."""
        self.replies[" ".join(words)] = [list(answer) for answer in answers]

    def raise_on(self, *words: str, error: Exception) -> None:
        """Make ``runner`` raise *error* for a call holding all *words*, as a timeout does."""
        self._errors.append((" ".join(words), error))

    def time_out(self, *words: str, times: int) -> None:
        """Make ``runner`` time out, without waiting, on the next *times* calls holding *words*."""
        self._timeouts[" ".join(words)] = times

    @contextmanager
    def absent(self) -> Iterator[None]:
        """No Docker CLI is installed for the body."""
        hidden = self.path.rename(self.path.with_name("hidden-docker"))
        try:
            yield
        finally:
            hidden.rename(self.path)

    def pause_after(self, *words: str) -> None:
        """Hold the next call holding *words*, once answered, until :meth:`resume`."""
        from tests.time_budget import hang_guard_s

        for marker in ("paused", "resumed"):
            (self.path.parent / marker).unlink(missing_ok=True)
        self._deadline = hang_guard_s()
        _Section(self.state_path).update(pause=list(words), deadline=self._deadline)

    def wait_until_paused(self) -> None:
        # Not the state file: the paused operation's calls may be rewriting it.
        _wait_for(self.path.parent / "paused", self._deadline)

    def resume(self) -> None:
        (self.path.parent / "resumed").touch()

    def add_headless_session(
        self, root: Path, *, running: bool = True, networks: tuple[str, ...] = ()
    ) -> str:
        """Add the headless Session `session up` starts for *root*; return its name.

        Its labels and `/work` bind carry the canonical root, so it stays identified
        after the Project directory is deleted.
        """
        from booley.core.project_identity import project_label_id
        from booley.runtime.session.session_runtime import session_container_name

        name, canonical = session_container_name(root), str(root.resolve())
        self.containers[name] = {
            "Id": f"id-{name}",
            "Image": "sha256:session",
            "Labels": {
                "booley.role": "interactive",
                "booley.project-id": project_label_id(canonical),
            },
            "Mounts": [{"Type": "bind", "Destination": "/work", "Source": canonical}],
            "Running": running,
            "Networks": list(networks),
        }
        return name

    def route_run_docker(self, monkeypatch: pytest.MonkeyPatch, *modules: ModuleType) -> None:
        """Serve the host Docker helpers from :meth:`runner`, so ``raise_on`` reaches them.

        *modules* are those that call ``run_captured_bounded`` for Docker themselves.
        Only for a failure no program can show in time.
        """
        from booley.runtime import host_docker

        monkeypatch.setattr(  # boundary: runs the Docker CLI; its 30 s deadline cannot elapse here
            host_docker,
            "run_docker",
            lambda args, *, timeout=30, executable="docker": self.runner(args, timeout),
        )
        real = host_docker.run_captured_bounded

        def captured(argv: list[str], *, timeout: float, **options: Any) -> Any:
            if Path(argv[0]).stem == "docker":
                return self.runner(argv[1:], timeout)
            return real(argv, timeout=timeout, **options)

        for module in modules:
            monkeypatch.setattr(  # boundary: runs the Docker CLI; its deadline cannot elapse here
                module, "run_captured_bounded", captured
            )

    def runner(self, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        """The injected-runner front end, for production code that takes a Docker runner."""
        if not self.path.exists():
            raise FileNotFoundError(2, "No such file or directory", "docker")
        for words, error in self._errors:
            if _holds(words, args):
                raise error
        for words, left in self._timeouts.items():
            if left and _holds(words, args):
                self._timeouts[words] = left - 1
                raise subprocess.TimeoutExpired(["docker", *args], timeout)
        served = _serve_in_process(self.path.parent, list(args))
        argv = [*_program(self.path.parent), *args]
        if served is not None:
            code, out_bytes, err_bytes = served
            out = out_bytes.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
            err = err_bytes.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
            return subprocess.CompletedProcess(argv, code, out, err)
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def _decode_stream_bytes(data: bytes, kwargs: Mapping[str, Any]) -> str | bytes:
    is_text = bool(
        kwargs.get("text")
        or kwargs.get("universal_newlines")
        or kwargs.get("encoding")
        or kwargs.get("errors")
    )
    if not is_text:
        return data
    encoding = kwargs.get("encoding") or "utf-8"
    errors = kwargs.get("errors") or "strict"
    return data.decode(encoding, errors).replace("\r\n", "\n").replace("\r", "\n")


def _make_stream(data: bytes, target: Any, fd: int, kwargs: Mapping[str, Any]) -> Any:
    if target == subprocess.PIPE:
        decoded = _decode_stream_bytes(data, kwargs)
        return io.StringIO(decoded) if isinstance(decoded, str) else io.BytesIO(decoded)
    if target is None and data:
        os.write(fd, data)
    return None


def _resolve_docker_target(args: Any, kwargs: Mapping[str, Any], launcher: Path) -> bool:
    if kwargs.get("shell") or kwargs.get("executable"):
        return False
    if not isinstance(args, (list, tuple)) or not args:
        return False
    found = os.fsdecode(args[0])
    if found == "docker":
        env = kwargs.get("env")
        path = (os.environ if env is None else env).get("PATH", "")
        resolved = _which("docker", path=path)
        if resolved is None:
            if os.name == "nt":
                raise FileNotFoundError(2, "No such file or directory", "docker")
            return False
        found = resolved
    # str: a test may patch normcase with a function that refuses a Path.
    return os.path.normcase(found) == os.path.normcase(str(launcher))


def _can_serve_popen_in_process(
    docker_args: list[str], kwargs: Mapping[str, Any], launcher: Path
) -> bool:
    if os.name == "nt" or not launcher.exists():
        return False
    if kwargs.get("cwd") and docker_args[:1] in (["build"], ["container"]):
        return False
    if kwargs.get("stdin") not in _SAFE_STREAMS or kwargs.get("stdout") not in _SAFE_STREAMS:
        return False
    return kwargs.get("stderr") in (*_SAFE_STREAMS, subprocess.STDOUT)


class _InProcessPopenMixin:
    """Completed in-process behavior mixed into a ``subprocess.Popen`` subclass."""

    _in_process: bool = False
    _child_created: bool
    args: Any
    pid: int
    returncode: int | None
    stdin: Any
    stdout: Any
    stderr: Any

    def _init_in_process(
        self, args: Any, code: int, out_bytes: bytes, err_bytes: bytes, kwargs: Mapping[str, Any]
    ) -> None:
        self._in_process = True
        self._child_created = False
        self.args = args
        self.pid = _FAKE_IN_PROCESS_PID
        self.returncode = code
        stderr_target = kwargs.get("stderr")
        if stderr_target == subprocess.STDOUT:
            out_bytes = out_bytes + err_bytes
            err_bytes = b""
            stderr_target = subprocess.DEVNULL
        self.stdin = (
            _make_stream(b"", subprocess.PIPE, 0, kwargs)
            if kwargs.get("stdin") == subprocess.PIPE
            else None
        )
        self.stdout = _make_stream(out_bytes, kwargs.get("stdout"), 1, kwargs)
        self.stderr = _make_stream(err_bytes, stderr_target, 2, kwargs)

    def poll(self) -> int | None:
        return self.returncode if self._in_process else super().poll()  # type: ignore[misc]

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode if self._in_process else super().wait(timeout=timeout)  # type: ignore[misc]

    def communicate(
        self,
        input: Any = None,  # noqa: A002 — mirrors subprocess.Popen.communicate
        timeout: float | None = None,
    ) -> tuple[Any, Any]:
        if not self._in_process:
            return super().communicate(input=input, timeout=timeout)  # type: ignore[misc]
        if self.stdin is not None:
            self.stdin.close()
        out = self.stdout.read() if self.stdout is not None else None
        err = self.stderr.read() if self.stderr is not None else None
        for stream in (self.stdout, self.stderr):
            if stream is not None:
                stream.close()
        return out, err

    def terminate(self) -> None:
        if not self._in_process:
            super().terminate()  # type: ignore[misc]

    def kill(self) -> None:
        if not self._in_process:
            super().kill()  # type: ignore[misc]

    def send_signal(self, sig: int) -> None:
        if not self._in_process:
            super().send_signal(sig)  # type: ignore[misc]

    def __exit__(self, exc_type: Any, value: Any, tb: Any) -> None:
        if not self._in_process:
            super().__exit__(exc_type, value, tb)  # type: ignore[misc]
            return
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                stream.close()


def _install_popen_bridge(monkeypatch: pytest.MonkeyPatch, launcher: Path) -> None:
    """Serve fake ``docker`` calls in-process on POSIX and resolve the launcher on Windows."""
    real = subprocess.Popen
    base = (
        real
        if issubclass(real, _InProcessPopenMixin)
        else type("PopenBase", (_InProcessPopenMixin, real), {})
    )

    class Popen(base):  # type: ignore[valid-type, misc]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            if not rest and _resolve_docker_target(args, kwargs, launcher):
                docker_args = [os.fsdecode(word) for word in args[1:]]
                if _can_serve_popen_in_process(docker_args, kwargs, launcher):
                    served = _serve_in_process(launcher.parent, docker_args, kwargs.get("env"))
                    if served is not None:
                        self._init_in_process(args, *served, kwargs)
                        return
                if os.name == "nt":
                    args = [*_program(launcher.parent), *args[1:]]
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Popen)


def install_fake_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: Mapping[str, tuple[int, str]],
    *,
    images: Mapping[str, Any] | None = None,
    after_build: Mapping[str, Mapping[str, Any]] | None = None,
    remove_after: str = "",
) -> FakeDocker:
    """Put a ``docker`` on ``PATH`` answering with reply rules and, optionally, state.

    A reply keyed by words (``"image rm"``; ``""`` for every call) answers each call whose
    arguments hold them all, also as words inside one argument, with ``(exit code, text)``:
    stdout on code 0, else stderr. Most words win. Without ``images``, a call no reply
    covers exits 0 with no output.

    ``images`` (reference or ID -> image ID, or ``{"Id", "Labels", "Layers", "Env", "Size",
    "Files", "Volumes"}``, ``Files`` being container path -> text) makes the fake store-backed: calls no
    reply covers are served from the state like Docker serves them, and a command the state
    does not model exits 2. The state serves image ``inspect``/``ls``/``tag``/``rm``/``pull``,
    ``build``, ``ps``, ``run`` (options, image, command), ``rename``, ``rm``, ``start``,
    ``stop``, ``exec`` (``-i``, ``-e``, ``--user``, ``--workdir``) of a ``python3`` command
    (run here by this interpreter; with ``-i`` on the program's own stdio), container ``inspect`` (``{{json .Config.Labels}}``,
    one label of it and ``{{.State.Running}}`` too)/``ls``/``create``/``cp``/``rm``, network
    ``create``/``rm``/``connect``/``inspect`` (``{{.Internal}}`` too)/``ls``, volume ``ls``/``rm``
    and ``system df``. ``run`` keeps its ``-e`` pairs, and each ``-e NAME`` set in the program's
    environment, as the container's ``Config.Env``.
    ``after_build`` (reference -> fields, ``"<output>"`` for the built image) edits images once
    after the next build; ``FakeDocker.after_run`` holds fields merged once into the container
    the next ``run`` creates; after a call holding the ``remove_after`` words the program
    deletes itself, so later calls find no Docker CLI.
    A store-backed fake is alone on ``PATH``; installing again in the same folder starts a
    new call log and state. Installing it lets the test start ``docker``: see
    ``tests/docker_cli_guard_plugin.py``.
    """
    # Imported here: the installed program is this file, run with the standard library only.
    from tests.docker_cli_guard_plugin import allow_docker_cli

    allow_docker_cli()
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "fake_docker_calls.jsonl").write_bytes(b"")
    (tmp_path / "fake_docker_environments.jsonl").write_bytes(b"")
    if os.name == "nt":
        docker = tmp_path / "docker.cmd"
        quoted = " ".join(f'"{word}"' for word in _program(tmp_path))
        docker.write_bytes(f"@{quoted} %*\r\n".encode())
    else:
        docker = tmp_path / "docker"
        docker.write_bytes(f'#!/bin/sh\nexec {shlex.join(_program(tmp_path))} "$@"\n'.encode())
        docker.chmod(0o755)
    _install_popen_bridge(monkeypatch, docker)
    fake = FakeDocker(docker)
    fake.replies.replace(dict(replies))
    _Section(fake.state_path).replace(
        {
            "serve": images is not None,
            "images": dict(images or {}),
            "containers": {},
            "networks": {},
            "volumes": {},
            "eol": "\n",
            "counter": len(images or {}),
            "after_build": after_build or {},
            "after_run": {},
            "remove_after": remove_after,
            "containerd_store": False,
            "pause": [],
        }
    )
    inherited = [] if images is not None else [os.environ["PATH"]]
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path), *inherited]))
    return fake


if __name__ == "__main__":
    raise SystemExit(_serve_call(Path(sys.argv[1]), sys.argv[2:]))
