from __future__ import annotations

from .iqdb import IQDBClient
from .saucenao import SauceNAOKeyPool


class SearchRouter:
    """Fall back only after every enabled SauceNAO key has an explicit daily limit."""
    def __init__(self, saucenao, iqdb=None):
        self.saucenao = saucenao
        self.iqdb = iqdb or IQDBClient(clock=saucenao.clock)

    def __getattr__(self, name):
        return getattr(self.saucenao, name)

    def availability(self):
        return self.iqdb.availability() if self.saucenao.daily_fallback_ready() else self.saucenao.availability()

    def search(self, path, minimum=70, progress=None, interval=0, wait=None):
        notify = progress or (lambda message: None)
        if not self.saucenao.daily_fallback_ready():
            outcome = self.saucenao.search(path, minimum=minimum, progress=progress, interval=interval, wait=wait)
            if outcome.status != "limited" or not self.saucenao.daily_fallback_ready():
                return outcome
        notify("所有有效 SauceNAO Key 的24小时额度均已用尽，已自动切换 IQDB")
        kwargs = {"minimum": minimum, "progress": progress}
        if wait is not None:
            kwargs["wait"] = wait
        return self.iqdb.search(path, **kwargs)


def with_iqdb(pool):
    return SearchRouter(pool) if isinstance(pool, SauceNAOKeyPool) else pool
