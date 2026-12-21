"""Fail-closed parsing for the new-order maintenance gate."""


def maintenance_mode_blocks_orders(raw_value: str | None) -> bool:
    """Return whether new orders must be blocked.

    An unset variable preserves the existing admission behavior. Explicit
    truthy values enable maintenance; explicit false values keep admission
    open. Empty or malformed values fail closed so a typo cannot accidentally
    reopen order intake during a controlled drain.
    """
    if raw_value is None:
        return False

    normalized = raw_value.strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False

    return True
