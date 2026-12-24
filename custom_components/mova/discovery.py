"""One-shot inventory of known mower properties, never arbitrary RPCs."""

from homeassistant.exceptions import HomeAssistantError

from .cloud import MODEL, CloudError, Rejected

# Candidate labels from EvotecIT/homeassistant-dreamelawnmower's app_protocol
# and device_types. A reply alone does not establish the units or meaning.
BATCHES = {
    "status": {
        (2, 1): "state",
        (3, 1): "battery",
        (2, 2): "fault",
        (3, 2): "charging",
        (2, 50): "task",
        (1, 53): "bluetooth",
    },
    "settings": {
        (1, 1): "heartbeat",
        (1, 4): "runtime_frame",
        (2, 51): "settings_frame",
        (2, 52): "mowing_preferences",
        (4, 21): "obstacle_avoidance",
        (4, 22): "ai_detection",
        (4, 27): "child_lock",
        (7, 1): "volume",
    },
    "run": {
        (4, 1): "status",
        (4, 2): "duration",
        (4, 3): "area",
        (4, 7): "task_status",
        (4, 13): "log_status",
        (4, 18): "faults",
        (4, 35): "warning",
        (4, 63): "progress",
    },
    "maintenance": {
        (9, 1): "blade_time_left",
        (9, 2): "blades_left",
        (4, 50): "lens_brush_left",
        (16, 1): "sensor_left",
        (16, 2): "sensor_time_left",
    },
    "history": {
        (12, 2): "total_mowing_time",
        (12, 3): "run_count",
        (12, 4): "total_area",
        (12, 5): "runtime",
        (12, 6): "patrol_time",
    },
    "schedule": {
        (5, 1): "quiet_mode",
        (8, 2): "schedule",
        (8, 4): "cancel_reason",
        (8, 5): "patrol_schedule",
        (4, 47): "scheduled_run",
    },
    "maps": {
        (4, 42): "map_index",
        (6, 2): "frame_info",
        (6, 7): "multiple_maps",
        (6, 8): "map_list",
        (6, 9): "recovery_list",
        (6, 14): "backup_status",
    },
    "camera": {(10001, 1): "stream_status", (10001, 7): "stream_fault"},
}


def summarize(row):
    if row is None:
        return "omitted"
    code = row.get("code", 0)
    if type(code) is not int or code != 0:
        return "rejected"
    value = row.get("value")
    if value is None or value == "" or value == [] or value == {}:
        return "empty"
    if type(value) is bool or (type(value) is int and -(2**31) <= value < 2**31):
        return value
    if isinstance(value, (str, list, dict)):
        return {"type": type(value).__name__, "length": len(value)}
    return "withheld"


async def report(client, did):
    groups = {}
    for name, fields in BATCHES.items():
        try:
            rows = await client.properties(did, fields)
        except Rejected:
            raise HomeAssistantError(
                "MOVA rejected the session. Discovery stopped."
            ) from None
        except CloudError as exc:
            return {
                "groups": groups,
                "stopped_at": name,
                "reason": str(exc) or "batch failed",
            }
        by_key = {(r["siid"], r["piid"]): r for r in rows}
        groups[name] = {
            label: summarize(by_key.get(key)) for key, label in fields.items()
        }
    return {"model": MODEL, "firmware": client.firmware, "groups": groups}
