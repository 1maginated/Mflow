"""A stand-in for DaVinci Resolve, for tests.

Like fusionscript, every call holds the GIL for as long as it takes. Writing a
number of seconds to the file named by $MFLOW_FAKE_BUSY makes the next call
take that long.

Run as a script it is a Fusion host that connects to a FakeResolve.
"""
import ctypes
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if sys.platform == "win32":
    _sleep_ms = ctypes.PyDLL("kernel32").Sleep       # PyDLL keeps the GIL
else:
    _usleep = ctypes.PyDLL(None).usleep
    def _sleep_ms(ms): _usleep(ms * 1000)


def busy(seconds):
    with open(os.environ["MFLOW_FAKE_BUSY"], "w") as f:
        f.write(str(seconds))


def _maybe_block():
    path = os.environ.get("MFLOW_FAKE_BUSY")
    if path and os.path.exists(path):
        with open(path) as f:
            seconds = float(f.read() or 0)
        os.remove(path)
        _sleep_ms(int(seconds * 1000))


class PyFunctionCall:
    """fusionscript's type name for a bound method."""
    def __init__(self, fn): self._fn = fn
    def __call__(self, *a, **k):
        _maybe_block()
        return self._fn(*a, **k)


class Native:
    """Unknown attributes read as None, methods are PyFunctionCall."""
    __hash__ = None

    def __getattribute__(self, name):
        if name.startswith("_"):
            return object.__getattribute__(self, name)
        try:
            value = object.__getattribute__(self, name)
        except AttributeError:
            return None
        if callable(value) and not isinstance(value, Native):
            return PyFunctionCall(value)
        _maybe_block()
        return value


class Output(Native):
    def __init__(self, tool): self._tool, self._driven = tool, []
    def GetTool(self): return self._tool
    def GetConnectedInputs(self): return dict(enumerate(self._driven, 1))


class Tool(Native):
    def __init__(self, name, id_):
        self.Name, self.ID = name, id_
        self._inputs, self._out = [], Output(self)
    def GetAttrs(self): return {"TOOLS_Name": self.Name, "TOOLS_RegID": self.ID}
    def GetInputList(self): return dict(enumerate(self._inputs, 1))
    def FindMainOutput(self, i): return self._out
    def GetKeyFrames(self): return {1: -1e9, 2: 1e9}     # a time range, not keyframes


class Spline(Tool):
    def __init__(self, name, keyframes):
        super().__init__(name, "BezierSpline")
        self._kf = keyframes
    def GetKeyFrames(self): return {k: dict(v) for k, v in self._kf.items()}
    def SetKeyFrames(self, table, replace=False):
        self._kf = {k: dict(v) for k, v in table.items()}
        return True
    def GetInput(self, t): return self._kf[t][1]


class Input(Native):
    def __init__(self, tool, id_, source=None):
        self._tool, self._id, self._source = tool, id_, source
        tool._inputs.append(self)
        if source is not None:
            source._out._driven.append(self)
    def GetTool(self): return self._tool
    def GetAttrs(self): return {"INPS_ID": self._id, "INPS_Name": self._id}
    def GetConnectedOutput(self): return self._source._out if self._source else None
    def GetKeyFrames(self): return self._source.GetKeyFrames() if self._source else None


class Comp(Native):
    def __init__(self, address, file_name=""):
        self._address = address
        self._file_name = file_name
        self._undo = []
        self.LockDepth = 0
        blur = Tool("Blur1", "Blur")
        size = Spline("Blur1Size", {0.0: {1: 0.0}, 24.0: {1: 10.0}})
        Input(blur, "Size", size)
        Input(blur, "Input", Tool("MediaIn1", "MediaIn"))   # connected, not animated
        Input(blur, "Blend")
        self._tools = [blur, blur._inputs[1]._source, size]
        self.ActiveTool = blur
    def __str__(self): return f"Composition ({self._address}) [App: 'Resolve']"
    def GetAttrs(self): return {"COMPS_FileName": self._file_name, "COMPN_CurrentTime": 5.0}
    def GetUndoStack(self): return dict(enumerate(self._undo, 1))
    def GetToolList(self, selected=False, id_=None):
        return dict(enumerate((t for t in self._tools if id_ in (None, t.ID)), 1))
    def FindTool(self, name): return next((t for t in self._tools if t.Name == name), None)
    def StartUndo(self, name): self._undo.append(name)
    def EndUndo(self, keep): pass
    def Undo(self): self._undo.pop()
    def Redo(self): self._undo.append("redo")
    def Lock(self): self.LockDepth += 1
    def Unlock(self): self.LockDepth -= 1


class Item(Native):
    def __init__(self, name, comp): self._name, self._comp = name, comp
    def GetName(self): return self._name
    def GetFusionCompCount(self): return 1 if self._comp else 0
    def GetFusionCompByIndex(self, i): return self._comp


class FakeResolve(Native):
    """One object plays Resolve, its project manager, project and timeline."""
    def __init__(self):
        # Same tool names in both, like two clips with the same effect.
        comps = [Comp("0x0000000000000A01"), Comp("0x0000000000000B02")]
        self._items = [Item("Clip A", comps[0]), Item("Clip B", comps[1]), Item("Plain", None)]
        self._fusion = Fusion(comps)
        for c in comps:
            c._fusion = self._fusion
            c.SetActive = lambda c=c: setattr(self._fusion, "CurrentComp", c)
    def Fusion(self): return self._fusion
    def GetVersionString(self): return "21.2.0.6"
    def GetProductName(self): return "DaVinci Resolve Studio"
    def GetProjectManager(self): return self
    def GetCurrentProject(self): return self
    def GetCurrentTimeline(self): return self
    def GetName(self): return "Timeline 1"
    def GetSetting(self, name): return "24" if name == "timelineFrameRate" else ""
    def GetTrackCount(self, kind): return 1
    def GetItemListInTrack(self, kind, track): return self._items


class Fusion(Native):
    def __init__(self, comps):
        self.CurrentComp = comps[0]
        self._loose = Comp("0x0000000000000C03")
    def GetCurrentComp(self): return self.CurrentComp
    def GetCompList(self): return {1: self._loose}


if __name__ == "__main__":
    from core import fusion_host, resolve_connection
    resolve_connection.get_resolve = lambda path="", uuid="": FakeResolve()
    fusion_host.main()
