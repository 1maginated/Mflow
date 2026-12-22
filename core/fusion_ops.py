"""Read operations that need many Fusion calls to answer one question.

These run next to the native objects (inside the Fusion host process, see
core/fusion_host.py), so a scan costs the UI side a single round-trip.
Call them through core.fusion_client.run_op(), which also works for the
native objects Resolve injects into the Free launcher.
"""

# Modifiers that MFlow can put easing on. A PolyPath is a motion path; its
# timing lives in the BezierSpline on its Displacement input.
EDITABLE_MODIFIERS = ("BezierSpline", "PolyPath")


def _describe(inp, modifier):
    """(inp_id, meta) for an input driven by an editable modifier, else None."""
    keyframes = modifier.GetKeyFrames()
    if not isinstance(keyframes, dict) or len(keyframes) < 2:
        return None
    attrs = inp.GetAttrs() or {}
    inp_id = attrs.get("INPS_ID", "")
    if not inp_id:
        return None
    return inp_id, {"label": attrs.get("INPS_Name", inp_id),
                    "kf_count": len(keyframes),
                    "input_obj": inp}


def tool_inputs(tool):
    """{inp_id: {label, kf_count, input_obj}} for one tool's animated inputs.

    Only inputs driven by an editable modifier count. GetKeyFrames() on any
    other connection (3D scenes, masks, audio, colour curves) returns the
    upstream tool's time range, which looks like two keyframes but isn't.
    """
    result = {}
    for inp in (tool.GetInputList() or {}).values():
        try:
            out = inp.GetConnectedOutput()
            modifier = out.GetTool() if out else None
            if modifier is None or modifier.ID not in EDITABLE_MODIFIERS:
                continue
            found = _describe(inp, modifier)
            if found:
                result[found[0]] = found[1]
        except Exception:
            continue
    return result


def scan_animated(comp):
    """{tool_name: tool_inputs(tool)} for every animated tool in the comp.

    Starts from the splines and follows them to the inputs they drive.
    Walking every input of every tool instead takes about a minute on a
    350-tool comp; this takes a fraction of a second.
    """
    found = {}
    for modifier_id in EDITABLE_MODIFIERS:
        for modifier in (comp.GetToolList(False, modifier_id) or {}).values():
            try:
                out = modifier.FindMainOutput(1)
                driven = (out.GetConnectedInputs() if out else None) or {}
                for inp in driven.values():
                    entry = _describe(inp, modifier)
                    if entry:
                        found.setdefault(inp.GetTool().Name, {})[entry[0]] = entry[1]
            except Exception:
                continue
    return {name: found[name] for name in sorted(found, key=str.lower)}


def poll_state(comp):
    """(active tool or None, its name, undo stack length)."""
    active = comp.ActiveTool
    return active, (active.Name if active else ""), len(comp.GetUndoStack() or {})


def tool_index(comp):
    """[(name, id)] of every tool in the comp."""
    return [(t.Name, t.ID) for t in (comp.GetToolList(False) or {}).values()]


OPS = {f.__name__: f for f in (tool_inputs, scan_animated, poll_state, tool_index)}
