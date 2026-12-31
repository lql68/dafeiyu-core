"""上中下三层：记忆时间化 → 中层统计 → 上层改信念。

    bottom  给每条记忆补「什么时候」「当时在做什么」（写 livingmemory）
    engine  把几份库按时间对齐，算 frames / links / signals / stuck（写 mid.db）
    top     拿中层算出来的硬证据，回头改 autonomy.db 里信念的置信度

全部零依赖（只用标准库）。库路径由调用方给：

    from dafeiyu import layers

    report = layers.run_all(
        aut=r"D:\\bot\\autonomy.db",
        lm=r"D:\\bot\\livingmemory.db",
        mid=r"D:\\mid\\mid.db",
        dry=True,          # 只算不写
    )

也可以单跑某一层：``layers.bottom.run(lm=..., aut=..., dry=True)``、
``layers.engine.run(aut=..., lm=..., out=..., dry=True)``、
``layers.top.run(aut=..., mid=..., dry=True)``。
"""

from __future__ import annotations

from typing import Any, Optional

from . import bottom, engine, top

__all__ = ["bottom", "engine", "top", "run_all"]


def run_all(*, aut: Optional[str] = None, lm: Optional[str] = None,
            mid: Optional[str] = None, plugin_dir: Optional[str] = None,
            dry: bool = False, ctx_cap: int = bottom.CTX_CAP,
            guard_writer: bool = True, now: Optional[float] = None) -> dict[str, Any]:
    """按 底 → 中 → 上 跑一遍，返回三层的 report。

    dry=True 时：bottom 只统计不写；engine 算到内存库、不落盘；
    顶层不跑（没有新证据可写）。
    任何一步出问题都不影响前面已完成的层（report 里记 ok=False 和 error）。
    """
    out: dict[str, Any] = {"bottom": None, "engine": None, "top": None, "ok": True}
    try:
        out["bottom"] = bottom.run(
            lm=lm, aut=aut, dry=dry, ctx_cap=ctx_cap,
            guard_writer=guard_writer, now=now,
        )
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["bottom"] = {"ok": False, "error": repr(e)}
    try:
        out["engine"] = engine.run(
            aut=aut, lm=lm, out=mid, plugin_dir=plugin_dir, dry=dry, now=now,
        )
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["engine"] = {"ok": False, "error": repr(e)}
    if dry:
        out["top"] = {"ok": True, "dry": True, "skipped": "dry 时顶层不跑"}
    else:
        try:
            out["top"] = top.run(aut=aut, mid=mid, dry=False, now=now)
        except Exception as e:  # noqa: BLE001
            out["ok"] = False
            out["top"] = {"ok": False, "error": repr(e)}
    return out
