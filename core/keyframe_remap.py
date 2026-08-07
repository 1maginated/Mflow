"""Move/restore existing keyframes on a Fusion BezierSpline in time.

Not specific to any one apply mode — remaps whatever keyframes are already
on the spline, so it works uniformly whether the curve was authored by hand,
by easing/OKF (reshape-in-place, no baking), or by a procedural bake mode.

Implements the anchor technique exactly as empirically verified (9
consecutive live runs, bit-for-bit identical results) against a live
Fusion session: add a sacrificial anchor keyframe far outside any real
range, delete every real key (verified fully cleared before proceeding),
write the entire new set in ONE call, remove the anchor. See
docs/keyframe_engine.md for the full evidence — do not "simplify" this
without reading it; every non-obvious step here exists because a simpler
version reproducibly corrupted data.

Reuses curve_engine.py's hardened primitives (_call_set_kf, _delete_
keyframes, _strip_locks, _lookup_kf_entry) rather than reimplementing them.
"""

import logging

from core.curve_engine import (
    _call_set_kf, _delete_keyframes, _lookup_kf_entry, _strip_locks,
)

log = logging.getLogger("mflow")

_ANCHOR_MARGIN = 10_000_000.0


class RemapResult:
    __slots__ = ("ok", "message", "spline_name")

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


def _anchor_present(spline, anchor) -> bool:
    get_kf = getattr(spline, "GetKeyFrames", None)
    if not callable(get_kf):
        return False
    try:
        fresh = get_kf()
    except Exception:
        return False
    return _lookup_kf_entry(fresh, anchor) is not None if isinstance(fresh, dict) else False


def remap_spline_keys(spline, mapping: dict) -> RemapResult:
    """Move keyframes on `spline` per `mapping` ({old_time: new_time}).

    Every key in `mapping` must be an existing keyframe time — validated
    up front, nothing is touched on failure. Keys on the spline not in
    `mapping` keep their own time. The mapping must be injective, and no
    remapped time may land on a keyframe that was NOT in the mapping
    (that keyframe was expected to stay put); both are checked before any
    write. Atomic for this one spline: on any failure the spline is left
    in (or restored to) its original state. NOT atomic across multiple
    splines — callers doing a multi-spline operation must snapshot each
    spline's GetKeyFrames() themselves and roll back on partial failure.
    """
    name = _spline_name(spline)
    if not mapping:
        return RemapResult(True, "nothing to remap", name)

    get_kf = getattr(spline, "GetKeyFrames", None)
    set_kf = getattr(spline, "SetKeyFrames", None)
    if not callable(get_kf) or not callable(set_kf):
        return RemapResult(False, "spline missing GetKeyFrames/SetKeyFrames", name)

    kf_before = get_kf()
    if not isinstance(kf_before, dict) or not kf_before:
        return RemapResult(False, "spline has no keyframes", name)

    missing = [k for k in mapping if _lookup_kf_entry(kf_before, k) is None]
    if missing:
        return RemapResult(False, f"mapping references non-existent key(s): {missing}", name)

    all_times = list(kf_before.keys())
    mapped_new_times = []
    untouched_times = []
    for t in all_times:
        target = _mapping_target(mapping, t)
        if target is None:
            untouched_times.append(round(float(t), 6))
        else:
            mapped_new_times.append(round(float(target), 6))

    if len(set(mapped_new_times)) != len(mapped_new_times):
        return RemapResult(False, "mapping is not injective — two keys would collide", name)
    for nt in mapped_new_times:
        if any(abs(nt - ut) < 1e-6 for ut in untouched_times):
            return RemapResult(False, f"new time {nt} collides with an untouched keyframe", name)

    anchor = min(float(t) for t in all_times) - _ANCHOR_MARGIN

    # Step 1: anchor, verified by actual readback (not just "didn't raise") —
    # if this fails, nothing real has been touched yet, so just bail.
    _call_set_kf(spline, {anchor: {1: 0.0}})
    if not _anchor_present(spline, anchor):
        return RemapResult(False, "failed to add sacrificial anchor — aborted before any delete", name)

    # Step 2: delete every real key from the ORIGINAL snapshot (never a
    # fresh re-read — adding the anchor can itself mutate neighboring
    # handles, see docs/keyframe_engine.md §4.2), then verify the spline
    # is genuinely down to just the anchor before writing anything new.
    if not _delete_keyframes(spline, list(all_times)):
        _delete_keyframes(spline, [anchor])
        return RemapResult(False, "could not clear original keyframes for rewrite", name)

    after_clear = get_kf() or {}
    leftover_real = [t for t in after_clear if abs(float(t) - anchor) > 1e-6]
    if leftover_real:
        restore_spline_keys(spline, kf_before)
        return RemapResult(False, f"delete phase left residual key(s) {leftover_real} — restored original", name)

    # Step 3: write the ENTIRE new set in one call — untouched keys are
    # rewritten too, at their own original time, never "left alone"
    # mid-operation (see docs/keyframe_engine.md §4.1).
    new_tbl = {}
    for t in all_times:
        entry = dict(kf_before[t]) if isinstance(kf_before[t], dict) else kf_before[t]
        target = _mapping_target(mapping, t)
        new_tbl[float(target) if target is not None else float(t)] = entry
    _strip_locks(new_tbl)

    ok = _call_set_kf(spline, new_tbl)
    if not ok:
        for t in list((get_kf() or {}).keys()):
            if abs(float(t) - anchor) > 1e-6:
                _delete_keyframes(spline, [t])
        restore_spline_keys(spline, kf_before)
        return RemapResult(False, "final write failed verification — restored original", name)

    # Step 4: remove the anchor. By now the real new keyframes exist, so
    # this is a normal delete, not the "last key on the spline" edge case —
    # a failure here is cosmetic (a stray keyframe ~10M frames away), not
    # destructive, so it's logged but doesn't fail the whole operation.
    if not _delete_keyframes(spline, [anchor]):
        log.warning(f"[MFlow] remap_spline_keys: anchor cleanup failed on '{name}' — "
                     f"harmless stray keyframe left far outside the real range")

    return RemapResult(True, f"remapped {len(mapping)} keyframe(s)", name)


def restore_spline_keys(spline, original_kf: dict) -> bool:
    """Force `spline` back to exactly `original_kf` (a prior GetKeyFrames()
    snapshot). Clears whatever is CURRENTLY on the spline (read fresh, not
    assumed) — including any partial/corrupt state from a failed remap —
    and writes the snapshot fresh. Used for undo and for rolling back a
    multi-spline batch when one spline fails partway through.
    """
    name = _spline_name(spline)
    get_kf = getattr(spline, "GetKeyFrames", None)
    set_kf = getattr(spline, "SetKeyFrames", None)
    if not callable(get_kf) or not callable(set_kf):
        log.warning(f"[MFlow] restore_spline_keys: '{name}' missing GetKeyFrames/SetKeyFrames")
        return False
    if not original_kf:
        return True

    current = get_kf() or {}
    current_times = list(current.keys()) if isinstance(current, dict) else []
    anchor_pool = [float(t) for t in original_kf] + [float(t) for t in current_times]
    anchor = (min(anchor_pool) - _ANCHOR_MARGIN) if anchor_pool else -_ANCHOR_MARGIN

    _call_set_kf(spline, {anchor: {1: 0.0}})
    if not _anchor_present(spline, anchor):
        log.warning(f"[MFlow] restore_spline_keys: anchor write failed on '{name}' — aborted")
        return False

    if current_times and not _delete_keyframes(spline, current_times):
        log.warning(f"[MFlow] restore_spline_keys: could not clear current state on '{name}'")
        _delete_keyframes(spline, [anchor])
        return False

    new_tbl = {float(t): (dict(v) if isinstance(v, dict) else v) for t, v in original_kf.items()}
    _strip_locks(new_tbl)
    ok = _call_set_kf(spline, new_tbl)
    if not _delete_keyframes(spline, [anchor]):
        log.warning(f"[MFlow] restore_spline_keys: anchor cleanup failed on '{name}' — "
                     f"harmless stray keyframe left far outside the real range")
    if not ok:
        log.warning(f"[MFlow] restore_spline_keys: rewrite failed on '{name}'")
    return ok
