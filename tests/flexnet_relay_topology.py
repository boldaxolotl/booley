"""Reply rules of one issued, healthy license relay topology for the shared Docker CLI fake."""

from __future__ import annotations

import json

from booley.eda.provisioning.licensing.flexnet_docker import RelayResources


def relay_inspect(
    resources: RelayResources,
    image_id: str,
    *,
    env: list[str] | None = None,
    config_overrides: dict | None = None,
    state_overrides: dict | None = None,
    **host_overrides: object,
) -> dict:
    """The relay's ``container inspect`` document; arguments override one drifted field."""
    host = {"PortBindings": {}, "PublishAllPorts": False, **host_overrides}
    config = {
        "Image": image_id,
        "Env": env
        or [
            "BOOLEY_FLEXNET_UPSTREAM_IPV4=10.20.30.40",
            "BOOLEY_FLEXNET_SERVER_HOSTID=license-server-01",
            "BOOLEY_FLEXNET_LMGRD_PORT=2100",
            "BOOLEY_FLEXNET_VENDOR_PORT=2101",
            "BOOLEY_FLEXNET_CONNECT_TIMEOUT=10",
            "BOOLEY_FLEXNET_IDLE_TIMEOUT=300",
            "BOOLEY_FLEXNET_MAX_CONNECTIONS=32",
            "PATH=/usr/local/bin",
        ],
        "ExposedPorts": None,
        **(config_overrides or {}),
    }
    networks = {
        resources.private_network: {"Aliases": ["booley-license-xilinx", "license-server-01"]},
        resources.outbound_network: {"Aliases": []},
    }
    return {
        "Image": image_id,
        "State": {"Running": True},
        "Config": config,
        "HostConfig": host,
        "Mounts": [],
        "NetworkSettings": {"Networks": networks},
        **(state_overrides or {}),
    }


def role_labels(resources: RelayResources, role: str, labels: tuple[str, ...]) -> str:
    """The ``{{json .Config.Labels}}`` (or ``.Labels``) answer of one relay object."""
    issuance = dict(item.split("=", 1) for item in labels)
    return json.dumps({**issuance, "booley.role": role, "booley.session-id": resources.session_id})


def healthy_topology(
    resources: RelayResources,
    session_container: str | None,
    image_id: str,
    labels: tuple[str, ...] = (),
) -> dict[str, tuple[int, str]]:
    """Reply rules of one correctly configured, healthy relay topology.

    Without a *session_container* only the relay is on the private network. Relay image
    inspects are the caller's: a rule for them would answer every image inspect.
    """
    relay, private, outbound = (
        resources.relay_container,
        resources.private_network,
        resources.outbound_network,
    )
    nets = "{{json .NetworkSettings.Networks}}"
    rules = {
        f"inspect {relay}": json.dumps(relay_inspect(resources, image_id)),
        f"inspect {relay} .Config.Labels}}}}": role_labels(resources, "license-relay", labels),
        f"inspect {relay} {{{{.State.Status}}}}": "running healthy",
        f"inspect {relay} {{{{.State.Health.Status}}}}": "healthy",
        f"inspect {relay} {nets}": json.dumps({private: {}, outbound: {}}),
    }
    clients = () if session_container is None else (session_container,)
    if session_container is not None:
        rules[f"inspect {session_container} {nets}"] = json.dumps({private: {}})
    isolated = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
    for network, role, internal, options, members in (
        (private, "license-private-network", "true", isolated, (relay, *clients)),
        (outbound, "license-outbound-network", "false", {}, (relay,)),
    ):
        endpoints = {name: {"Name": name} for name in members}
        rules[f"network inspect {network}"] = json.dumps({"Containers": endpoints})
        rules[f"inspect {network} .Labels}}}}"] = role_labels(resources, role, labels)
        rules[f"inspect {network} {{{{.Internal}}}}"] = internal
        rules[f"inspect {network} .Options}}}}"] = json.dumps(options)
    return {words: (0, text) for words, text in rules.items()}
