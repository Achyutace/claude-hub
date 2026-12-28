"""super admin：只处理掉线、超时、上报、互相 @ 异常，给主人一句话。

它没有任何派活、发消息的能力，这里也不提供这类接口。
"""
from . import core
from .admin import field, ledger_summary, make_resident, pack
from .core import HubError

KINDS = ("offline", "timeout", "escalate", "mutual")


class Super:
    def __init__(self, cfg: dict, roster: dict, store, resident=None):
        self.cfg, self.roster, self.store = cfg, roster, store
        self.resident = resident if resident is not None else make_resident("super", cfg, roster, self._handover)

    def start(self) -> None:
        (core.HOME / "super").mkdir(mode=0o700, parents=True, exist_ok=True)
        self.resident.start()

    def stop(self) -> None:
        self.resident.stop()

    def ok(self) -> bool:
        return self.resident.alive()

    def _handover(self) -> str:
        return ledger_summary(self.store)

    def handle(self, kind: str, text: str) -> str:
        if kind not in KINDS:
            raise HubError(f"super admin：不认识的事项 {kind!r}，应为 {'|'.join(KINDS)} 之一")
        r = self.resident.ask_json(pack(kind, {"text": text}), {"say"})
        return field(r, "say", str, "super admin").strip()  # 没必要说时是空字符串
