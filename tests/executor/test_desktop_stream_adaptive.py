"""Tests for adaptive binary desktop frame pacing and quality ladder (#505)."""

import io

from PIL import Image

from workgate_executor.executor.gui.stream import (
    FRAME_PROFILES,
    AdaptivePacer,
    compress_desktop_frame,
)


def _sample_png(width: int = 1280, height: int = 720) -> bytes:
    img = Image.new("RGB", (width, height), color=(32, 64, 128))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_adaptive_pacer_downgrades_recovers_and_backs_off_idle() -> None:
    pacer = AdaptivePacer()
    assert pacer.level == 2
    assert pacer.profile == FRAME_PROFILES[2]

    # Non-positive samples are ignored.
    pacer.sample(0, 0.1)
    pacer.sample(1024, 0.0)
    assert pacer.level == 2

    # Slow delivery immediately downgrades.
    pacer.sample(16_384, 1.0)
    assert pacer.level == 1
    assert pacer.healthy == 0

    # Moderate delivery resets healthy streak without changing level.
    pacer.sample(16_384, pacer.profile.interval * 0.6)
    assert pacer.level == 1
    assert pacer.healthy == 0

    # Five consecutive fast deliveries upgrade one level.
    for _ in range(5):
        pacer.sample(16_384, 0.05)
    assert pacer.level == 2

    # Idle unchanged frames increase interval; changed/interactive resets.
    idle1 = pacer.interval(changed=False)
    idle2 = pacer.interval(changed=False)
    idle_max = idle2
    for _ in range(8):
        idle_max = pacer.interval(changed=False)
    assert idle_max >= idle2 >= idle1
    assert pacer.unchanged == 8
    pacer.interval(changed=True)
    assert pacer.unchanged == 0


def test_compress_desktop_frame_honors_adaptive_profile() -> None:
    raw = _sample_png(1920, 1080)
    low = compress_desktop_frame(raw, FRAME_PROFILES[0])
    high = compress_desktop_frame(raw, FRAME_PROFILES[-1])
    assert len(low) <= FRAME_PROFILES[0].max_bytes
    assert len(high) <= FRAME_PROFILES[-1].max_bytes
    with Image.open(io.BytesIO(low)) as decoded:
        assert decoded.width <= FRAME_PROFILES[0].width
        assert decoded.height <= FRAME_PROFILES[0].height
