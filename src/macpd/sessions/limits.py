"""Timeouts for managed turns. The manager supplies the clock."""

from datetime import timedelta

TURN_LIMIT = timedelta(minutes=60)
EVENT_TIMEOUT = timedelta(minutes=15)
PERMISSION_TIMEOUT = timedelta(minutes=30)
QUEUE_TTL = timedelta(hours=24)
QUIT_GRACE = timedelta(seconds=10)
