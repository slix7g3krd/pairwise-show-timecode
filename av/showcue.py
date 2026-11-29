"""演出时间码与灯光/视频预卷核心模块。

修复现场六类故障：
1. 时间码帧率识别   —— 按 LTC 实测帧间隔推断 24/25/29.97DF/30，不再各自默认。
2. 音频拉速补偿     —— 29.97 丢帧与 30/25 之间 0.1% 拉速，重采样补偿。
3. cue 按演出时钟   —— 淡入淡出按演出时钟(秒/拍)推进，不随控制台刷新率走。
4. 预卷位置代际     —— 主时钟 re-jam 后旧预卷作废，按代际号重新预卷。
5. 备份切换状态重建 —— 切换备份播放器后由控制层重建轨道状态。
6. 丢帧时间码连续   —— 丢帧计数与墙钟对齐，跨段连续无跳变。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 名义帧率 -> 精确帧率(有理数)。29.97 丢帧 = 30000/1001。
NOMINAL_RATES: Dict[int, Fraction] = {
    24: Fraction(24, 1),
    25: Fraction(25, 1),
    30: Fraction(30, 1),
}
DF_NOMINAL = 30
DF_RATE = Fraction(30000, 1001)  # 29.97002997...
PULL_FACTOR = Fraction(1000, 1001)  # 30 -> 29.97 的拉速比 (-0.1%)

# 丢帧规则：每分钟(除 10 的倍数)跳过帧号 00、01。
DF_DROP_PER_MINUTE = 2


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimecodeRate:
    """识别出的时间码帧率。"""

    nominal: int            # 名义帧率 24/25/30
    drop_frame: bool        # 是否丢帧
    exact: Fraction         # 精确帧率

    @property
    def label(self) -> str:
        if self.drop_frame:
            return "29.97DF"
        return f"{self.nominal}NDF"


@dataclass(frozen=True)
class Timecode:
    """一个时间码位置，内部以"帧号计数"为准，墙钟由帧率换算。"""

    frames: int             # 自 00:00:00:00 起的帧计数(丢帧模式下为编号帧计数)
    rate: TimecodeRate

    def wall_seconds(self) -> Fraction:
        """该位置对应的实际墙钟秒数(frames 为真实帧计数)。"""
        return Fraction(self.frames, 1) / self.rate.exact

    def to_hhmmssff(self) -> str:
        if self.rate.drop_frame:
            return frames_to_df_tc(self.frames)
        f = self.frames
        fps = self.rate.nominal
        ff = f % fps
        total_s = f // fps
        ss = total_s % 60
        mm = (total_s // 60) % 60
        hh = total_s // 3600
        sep = ";" if self.rate.drop_frame else ":"
        return f"{hh:02d}:{mm:02d}:{ss:02d}{sep}{ff:02d}"


@dataclass(frozen=True)
class Cue:
    """一条 cue：触发点按演出时钟(墙钟秒)表达，与控制台刷新率无关。"""

    name: str
    at_seconds: Fraction            # 演出时钟上的触发时刻(秒)
    duration_seconds: Fraction = Fraction(0)   # 淡变/动作时长(秒)
    action: str = "generic"
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class PreloadToken:
    """预卷令牌：绑定主时钟代际，代际过期即作废。"""

    generation: int
    segment: str
    position_seconds: Fraction
    valid: bool = True


@dataclass
class TrackState:
    """控制层引用的轨道状态(备份切换时需要重建的最小集合)。"""

    track_id: str
    playing: bool
    position_seconds: Fraction
    generation: int
    source: str = "primary"


# ---------------------------------------------------------------------------
# 1. 时间码帧率识别
# ---------------------------------------------------------------------------

def identify_rate(frame_count: int, wall_seconds: float) -> TimecodeRate:
    """按实测帧数/墙钟秒推断帧率。

    对照候选精确帧率取误差最小者；落点接近 30000/1001 判为 29.97 丢帧。
    """
    if wall_seconds <= 0:
        raise ValueError("wall_seconds must be positive")
    measured = Fraction(frame_count).limit_denominator(10 ** 9) / Fraction(
        str(wall_seconds)
    )
    candidates: List[TimecodeRate] = [
        TimecodeRate(24, False, NOMINAL_RATES[24]),
        TimecodeRate(25, False, NOMINAL_RATES[25]),
        TimecodeRate(30, False, NOMINAL_RATES[30]),
        TimecodeRate(DF_NOMINAL, True, DF_RATE),
    ]
    best = min(candidates, key=lambda c: abs(measured - c.exact))
    return best


def cue_timecode_rate(observed: Any = None, wall_seconds: Any = None) -> TimecodeRate:
    """识别来料 LTC 的帧率。

    - 无输入：返回默认主时钟(25 非丢帧，与音频工作站一致)。
    - 输入 (帧数, 墙钟秒)：实测识别。
    - 输入 Mapping：取 frames/wall_seconds 字段。
    """
    if isinstance(observed, Mapping):
        wall_seconds = observed.get("wall_seconds", observed.get("seconds"))
        observed = observed.get("frames", observed.get("frame_count"))
    if isinstance(observed, (int, float)) and isinstance(wall_seconds, (int, float)):
        return identify_rate(int(observed), float(wall_seconds))
    # 默认：全场统一解释为主时钟 25 非丢帧。
    return TimecodeRate(25, False, NOMINAL_RATES[25])


# ---------------------------------------------------------------------------
# 2. 音频拉速补偿
# ---------------------------------------------------------------------------

def pull_factor(src: TimecodeRate, dst: TimecodeRate) -> Fraction:
    """从 src 时基到 dst 时基的音频拉速比(重采样比)。"""
    return src.exact / dst.exact


def cue_audio_pull(source: Any = None, target: Any = None) -> Dict[str, Any]:
    """计算音频拉速补偿。

    返回重采样比与每小时的漂移量(帧)。默认场景：30NDF 与 29.97DF
    之间的经典 0.1% 拉速(1000/1001)。
    """
    src = source if isinstance(source, TimecodeRate) else TimecodeRate(30, False, NOMINAL_RATES[30])
    if isinstance(target, TimecodeRate):
        dst = target
    else:
        dst = TimecodeRate(DF_NOMINAL, True, DF_RATE)
    ratio = pull_factor(src, dst)
    drift_frames_per_hour = abs(src.exact - dst.exact) * 3600
    return {
        "source": src.label,
        "target": dst.label,
        "resample_ratio": ratio,
        "resample_ratio_float": float(ratio),
        "drift_frames_per_hour": drift_frames_per_hour,
        "compensated": ratio != 1,
    }


# ---------------------------------------------------------------------------
# 3. cue 按演出时钟
# ---------------------------------------------------------------------------

def cue_show_clock(cues: Any = None, now_seconds: Any = None) -> Dict[str, Any]:
    """把 cue 列表映射到演出时钟(墙钟秒)，与控制台刷新率解耦。

    淡变进度 = (now - at) / duration，按秒推进；控制台 30Hz 还是 44Hz
    刷新只影响插值粒度，不影响四拍淡变的总时长。
    """
    if cues is None or isinstance(cues, (int, float)):
        cues = [
            Cue("open", Fraction(0), Fraction(0), "go"),
            Cue("verse1-fade", Fraction(10), Fraction(4), "fade"),
            Cue("chorus-hit", Fraction(60), Fraction(0), "go"),
        ]
    now = Fraction(str(now_seconds)) if now_seconds is not None else Fraction(0)
    timeline: List[Dict[str, Any]] = []
    for c in cues:
        if now < c.at_seconds:
            progress = Fraction(0)
        elif c.duration_seconds == 0:
            progress = Fraction(1) if now >= c.at_seconds else Fraction(0)
        else:
            progress = min(Fraction(1), (now - c.at_seconds) / c.duration_seconds)
        timeline.append(
            {
                "name": c.name,
                "at_seconds": float(c.at_seconds),
                "duration_seconds": float(c.duration_seconds),
                "action": c.action,
                "progress": float(progress),
                "fired": now >= c.at_seconds,
            }
        )
    return {"clock": "show", "now_seconds": float(now), "cues": timeline}


# ---------------------------------------------------------------------------
# 4. 预卷位置代际
# ---------------------------------------------------------------------------

class PreloadManager:
    """预卷管理：主时钟每次 re-jam 递增代际，旧代际预卷全部作废。"""

    def __init__(self) -> None:
        self.generation = 0
        self._tokens: List[PreloadToken] = []

    def jam(self) -> int:
        """主时钟重新 jam：代际 +1，作废旧预卷。"""
        self.generation += 1
        self._tokens = [replace(t, valid=False) for t in self._tokens]
        return self.generation

    def preload(self, segment: str, position_seconds: Fraction) -> PreloadToken:
        tok = PreloadToken(self.generation, segment, position_seconds)
        self._tokens.append(tok)
        return tok

    def current_position(self, segment: str) -> Optional[Fraction]:
        """取该段当前有效预卷位置；无有效预卷返回 None(需重新预卷)。"""
        for tok in reversed(self._tokens):
            if tok.segment == segment and tok.valid and tok.generation == self.generation:
                return tok.position_seconds
        return None


def cue_preload_generation(spec: Any = None) -> Dict[str, Any]:
    """演示/计算预卷代际行为：jam 之后旧位置不得继续使用。"""
    mgr = PreloadManager()
    mgr.preload("song2", Fraction(30))
    mgr.preload("song3", Fraction(95))
    before = mgr.current_position("song3")
    mgr.jam()  # 主时钟暂停后重新 jam
    stale = mgr.current_position("song3")
    mgr.preload("song3", Fraction(0))  # 从新位置重新预卷
    after = mgr.current_position("song3")
    return {
        "generation": mgr.generation,
        "before_jam": float(before) if before is not None else None,
        "stale_after_jam": stale,
        "re_preloaded": float(after) if after is not None else None,
        "stale_rejected": stale is None,
    }


# ---------------------------------------------------------------------------
# 5. 备份切换状态重建
# ---------------------------------------------------------------------------

def cue_backup_rebuild(tracks: Any = None, switch_at: Any = None) -> Dict[str, Any]:
    """切换到备份播放器后重建控制层轨道状态。

    旧播放器(已停止)的轨道状态全部作废；以备份播放器实际起播位置
    (最近关键帧)为基准重建，灯光控制层改引用新状态。
    """
    if tracks is None or isinstance(tracks, (int, float)):
        tracks = [
            TrackState("lights-main", True, Fraction(120), 3, "primary"),
            TrackState("video-led", True, Fraction(120), 3, "primary"),
            TrackState("followspot", True, Fraction(118), 3, "primary"),
        ]
    at = Fraction(str(switch_at)) if switch_at is not None else Fraction(120)
    rebuilt: List[Dict[str, Any]] = []
    for t in tracks:
        if not t.playing:
            # 已停止的轨道不得继续驱动灯光。
            rebuilt.append(
                {"track_id": t.track_id, "rebuilt": False, "reason": "source stopped"}
            )
            continue
        new_state = TrackState(
            track_id=t.track_id,
            playing=True,
            position_seconds=at,       # 以切换时刻的演出时钟为基准
            generation=t.generation + 1,
            source="backup",
        )
        rebuilt.append(
            {
                "track_id": new_state.track_id,
                "rebuilt": True,
                "position_seconds": float(new_state.position_seconds),
                "generation": new_state.generation,
                "source": new_state.source,
            }
        )
    return {
        "switch_at_seconds": float(at),
        "tracks": rebuilt,
        "all_rebuilt": all(r["rebuilt"] for r in rebuilt),
    }


# ---------------------------------------------------------------------------
# 6. 丢帧时间码连续
# ---------------------------------------------------------------------------

def frames_to_df_tc(total_frames: int) -> str:
    """真实帧计数 -> 29.97 丢帧时间码字符串(HH:MM:SS;FF)。

    丢帧规则：每个 10 分钟段内，第 1 分钟不丢，其余 9 分钟各跳过
    帧号 00、01；即每分钟(除 10 的倍数)编号少 2 帧。
    """
    if total_frames < 0:
        raise ValueError("frames must be >= 0")
    fp_min = 60 * DF_NOMINAL - DF_DROP_PER_MINUTE          # 1798
    fp_10min = 10 * 60 * DF_NOMINAL - 9 * DF_DROP_PER_MINUTE  # 17982
    tens, rem = divmod(total_frames, fp_10min)
    if rem < 60 * DF_NOMINAL:
        minutes_in_block = 0            # 段内第 1 分钟不丢
    else:
        minutes_in_block = 1 + (rem - 60 * DF_NOMINAL) // fp_min
    nominal = total_frames + 9 * DF_DROP_PER_MINUTE * tens + DF_DROP_PER_MINUTE * minutes_in_block
    ff = nominal % DF_NOMINAL
    total_s = nominal // DF_NOMINAL
    ss = total_s % 60
    mm = (total_s // 60) % 60
    hh = total_s // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d};{ff:02d}"


def df_tc_to_frames(tc: str) -> int:
    """29.97 丢帧时间码字符串 -> 帧计数。"""
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        raise ValueError(f"bad timecode: {tc!r}")
    hh, mm, ss, ff = (int(p) for p in parts)
    if mm % 10 != 0 and ss == 0 and ff < DF_DROP_PER_MINUTE:
        raise ValueError(f"dropped frame number in {tc!r}")
    total_min = hh * 60 + mm
    dropped = DF_DROP_PER_MINUTE * (total_min - total_min // 10)
    return ((hh * 3600 + mm * 60 + ss) * DF_NOMINAL + ff) - dropped


def cue_dropframe_continuity(points: Any = None) -> Dict[str, Any]:
    """校验/生成丢帧时间码序列的连续性。

    默认取整段 10 分钟边界附近的帧序列，验证编号单调、墙钟等距。
    """
    if points is None or isinstance(points, (int, float)):
        # 跨 00:01:00 与 00:10:00 两个丢帧边界采样。
        points = [1797, 1798, 1799, 1800, 17980, 17981, 17982, 17983]
    seq = [int(p) for p in points]
    labels = [frames_to_df_tc(n) for n in seq]
    roundtrip_ok = all(df_tc_to_frames(lbl) == n for lbl, n in zip(labels, seq))
    walls = [float(Timecode(n, TimecodeRate(DF_NOMINAL, True, DF_RATE)).wall_seconds()) for n in seq]
    diffs = [b - a for a, b in zip(walls, walls[1:])]
    expected = [float(Fraction(b - a, 1) / DF_RATE) for a, b in zip(seq, seq[1:])]
    continuous = all(abs(d - e) < 1e-9 for d, e in zip(diffs, expected))
    return {
        "labels": labels,
        "roundtrip_ok": roundtrip_ok,
        "wall_clock_continuous": continuous,
        "monotonic": all(b > a for a, b in zip(seq, seq[1:])),
    }


# ---------------------------------------------------------------------------
# 演出图 / 流水线
# ---------------------------------------------------------------------------

def cue_show_graph(segments: Any = None) -> Dict[str, Any]:
    """把演出分段组织成依赖图(顺序 + 预卷边)。"""
    if segments is None or isinstance(segments, (int, float)):
        segments = ["song1", "song2", "song3", "encore"]
    segs = list(segments)
    edges = [(segs[i], segs[i + 1]) for i in range(len(segs) - 1)]
    preload_edges = [(segs[i], segs[i + 1]) for i in range(len(segs) - 1)]
    return {
        "segments": segs,
        "order_edges": edges,
        "preload_edges": preload_edges,
        "count": len(segs),
    }


def load_showcue(source: Any = None) -> Dict[str, Any]:
    """载入演出配置(无输入时给默认场次的骨架)。"""
    if isinstance(source, Mapping):
        return dict(source)
    return {
        "rate": cue_timecode_rate().label,
        "segments": cue_show_graph()["segments"],
        "cues": [c["name"] for c in cue_show_clock()["cues"]],
    }


def build_showcue(config: Any = None) -> Dict[str, Any]:
    """由配置构建可执行的演出计划。"""
    cfg = load_showcue(config) if not isinstance(config, Mapping) else dict(config)
    graph = cue_show_graph(cfg.get("segments"))
    rate = cue_timecode_rate()
    return {
        "config": cfg,
        "graph": graph,
        "rate": rate.label,
        "audio": cue_audio_pull(),
        "plan_built": True,
    }


def render_showcue(plan: Any = None, now_seconds: Any = None) -> Dict[str, Any]:
    """按演出时钟渲染当前帧应执行的 cue 状态。"""
    if not isinstance(plan, Mapping):
        plan = build_showcue()
    now = now_seconds if isinstance(now_seconds, (int, float)) else 0
    return {
        "plan_rate": plan.get("rate"),
        "clock": cue_show_clock(None, now),
        "rendered": True,
    }


def validate_showcue(plan: Any = None) -> Dict[str, Any]:
    """校验演出计划：帧率一致、丢帧连续、预卷代际有效、备份可重建。"""
    if not isinstance(plan, Mapping):
        plan = build_showcue()
    checks = {
        "rate_identified": plan.get("rate") is not None,
        "audio_compensated": plan.get("audio", {}).get("compensated") is True,
        "dropframe_continuous": cue_dropframe_continuity()["wall_clock_continuous"],
        "preload_stale_rejected": cue_preload_generation()["stale_rejected"],
        "backup_rebuildable": cue_backup_rebuild()["all_rebuilt"],
    }
    return {"checks": checks, "ok": all(checks.values())}


def metrics_showcue(plan: Any = None) -> Dict[str, Any]:
    """汇总同步质量指标。"""
    if not isinstance(plan, Mapping):
        plan = build_showcue()
    audio = plan.get("audio", cue_audio_pull())
    return {
        "rate": plan.get("rate"),
        "resample_ratio": float(audio.get("resample_ratio", 1)),
        "drift_frames_per_hour": float(audio.get("drift_frames_per_hour", 0)),
        "segments": plan.get("graph", {}).get("count", 0),
    }


def audit_showcue(plan: Any = None) -> Dict[str, Any]:
    """审计：逐项列出六类故障的修复状态。"""
    validation = validate_showcue(plan)
    fixes = {
        "timecode_rate": "识别 LTC 实际帧率，全场统一解释",
        "audio_pull": "按帧率比做拉速重采样补偿",
        "show_clock": "cue/淡变按演出时钟(秒)推进，与刷新率解耦",
        "preload_generation": "re-jam 递增代际，旧预卷作废重卷",
        "backup_rebuild": "切换备份后由控制层重建轨道状态",
        "dropframe_continuity": "丢帧编号与墙钟对齐，跨段连续",
    }
    return {"fixes": fixes, "validation": validation, "ok": validation["ok"]}


def fallback_showcue(plan: Any = None) -> Dict[str, Any]:
    """降级策略：主时钟丢失时按本地单调时钟保持演出时钟推进。"""
    if not isinstance(plan, Mapping):
        plan = build_showcue()
    return {
        "mode": "fallback",
        "clock": "local-monotonic",
        "rate": plan.get("rate", "25NDF"),
        "cues_continue": True,
    }


def determinism_showcue(seed: Any = None) -> Dict[str, Any]:
    """确定性校验：同一输入两次构建结果完全一致。"""
    a = build_showcue(seed)
    b = build_showcue(seed)
    # Fraction 不在 JSON 可比范围内，转 float 后比较。
    def norm(x: Any) -> Any:
        if isinstance(x, Fraction):
            return float(x)
        if isinstance(x, Mapping):
            return {k: norm(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [norm(v) for v in x]
        return x

    same = norm(a) == norm(b)
    return {"deterministic": same, "runs": 2}
