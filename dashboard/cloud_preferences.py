"""Manual Pro preference backups. Only this process handles the device bearer."""
import subscription


def checked(values):
    """Build a new payload from five scalar display settings in either direction."""
    if not isinstance(values, dict) or set(values) != {"language", "sort", "filter", "width", "hide_list"}:
        raise ValueError
    width = values["width"]
    if (values["language"] not in ("en", "th") or values["sort"] not in ("name", "game", "recent")
            or values["filter"] not in ("all", "running", "stopped")
            or width is not None and (type(width) is not int or not 4 <= width <= 24)
            or type(values["hide_list"]) is not bool):
        raise ValueError
    return dict(language=values["language"], sort=values["sort"], filter=values["filter"],
                width=width, hide_list=values["hide_list"])


def handle(access, body):
    action = body.get("action")
    if body.get("op") != "preferences":
        raise ValueError
    if action == "save" and set(body) == {"op", "action", "preferences"}:
        payload = {"action": "save", "preferences": checked(body["preferences"])}
    elif action in ("restore", "delete") and set(body) == {"op", "action"}:
        payload = {"action": action}
    else:
        raise ValueError

    # Serialize with unlink and token replacement. Community mode also passes allowed().
    with access.lock:
        if not access.origin or not access.token or not access.allowed():
            return {"problem": "inactive"}
        result = subscription.post(access.origin, "preferences", payload, access.token)

    if result.get("error") in ("inactive", "invalid_token", "rate_limited"):
        return {"problem": result["error"]}
    if action == "restore":
        if set(result) == {"preferences"}:
            if result["preferences"] is None:
                return {"problem": "empty"}
            try:
                return {"preferences": checked(result["preferences"])}
            except ValueError:
                pass
    elif set(result) == {"ok"} and result["ok"] is True:
        return {"ok": True}
    return {"problem": "unavailable"}
