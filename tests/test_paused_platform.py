"""0 видео в день у площадки = пауза (раньше 0 считался как 1, и TikTok/Instagram оставались в плане).
Запуск: python tests/test_paused_platform.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from stream_clipper.autopilot import _paused  # noqa: E402

ap = {"posts_per_day": {"tiktok": 0, "youtube": 2, "instagram": "0"}}
assert _paused(ap, "tiktok") and _paused(ap, "instagram") and not _paused(ap, "youtube")
assert not _paused({}, "tiktok")  # не задано — не пауза
print("OK")
