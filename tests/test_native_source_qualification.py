import json

import pytest

from .installed_reference_consumer import PROTOCOL
from .native_source_qualification import source_calls


def test_source_replay_rejects_grant_for_another_callback():
    messages = [
        ("sent", {"id": 1, "method": "initialize"}),
        ("received", {"id": 1, "result": {"protocolVersion": PROTOCOL}}),
        ("sent", {"method": "notifications/initialized"}),
        ("sent", {"id": 2, "method": "tools/call"}),
        ("received", {"id": 17, "method": "roots/list"}),
        ("sent", {"id": 17, "result": {"roots": [{"uri": "file:///owned-fixture"}]}}),
        ("received", {"id": 2, "result": {"content": []}}),
    ]

    def replay():
        return source_calls(
            [{"direction": side, "text": json.dumps(message)} for side, message in messages]
        )

    replay()
    messages[5][1]["id"] = 18
    with pytest.raises(ValueError, match="own client root"):
        replay()
