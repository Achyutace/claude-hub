"""super admin 的租约：纯逻辑，不碰网络、不开线程、不 sleep，时间全部来自注入的 now()。"""
from .core import HubError

_OK, _BROKEN, _NOT_SUPER = "ok", "broken", "not_super"


class Lease:
    can_serve = True  # False = 本机当不了 super

    def __init__(self, me, order, heartbeat_sec, stepdown_sec, takeover_sec, now):
        if me not in order:
            raise HubError(f"创建租约：本机名「{me}」不在接任顺序 {list(order)} 里")
        for label, value in (("heartbeat_sec", heartbeat_sec), ("stepdown_sec", stepdown_sec),
                             ("takeover_sec", takeover_sec)):
            if not value > 0:
                raise HubError(f"创建租约：{label} 应为正数，实际是 {value}")
        if stepdown_sec >= takeover_sec:
            raise HubError(f"创建租约：stepdown_sec（{stepdown_sec}）应小于 takeover_sec（{takeover_sec}），"
                           "停职必须早于别人接任")
        self.me = me
        self.order = list(order)
        self._rank = self.order.index(me)
        self._heartbeat = heartbeat_sec
        self._stepdown = stepdown_sec
        self._takeover = takeover_sec
        self._now = now
        self._created = now()
        self._echo_at = None          # 最近一次听到自己回声的时刻
        self._listen_until = self._created + takeover_sec
        self._beats = {}              # 别人名字 -> (收到时刻, 状态, 进入该状态的时刻, 序号)
        self._seq = 0
        self._incumbent = None        # 最近一个自称 super 的别人
        self._super = False
        self._lost = False            # 已在 seen() 里停职，等 tick() 报告
        self._own_broken = False      # 自己最近一条回声报的是「我是 super 但 super 对话不可用」

    def set_order(self, order):
        """名册变了：新人排进来，走了的忘掉。"""
        if self.me not in order:
            raise HubError(f"更新接任顺序：新顺序 {list(order)} 里没有本机「{self.me}」")
        self.order = list(order)
        self._rank = self.order.index(self.me)
        self._beats = {n: b for n, b in self._beats.items() if n in self.order}
        if self._incumbent not in self._beats:
            self._incumbent = None

    @property
    def is_super(self):
        return self._super

    def seen(self, from_, is_super, super_ok):
        if from_ not in self.order:
            raise HubError(f"收到心跳：「{from_}」不在接任顺序 {self.order} 里")
        now = self._now()
        if from_ == self.me:
            last = self._created if self._echo_at is None else self._echo_at
            if now - last > self._stepdown:
                # 断线后恢复：重新静听。机器休眠时回声可能先于 tick() 到达，这里也要停职
                self._listen_until = now + self._takeover
                if self._super:
                    self._super = False
                    self._lost = True
            self._echo_at = now
            self._own_broken = bool(is_super) and not super_ok
            return
        state = _NOT_SUPER if not is_super else (_OK if super_ok else _BROKEN)
        prev = self._beats.get(from_)
        # 持续报同一状态时保留起点，否则错开等待会被每条心跳重置
        since = prev[2] if prev is not None and prev[1] == state else now
        self._seq += 1
        self._beats[from_] = (now, state, since, self._seq)
        if is_super:
            self._incumbent = from_

    def _connected(self, now):
        return self._echo_at is not None and now - self._echo_at <= self._stepdown

    def _valid_incumbents(self, now):
        return [name for name, (at, state, _, _) in self._beats.items()
                if state == _OK and now - at <= self._takeover]

    def _vacant_long_enough(self, now):
        if self._incumbent is None:
            return True
        at, state, since, _ = self._beats[self._incumbent]
        stagger = self._rank * self._heartbeat
        if state == _OK:
            return now >= at + self._takeover + stagger
        if state == _BROKEN:
            # 多等一个半心跳：刚接任时 super 对话还在启动，头一条心跳可能报不可用，不能因此就被顶掉
            return now >= since + 1.5 * self._heartbeat + stagger
        return now >= since + stagger

    def tick(self):
        now = self._now()
        if self._lost:
            self._lost = False
            return "step_down"
        valid = self._valid_incumbents(now)
        if self._super:
            # 已有别人有效在任时：我排在后面，或我自己的 super 对话不可用，就退位
            if (not self._connected(now) or not self.can_serve
                    or any(self.order.index(name) < self._rank for name in valid)
                    or (self._own_broken and valid)):
                self._super = False
                self._own_broken = False
                return "step_down"
            return None
        if (self.can_serve and self._connected(now)
                and now >= self._listen_until + self._rank * self._heartbeat
                and not valid and self._vacant_long_enough(now)):
            self._super = True
            return "become"
        return None

    def current(self):
        if self._super:
            return self.me
        valid = self._valid_incumbents(self._now())
        if not valid:
            return None
        return max(valid, key=lambda name: (self._beats[name][0], self._beats[name][3]))

    def offline(self):
        now = self._now()
        result = []
        for name in self.order:
            if name == self.me:
                continue
            beat = self._beats.get(name)
            if beat is None:
                if now - self._created >= self._takeover:
                    result.append(name)
            elif now - beat[0] > self._takeover:
                result.append(name)
        return result
