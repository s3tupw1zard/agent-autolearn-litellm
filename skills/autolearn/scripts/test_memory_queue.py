import pytest

import memory_queue
from config import ConfigError
from litellm_transport import ErrorKind, LiteLLMError
from memory_queue import MemoryQueue


def test_journal_limits_and_incomplete_append(tmp_path, monkeypatch):
    queue = MemoryQueue(tmp_path, "default")
    monkeypatch.setattr(memory_queue, "MAX_ENTRIES", 1)
    monkeypatch.setattr(memory_queue.time, "time", lambda: 100)
    queue.enqueue({"fixture": "pending"})
    queue.enqueue({"fixture": "pending"})
    with pytest.raises(ConfigError, match="entry limit"):
        queue.enqueue({"fixture": "exceeds limit"})
    with queue.path.open("ab") as journal:
        journal.write(b'{"unacknowledged":')
    assert queue.status()["interrupted_append"]
    monkeypatch.setattr(memory_queue.time, "time", lambda: 100 + memory_queue.MAX_AGE)
    assert queue.status()["expired"] == 1
    outcomes = queue.flush(lambda _: pytest.fail("expired operation replayed"))
    assert outcomes["totals"]["expired"] == 1
    assert not outcomes["interrupted_append"]
    monkeypatch.setattr(memory_queue, "MAX_BYTES", 500)
    with pytest.raises(ConfigError, match="full"):
        queue.enqueue({"fixture": "x" * 480})


@pytest.mark.parametrize("kind", [ErrorKind.TIMEOUT, ErrorKind.CONNECTION])
def test_transient_head_preserves_fifo_across_flushes(tmp_path, kind):
    queue = MemoryQueue(tmp_path, "default")
    queue.enqueue({"fixture": 1})
    queue.enqueue({"fixture": 2})
    calls = []

    def fail(write):
        calls.append(write["fixture"])
        raise LiteLLMError(kind)

    report = queue.flush(fail)
    assert calls == [1]
    assert report["pending"] == 2
    head, = report["results"]
    assert head["outcome"] == "retry-later"
    report = MemoryQueue(tmp_path, "default").flush(lambda write: calls.append(write["fixture"]))
    assert calls == [1, 1, 2]
    assert report["pending"] == 0 and report["totals"]["applied"] == 2
    assert report["results"][0]["id"] == head["id"]
