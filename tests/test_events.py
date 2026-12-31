"""Tests for the handling of journal events."""

from collections.abc import Iterator
import json
from queue import Queue
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from systemctl2mqtt.const import MESSAGE_ID_UNIT_FAILED, MESSAGE_ID_UNIT_SUCCESS
from systemctl2mqtt.systemctl2mqtt import Systemctl2Mqtt

SERVICE = "probe.service"

STARTED = {"UNIT": SERVICE, "JOB_TYPE": "start", "JOB_RESULT": "done"}
START_FAILED = {"UNIT": SERVICE, "JOB_TYPE": "start", "JOB_RESULT": "failed"}
STOPPING = {"UNIT": SERVICE, "JOB_TYPE": "stop"}
STOPPED = {"UNIT": SERVICE, "JOB_TYPE": "stop", "JOB_RESULT": "done"}
RESTART_STOPPED = {"UNIT": SERVICE, "JOB_TYPE": "restart", "JOB_RESULT": "done"}
DEACTIVATED = {"UNIT": SERVICE, "MESSAGE_ID": MESSAGE_ID_UNIT_SUCCESS}
FAILED = {"UNIT": SERVICE, "MESSAGE_ID": MESSAGE_ID_UNIT_FAILED}


@pytest.fixture
def app() -> Iterator[Systemctl2Mqtt]:
    """Create an instance without mqtt, systemctl and threads."""
    instance = Systemctl2Mqtt.__new__(Systemctl2Mqtt)
    instance.cfg = {"discovery": []}  # type: ignore[typeddict-item]
    instance.b_events = True
    instance.b_stats = True
    instance.events_topic = "{}/events"
    instance.stats_topic = "{}/stats"
    instance.systemctl_events = Queue()
    instance.known_event_services = {}
    instance.known_stat_services = {}
    instance.last_stat_services = {}
    instance.pid_to_service = {}
    with (
        patch.object(instance, "_mqtt_send", MagicMock()),
        patch.object(instance, "_pid_for_service", MagicMock(return_value=10)),
        patch.object(instance, "_child_pids_for_service", MagicMock(return_value=[11])),
        patch.object(instance, "_description_for_service", return_value="Probe"),
    ):
        yield instance
        # There is no connection to clean up when the instance is deleted
        instance._cleanup = lambda: None  # type: ignore[method-assign]


def feed(app: Systemctl2Mqtt, *events: dict[str, str]) -> None:
    """Process journal events."""
    for event in events:
        app.systemctl_events.put({"MESSAGE": "", **event})
        app._handle_events_queue()


def published(app: Systemctl2Mqtt) -> list[tuple[str, Any]]:
    """Get the published messages."""
    mock: MagicMock = app._mqtt_send  # type: ignore[assignment]
    return [(c.args[0], json.loads(c.args[1])) for c in mock.call_args_list]


def state(app: Systemctl2Mqtt) -> tuple[str, str]:
    """Get state and status of the service."""
    entry = app.known_event_services[SERVICE]
    return entry["state"], entry["status"]


def test_start_registers_an_unknown_service(app: Systemctl2Mqtt) -> None:
    """A service started later is followed."""
    feed(app, STARTED)
    assert state(app) == ("on", "running")
    assert app.pid_to_service == {10: SERVICE, 11: SERVICE}
    assert published(app)[-1][0] == f"{SERVICE}/events"


@pytest.mark.parametrize(
    "event", [STOPPING, STOPPED, DEACTIVATED, FAILED, START_FAILED]
)
def test_unknown_service_is_ignored(app: Systemctl2Mqtt, event: dict[str, str]) -> None:
    """Other events of unknown services publish nothing."""
    feed(app, event)
    assert not app.known_event_services
    assert not published(app)


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([STOPPING, DEACTIVATED, STOPPED], ("off", "exited")),
        ([DEACTIVATED], ("off", "exited")),
        ([FAILED], ("off", "failed")),
        ([FAILED, STOPPED], ("off", "failed")),
        ([START_FAILED], ("off", "failed")),
        ([STOPPING, DEACTIVATED, RESTART_STOPPED, STARTED], ("on", "running")),
        ([FAILED, STARTED], ("on", "running")),
    ],
)
def test_state(
    app: Systemctl2Mqtt,
    events: list[dict[str, str]],
    expected: tuple[str, str],
) -> None:
    """The state follows the events of systemd."""
    feed(app, STARTED, *events)
    assert state(app) == expected


def test_stop_clears_processes_and_stats(app: Systemctl2Mqtt) -> None:
    """A stopped service keeps neither processes nor values."""
    feed(app, STARTED)
    app.last_stat_services[SERVICE] = {"pid_stats": {}}
    app._pid_for_service.return_value = 0  # type: ignore[attr-defined]
    app._child_pids_for_service.return_value = []  # type: ignore[attr-defined]
    feed(app, STOPPED)
    assert not app.pid_to_service
    assert SERVICE not in app.last_stat_services
    assert (f"{SERVICE}/stats", {}) in published(app)
