"""media.prefetch: same frames in the same order, errors surface in the
consumer, and stopping early stops the reader and closes the source."""

from __future__ import annotations

import threading

import numpy as np
import pytest

from rigforge_worker import media


def frames(n: int, closed: threading.Event | None = None, fail_at: int | None = None):
    try:
        for i in range(n):
            if i == fail_at:
                raise RuntimeError("ffmpeg died")
            yield np.full((2, 2, 3), i, dtype=np.uint8)
    finally:
        if closed is not None:
            closed.set()


def test_prefetch_yields_every_frame_in_order():
    got = [int(f[0, 0, 0]) for f in media.prefetch(frames(50))]
    assert got == list(range(50))


def test_a_reader_error_is_raised_in_the_consumer():
    seen = []
    with pytest.raises(RuntimeError, match="ffmpeg died"):
        for f in media.prefetch(frames(10, fail_at=4)):
            seen.append(int(f[0, 0, 0]))
    assert seen == [0, 1, 2, 3]


def test_stopping_early_closes_the_source():
    closed = threading.Event()
    it = media.prefetch(frames(1000, closed), depth=2)
    assert int(next(it)[0, 0, 0]) == 0
    it.close()  # the consumer gives up (an exception in the pose loop)
    assert closed.wait(timeout=2)
    assert not any(t.name == "frame-prefetch" for t in threading.enumerate())
