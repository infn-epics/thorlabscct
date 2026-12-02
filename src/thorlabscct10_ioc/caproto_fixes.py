"""Fixes for caproto server bugs that take the IOC down; applied by the IOC before it serves."""

from __future__ import annotations

_PATCHED = "_thorlabscct_patched"


def patch_subscription_broadcast() -> None:
    """Make caproto's broadcast of an update to a subscription spec safe against subscription changes.

    caproto (<= 1.3.0) iterates ``Context.subscriptions[spec]``, a deque, and awaits the send to each
    subscriber in turn. While one send waits (a client reading slower than the IOC publishes, such as
    the CA gateway), another client can subscribe to or cancel the same spec, the deque changes and
    the loop raises ``RuntimeError: deque mutated during iteration``, which shuts the whole server
    down. Here the loop runs over a copy and skips subscribers removed meanwhile.
    """
    from caproto.server import common

    original = common.Context._subscription_queue_iteration
    if getattr(original, _PATCHED, False):
        return

    async def _subscription_queue_iteration(self, sub_specs, metadata, values, flags, sub):
        if sub is not None:   # the first update of a new subscription: caproto sends it to that one alone
            return await original(self, sub_specs, metadata, values, flags, sub)
        for sub_spec in sub_specs:
            live = self.subscriptions.get(sub_spec)
            if not live:
                continue
            for each in tuple(live):
                if each in live:
                    await self._subscription_queue_send(
                        sub_spec, each, metadata=metadata, values=values, flags=flags)

    setattr(_subscription_queue_iteration, _PATCHED, True)
    common.Context._subscription_queue_iteration = _subscription_queue_iteration
