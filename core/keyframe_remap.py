"""Move/restore existing keyframes on a Fusion BezierSpline in time.

Not specific to any one apply mode — remaps whatever keyframes are already
on the spline, so it works uniformly whether the curve was authored by hand,
by easing/OKF (reshape-in-place, no baking), or by a procedural bake mode.
See docs/keyframe_engine.md for the full rationale: SetKeyFrames() never
deletes a key absent from the table it's given, so a full clear-and-rewrite
via a sacrificial anchor keyframe is required — see _call_set_kf/_delete_
keyframes in curve_engine.py, reused here rather than reimplemented.
"""

import logging

from core.curve_engine import (
    _call_set_kf, _delete_keyframes, _lookup_kf_entry, _strip_locks,
)

log = logging.getLogger("mflow")

_ANCHOR_MARGIN = 100000.0


class RemapResult:
    def __init__(self, ok: bool, message: str = "", spline_name: str = ""):
        self.ok = ok
        self.message = message
        self.spline_name = spline_name

    def __bool__(self):
        return self.ok

    def __repr__(self):
        return f"RemapResult(ok={self.ok}, message={self.message!r}, spline_name={self.spline_name!r})"


def _spline_name(spline):
    try:
        return spline.Name
    except Exception:
        return "<spline>"


def _mapping_target(mapping: dict, old_time):
    """Tolerant lookup: mapping keys/spline times may echo back as a
    different numeric type (int written, float read back)."""
    try:
        old_f = float(old_time)
    except (TypeError, ValueError):
        return None
    for k, v in mapping.items():
        try:
            if abs(float(k) - old_f) < 1e-6:
                return v
        except (TypeError, ValueError):
            continue
    return None


def remap_spline_keys(spline, mapping: dict) -> RemapResult:
    """Move keyframes on `spline` per `mapping` ({old_time: new_time}).

    Every key in `mapping` must be an existing keyframe time — validated
    up front, nothing is touched on failure. Keys on the spline not in
    `mapping` keep their own time. The mapping must be injective and must
    not land on an untouched key's time; both are checked before any write.
    Atomic for this one spline: on any failure the spline is left in (or
    restored to) its original state. NOT atomic across multiple splines —
    callers doing a multi-spline operation must snapshot each spline's
    GetKeyFrames() themselves and roll back on partial failure.
    """
    name = _spline_name(spline)
    if not mapping:
        return RemapResult(True, "nothing to remap", name)

    get_kf = getattr(spline, "GetKeyFrames", None)
    set_kf = getattr(spline, "SetKeyFrames", None)
    if not callable(get_kf) or not callable(set_kf):
        return RemapResult(False, "spline missing GetKeyFrames/SetKeyFrames", name)

    sd = get_kf()
    if not isinstance(sd, dict) or not sd:
        return RemapResult(False, "spline has no keyframes", name)

    missing = [k for k in mapping if _lookup_kf_entry(sd, k) is None]
    if missing:
        return RemapResult(False, f"mapping key(s) not on spline: {missing}", name)

    all_times = list(sd.keys())
    new_times = []
    for t in all_times:
        target = _mapping_target(mapping, t)
        new_times.append(round(float(target if target is not None else t), 6))
    if len(set(new_times)) != len(new_times):
        return RemapResult(False, "mapping is not injective — two keys would collide", name)

    anchor = min([float(t) for t in all_times] + [float(v) for v in mapping.values()]) - _ANCHOR_MARGIN

    if not _call_set_kf(spline, {anchor: {1: 0.0}}):
        return RemapResult(False, "anchor write failed", name)

    if not _delete_keyframes(spline, list(all_times)):
        _delete_keyframes(spline, [anchor])
        return RemapResult(False, "could not clear original keyframes for rewrite", name)

    new_tbl = {}
    for t in all_times:
        entry = dict(sd[t]) if isinstance(sd[t], dict) else sd[t]
        target = _mapping_target(mapping, t)
        new_tbl[float(target if target is not None else t)] = entry
    _strip_locks(new_tbl)

    ok = _call_set_kf(spline, new_tbl)
    _delete_keyframes(spline, [anchor])
    if not ok:
        log.warning(f"[MFlow] remap_spline_keys: rewrite failed on '{name}', attempting restore")
        restore_spline_keys(spline, sd)
        return RemapResult(False, "rewrite failed, original state restored", name)
    return RemapResult(True, f"remapped {len(mapping)} keyframe(s)", name)


def restore_spline_keys(spline, original_kf: dict) -> bool:
    """Force `spline` back to exactly `original_kf` (a prior GetKeyFrames()
    snapshot). Clears whatever is currently on the spline — including any
    partial/corrupt state from a failed remap — and writes the snapshot
    fresh. Used for undo and for rolling back a multi-spline batch when one
    spline fails partway through.
    """
    name = _spline_name(spline)
    get_kf = getattr(spline, "GetKeyFrames", None)
    set_kf = getattr(spline, "SetKeyFrames", None)
    if not callable(get_kf) or not callable(set_kf):
        log.warning(f"[MFlow] restore_spline_keys: '{name}' missing GetKeyFrames/SetKeyFrames")
        return False
    if not original_kf:
        return True

    current = get_kf()
    current_times = list(current.keys()) if isinstance(current, dict) else []
    anchor_pool = list(original_kf.keys()) + current_times
    anchor = (min(float(t) for t in anchor_pool) - _ANCHOR_MARGIN) if anchor_pool else -_ANCHOR_MARGIN

    if not _call_set_kf(spline, {anchor: {1: 0.0}}):
        log.warning(f"[MFlow] restore_spline_keys: anchor write failed on '{name}'")
        return False

    if current_times and not _delete_keyframes(spline, current_times):
        log.warning(f"[MFlow] restore_spline_keys: could not clear current state on '{name}'")
        _delete_keyframes(spline, [anchor])
        return False

    new_tbl = {float(t): (dict(v) if isinstance(v, dict) else v) for t, v in original_kf.items()}
    _strip_locks(new_tbl)
    ok = _call_set_kf(spline, new_tbl)
    _delete_keyframes(spline, [anchor])
    if not ok:
        log.warning(f"[MFlow] restore_spline_keys: rewrite failed on '{name}'")
    return ok
