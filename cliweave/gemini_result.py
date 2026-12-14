"""Parse Gemini JSON terminal results; preserve tool failures, permission denials, and unknown statistics without claiming task acceptance."""
import json
import time


def _counter(mapping, key):
    if key not in mapping:
        return None
    value = mapping[key]
    if type(value) is not int or value < 0:
        raise ValueError("Invalid native tool statistics")
    return value


def parse_result(stdout, diagnostic, returncode, descendants, channel, started):
    try:
        payload = json.loads(stdout)
        if not isinstance(payload, dict):
            raise TypeError("Native terminal result is not an object")
        stats = payload.get("stats")
        if stats is not None and not isinstance(stats, dict):
            raise TypeError("Native statistics are not an object")
        tools = (stats or {}).get("tools", {})
        if not isinstance(tools, dict):
            raise TypeError("Native tool statistics are not an object")
        decisions = tools.get("totalDecisions", {})
        if not isinstance(decisions, dict):
            raise TypeError("Native tool decisions are not an object")
        rejected, failed = _counter(decisions, "reject"), _counter(tools, "totalFail")
        warnings = payload.get("warnings", [])
        if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
            raise ValueError("Native warnings are not a string array")
    except (ValueError, TypeError, UnicodeDecodeError):
        return {"status": "error", "error": {"code": "invalid_result", "message": "Gemini CLI did not return valid terminal JSON or statistics"},
                "native_exit_code": returncode, "exit_code": returncode, "descendants_at_exit": descendants}, 1, diagnostic
    response = payload.get("response")
    error = ("process_group_remained" if descendants else "permission_denied" if rejected
             else "native_tool_failed" if failed else "native_warning" if warnings
             else "native_agent_failed" if returncode != 0 or payload.get("error") is not None
             or not isinstance(response, str) or not response.strip() else None)
    models = (stats or {}).get("models")
    result = {"status": "error" if error else "success", "channel": channel, "native_cli": "gemini",
              "execution_method": "headless_cli", "native_exit_code": returncode,
              "exit_code": returncode, "response": response if isinstance(response, str) else None,
              "session_id": payload.get("session_id") if isinstance(payload.get("session_id"), str) else None,
              "served_model": None, "selected_account": None, "task_completion_verified": False,
              "native_stats": stats, "native_warnings": warnings, "native_error": payload.get("error"),
              "permission_denials": ([{"source": "native_stats.tools.totalDecisions.reject", "count": rejected}]
                                    if rejected else [] if rejected == 0 else None),
              "usage": {"models": models} if isinstance(models, dict) and models else None,
              "usage_format": "gemini_session_metrics" if isinstance(models, dict) and models else None,
              "duration_seconds": round(time.monotonic() - started, 4), "descendants_at_exit": descendants}
    if error:
        result["error"] = {"code": error, "message": "Gemini CLI exit, tool decisions, warnings, or terminal result did not satisfy the success contract; no replay"}
    return result, 1 if error else 0, diagnostic
