"""Server-sent event controller tests."""
from __future__ import annotations

import json

import pytest

from bridle.events.bus import EventBus
from bridle.features.system.events_controller import _event_stream


@pytest.mark.asyncio
async def test_event_stream_consumes_only_the_explicit_bus() -> None:
    target = EventBus()
    other_app_bus = EventBus()
    target.publish("target_event", {"source": "target"})
    other_app_bus.publish("other_event", {"source": "other"})

    stream = _event_stream(event_bus=target, last_seq=0, types=None)
    try:
        assert await anext(stream) == {"comment": "connected"}
        message = await anext(stream)
    finally:
        await stream.aclose()

    assert message["id"] == "1"
    assert message["event"] == "target_event"
    assert json.loads(message["data"]) == {"source": "target"}
