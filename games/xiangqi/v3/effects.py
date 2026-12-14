"""效果解释器：事件触发 → 条件 → 动作；与目标 DSL 共享选择器/条件系统。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .context import Context

_MECH_TO_RUNTIME = {
    "mech.freeze": "skip_turns",
    "mech.ai_takeover": "ai_control",
    "mech.random_steps": "random_moves",
    "mech.move_limit": "move_limits",
    "mech.player_control": "player_control",
    "mech.extra_turn": "extra_turns",
}


class EffectInterpreter:
    def __init__(self, vm: Any):
        self.vm = vm
        self.max_depth = 8

    def run(self, event: str, state: Dict[str, Any], ctx: Context,
            depth: int = 0) -> None:
        if depth > self.max_depth:
            return                       # 编译期已禁止循环，这里是运行期熔断
        for eff in self.vm.effects:
            if eff.get("on") != event:
                continue
            if not ctx.eval_conditions(eff.get("when")):
                continue
            for act in eff.get("do") or []:
                self.apply(act, state, ctx, depth)

    def apply(self, act: dict, state: Dict[str, Any], ctx: Context, depth: int) -> None:
        kind = act.get("kind")
        p = act.get("params") or {}
        vm = self.vm

        if kind == "action.spawn":
            pos = ctx.resolve_pos(p.get("at"), "$dest")
            if not pos:
                return
            if vm.piece_at(state, pos):
                return
            ptype = vm.resolve(p.get("type"), ctx)
            side = ctx.resolve_side(p.get("side")) or ctx.actor
            n = sum(1 for q in state.get("pieces", []) if q.get("side") == side) + 1
            state.setdefault("pieces", []).append({
                "id": f"{side}_{ptype}_{n}", "type": ptype, "side": side,
                "name": p.get("name") or vm.name_for_type(ptype, side),
                "position": list(pos), "is_alive": True, "custom_properties": {},
            })
        elif kind == "action.remove":
            pid = vm.resolve(p.get("target"), ctx)
            for q in state.get("pieces", []):
                if q.get("id") == pid:
                    q["is_alive"] = False
                    break
        elif kind == "action.transform":
            pid = vm.resolve(p.get("target"), ctx)
            ptype = vm.resolve(p.get("to_type"), ctx)
            for q in state.get("pieces", []):
                if q.get("id") == pid:
                    q["type"] = ptype
                    q["name"] = vm.name_for_type(ptype, q.get("side"))
                    break
        elif kind == "action.teleport":
            pid = vm.resolve(p.get("target"), ctx)
            pos = ctx.resolve_pos(p.get("to"), "$dest")
            for q in state.get("pieces", []):
                if q.get("id") == pid and pos and not vm.piece_at(state, pos):
                    q["position"] = list(pos)
                    break
        elif kind == "action.set_var":
            name = p.get("name")
            variables = state.setdefault("variables", {})
            cur = variables.get(name, 0)
            try:
                value = p.get("value", 0)
                op = p.get("op", "=")
                if op == "+=":
                    variables[name] = cur + value
                elif op == "-=":
                    variables[name] = cur - value
                else:
                    variables[name] = value
            except (TypeError, ValueError):
                variables[name] = p.get("value", 0)
        elif kind == "action.grant_ap":
            side = ctx.resolve_side(p.get("side")) or ctx.actor
            ts = state.setdefault("turn_steps", {"side": side, "allowed": 1, "used": 0})
            if ts.get("side") == side:
                try:
                    ts["allowed"] = int(ts.get("allowed", 1)) + int(p.get("count", 1))
                except (TypeError, ValueError):
                    pass
        elif kind == "action.apply_mech":
            bucket = _MECH_TO_RUNTIME.get(p.get("mech"))
            if bucket:
                side = ctx.resolve_side(p.get("side")) or ctx.actor
                remaining = p.get("turns", p.get("count", -1))
                mech = state.setdefault("mechanisms", {})
                item = {"side": side, "remaining": remaining, "reason": p.get("reason") or p["mech"]}
                if bucket == "move_limits":
                    item["limit"] = remaining
                    item["remaining_moves"] = remaining
                mech.setdefault(bucket, []).append(item)
        elif kind == "action.emit":
            self.run(p.get("event"), state, ctx, depth + 1)
        elif kind == "action.custom":
            vm.eval_plugin(p.get("plugin"), p, ctx)


__all__ = ["EffectInterpreter"]
