"""In-memory lifecycle helpers for per-order Discord bot token requests."""

import asyncio


def normalize_submitted_token(value: str | None) -> str | None:
    """Normalize a user-submitted token and reject obviously malformed input."""
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not 30 <= len(token) <= 100 or any(character.isspace() for character in token):
        return None
    return token


class PendingDiscordTokenRequests:
    """Hold one short-lived token future per active order; never persist its value."""

    def __init__(self) -> None:
        self._requests: dict[int, asyncio.Future[tuple[str, str]]] = {}

    def begin(self, order_id: int) -> asyncio.Future[tuple[str, str]]:
        current = self._requests.get(order_id)
        if current is not None and not current.done():
            raise RuntimeError("A token request is already active for this order.")
        future = asyncio.get_running_loop().create_future()
        self._requests[order_id] = future
        return future

    def is_pending(self, order_id: int) -> bool:
        future = self._requests.get(order_id)
        return future is not None and not future.done()

    def resolve(self, order_id: int, token: str, bot_id: str) -> bool:
        future = self._requests.get(order_id)
        if future is None or future.done():
            return False
        future.set_result((token, bot_id))
        return True

    async def wait(self, order_id: int, timeout: float) -> tuple[str, str]:
        future = self._requests.get(order_id)
        if future is None:
            raise KeyError(order_id)
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        finally:
            if self._requests.get(order_id) is future:
                self._requests.pop(order_id, None)
            if not future.done():
                future.cancel()

    def cancel(self, order_id: int) -> None:
        future = self._requests.pop(order_id, None)
        if future is not None and not future.done():
            future.cancel()
