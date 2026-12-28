"""MCP 调用入口到真实 STA 调度的离线集成测试。只在 COM 边界使用替身。"""

import json
import math
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from cad_mcp_odd import AppConfig, controller
from cad_mcp_odd.server import _dispatch
from cad_mcp_odd.service import CadService
from cad_mcp_odd.tools import build_registry


class Items(list):
    @property
    def Count(self):
        return len(self)

    def Item(self, key):
        if isinstance(key, int):
            return self[key]
        return next(x for x in self if x.Name.casefold() == key.casefold())

    def Add(self, name):
        item = SimpleNamespace(Name=name)
        self.append(item)
        return item


class Entity:
    def __init__(self, model, kind, args):
        self.model, self.args = model, args
        self.Handle = f"{model.next_id:X}"
        self.ObjectName = kind
        self.Layer = "0"
        self.Color, self.Lineweight = 256, -1
        if kind == "AcDbLine":
            self.StartPoint, self.EndPoint = args

    def AppendOuterLoop(self, loop):
        self.loop = loop

    def Evaluate(self):
        assert self.loop

    def Move(self, start, end):
        self.motion = start, end

    def Rotate(self, base, angle):
        self.rotation = angle

    def ScaleEntity(self, base, factor):
        self.factor = factor

    def Copy(self):
        return self.model.make(self.ObjectName, self.args)

    def Mirror(self, p1, p2):
        return self.Copy()

    def Offset(self, dist):
        return self.Copy(), self.Copy()

    def Delete(self):
        self.model.remove(self)


class Model(Items):
    next_id = 16
    calls = {
        "AddLine": ("AcDbLine", 2),
        "AddCircle": ("AcDbCircle", 2),
        "AddArc": ("AcDbArc", 4),
        "AddLightWeightPolyline": ("AcDbPolyline", 1),
        "Add3DPoly": ("AcDb3dPolyline", 1),
        "AddText": ("AcDbText", 3),
        "AddHatch": ("AcDbHatch", 3),
        "InsertBlock": ("AcDbBlockReference", 6),
        "AddDimAligned": ("AcDbAlignedDimension", 3),
        "AddDimRotated": ("AcDbRotatedDimension", 4),
        "AddDimRadial": ("AcDbRadialDimension", 3),
        "AddDimDiametric": ("AcDbDiametricDimension", 3),
        "AddDimAngular": ("AcDb2LineAngularDimension", 4),
    }

    def make(self, kind, args):
        entity = Entity(self, kind, args)
        self.append(entity)
        self.next_id += 1
        return entity

    def __getattr__(self, name):
        if name not in self.calls:
            raise AttributeError(name)
        kind, count = self.calls[name]

        def add(*args):
            assert len(args) == count
            return self.make(kind, args)

        return add


class Drawing:
    Name = "测试.dwg"
    FullName = ""
    Saved = False
    ReadOnly = False

    def __init__(self):
        self._oleobj_ = SimpleNamespace(QueryInterface=lambda iid: id(self))
        self.Layers = Items()
        self.ActiveLayer = self.Layers.Add("0")
        self.TextStyles = Items([SimpleNamespace(Name="CAD_MCP_ODD_CN")])
        self.ModelSpace = Model()
        self.vars = {"UNDOCTL": 1, "CMDACTIVE": 0, "CMDNAMES": "", "INSUNITS": 0}
        self.events = []

    def GetVariable(self, name):
        return self.vars[name]

    def SetVariable(self, name, val):
        self.vars[name] = val

    def HandleToObject(self, handle):
        return next(x for x in self.ModelSpace if x.Handle == handle.upper())

    def StartUndoMark(self):
        self.events.append("start")
        self.vars["UNDOCTL"] = 9

    def EndUndoMark(self):
        self.events.append("end")
        self.vars["UNDOCTL"] = 1

    def Regen(self, mode):
        self.events.append("regen")

    def SaveAs(self, path):
        Path(path).write_bytes(b"dummy")
        self.Name, self.FullName, self.Saved = Path(path).name, path, True


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    doc = Drawing()
    app = SimpleNamespace(
        ActiveDocument=doc, Documents=Items([doc]), ZoomExtents=lambda: doc.events.append("zoom")
    )
    thread_ids = set()

    def record(*args):
        thread_ids.add(threading.get_ident())
        return app

    client = SimpleNamespace(GetActiveObject=record, VARIANT=lambda kind, value: tuple(value))
    monkeypatch.setattr(controller, "win32com", SimpleNamespace(client=client))
    monkeypatch.setattr(
        controller,
        "pythoncom",
        SimpleNamespace(
            IID_IUnknown=1,
            VT_ARRAY=8192,
            VT_R8=5,
            VT_DISPATCH=9,
        ),
    )
    monkeypatch.setattr(controller, "discover_progids", lambda base: [base])
    monkeypatch.setattr("cad_mcp_odd.capture.window_target", lambda ctrl: (100, 200) if record() else None)
    service = CadService(AppConfig(output={"directory": tmp_path}, cad={"retry_base_delay": 0}))
    tools = build_registry()

    async def call(tool, *, error=False, **kwargs):
        result = await _dispatch(tools[tool], service, kwargs)
        body = json.loads(result.content[-1].text)
        assert result.is_error == error, body
        return body

    call.service = service
    try:
        yield call, doc, app
    finally:
        service.close()
        assert len(thread_ids) == 1 and threading.get_ident() not in thread_ids
        assert service.controller.doc is None


async def test_all_batch_operations_via_dispatch_and_worker(workflow):
    call, doc, _ = workflow
    binding = (await call("cad_connect", launch_if_absent=False))["binding"]
    a, b, c = [0, 0], [10, 0], [0, 10]
    line = await call("draw_line", start=a, end=b, expected_binding=binding)
    handle = line["handle"]
    assert handle == "10"
    await call("set_current_layer", name="校对")
    ops = [
        dict(op="line", start=a, end=c, layer="校对", color="红色", lineweight=25),
        dict(op="circle", center=a, radius=3),
        dict(op="arc", center=b, radius=5, start_angle=30, end_angle=120),
        dict(op="polyline", points=[a, b, [0, 10, 3]]),
        dict(op="rectangle", corner1=a, corner2=[10, 10]),
        dict(op="text", text="主机", position=b, rotation=90),
        dict(op="hatch", points=[a, b, c]),
        dict(op="insert_block", name="风阀", position=a, rotation=90),
        dict(op="dim_aligned", point1=a, point2=b, text_position=c),
        dict(op="dim_rotated", point1=a, point2=b, dim_line_point=c, rotation=30),
        dict(op="dim_radial", center=a, chord_point=b),
        dict(op="dim_diametric", chord_point=a, far_chord_point=b),
        dict(op="dim_angular", vertex=a, point1=b, point2=c, text_position=[7, 7]),
        dict(op="move", handle=handle, displacement=b),
        dict(op="rotate", handle=handle, base_point=a, angle=90),
        dict(op="scale", handle=handle, base_point=a, factor=2),
        dict(op="copy", handle=handle, displacement=c),
        dict(op="mirror", handle=handle, point1=a, point2=b),
        dict(op="offset", handle=handle, distance=1),
        dict(op="erase", handle=handle),
    ]
    source = doc.ModelSpace[0]
    result = await call("cad_batch", ops=ops, zoom_extents=True, expected_binding=binding)
    assert result["succeeded"] == 20 and len(result["handles"]) == 21
    assert doc.events == ["start", "end", "regen"] * 2 + ["zoom"]
    assert source not in doc.ModelSpace
    assert source.rotation == pytest.approx(math.pi / 2) and source.factor == 2
    assert source.motion == ((0, 0, 0), (10, 0, 0))
    assert doc.ModelSpace[2].args[-1] == pytest.approx(math.radians(120))
    assert doc.ModelSpace[3].args[0][-1] == 3
    assert doc.ModelSpace[4].Closed and doc.ModelSpace[5].StyleName == "CAD_MCP_ODD_CN"
    assert doc.ModelSpace[7].loop[0] is doc.ModelSpace[6]
    assert doc.ModelSpace[8].args[-1] == pytest.approx(math.pi / 2)
    summary = await call("drawing_summary")
    assert summary["entity_count"] == 18 and summary["scan_complete"]
    page = await call("query_entities", layer="校对", cursor=0, types=["line"])
    assert page["returned"] == 1 and page["entities"][0]["handle"] == "11"
    detail = await call("get_entity", handle="11")
    assert detail["layer"] == "校对" and detail["color"] == 1
    assert (await call("get_entity", handle=handle, error=True))["error"]["code"] == "ENTITY_NOT_FOUND"


async def test_file_binding_after_save_and_manual_switch(workflow, tmp_path):
    call, doc, app = workflow
    first = await call("list_documents")
    original = first["binding"]
    assert len(first["documents"]) == 1
    await call("drawing_settings", values={"insunits": 4})
    assert (await call("drawing_settings"))["insunits"] == 4
    saved = await call("save_drawing", file_path="预览.dwg", expected_binding=original)
    assert saved["binding"]["path"] == str(tmp_path / "预览.dwg")
    assert saved["binding"]["document_id"] == original["document_id"]
    await call("draw_circle", center=[0, 0], radius=1, expected_binding=original, error=True)
    app.ActiveDocument = other = Drawing()
    await call("draw_circle", center=[1, 2], radius=1, expected_binding=saved["binding"], error=True)
    assert not doc.ModelSpace and not other.ModelSpace
    current = (await call("cad_status"))["current_target"]
    await call(
        "cad_bind_session", **{key: current[key] for key in ("process_id", "session_id", "document_id")}
    )
    await call("draw_circle", center=[1, 2], radius=1, expected_binding=current)
    assert not doc.ModelSpace and other.ModelSpace.Count == 1


async def test_foreign_language_text_does_not_create_or_inherit_the_chinese_override(workflow):
    call, doc, _ = workflow
    await call("draw_text", position=[1, 2], text="房间")
    await call("draw_text", position=[1, 3], text="Electrical Room")
    assert doc.ModelSpace[0].StyleName == "CAD_MCP_ODD_CN"
    assert not hasattr(doc.ModelSpace[1], "StyleName")


@pytest.mark.parametrize(
    "mode, text, needs_override",
    [("drawing", "配电室", False), ("always", "Entrance", True), ("auto", "Кухня", False)],
)
async def test_text_style_policy_is_explicit_per_label(workflow, mode, text, needs_override):
    call, doc, _ = workflow
    doc.TextStyles.Add("LocalLabel")
    service = call.service
    service.config.cad.text_style.name = "LocalLabel"
    service.config.cad.text_style.mode = mode
    await call("draw_text", position=[0, 0], text=text)
    assert getattr(doc.ModelSpace[0], "StyleName", None) == ("LocalLabel" if needs_override else None)


async def test_fire_alone_draws_in_the_selected_coordinate_units(workflow):
    call, doc, _ = workflow
    service = call.service
    service.config.modules = ("fire",)
    spec = build_registry(service.config.modules)["suggest_fire_device_layout"]
    args = {
        "devices": ["smoke"],
        "units": "ft",
        "draw": True,
        "rooms": [{"name": "Office", "polygon": [[0, 0], [12, 0], [12, 10], [0, 10]]}],
    }
    result = await _dispatch(spec, service, args)
    body = json.loads(result.content[0].text)
    assert not result.is_error, body
    assert body["units"] == "ft" and body["drawn_total"] == 1
    center, radius = doc.ModelSpace[0].args
    assert center == pytest.approx((6, 5, 0))
    assert radius == pytest.approx(150 / 304.8)
    assert doc.ModelSpace[0].Layer == "AI-消防-候选-烟感"
    assert body["binding"]["document"] == doc.Name


async def test_custom_rules_have_a_dedicated_portable_candidate_layer(workflow, tmp_path):
    call, doc, _ = workflow
    service = call.service
    service.config.modules = ("fire",)
    file = tmp_path / "region.json"
    file.write_text(
        json.dumps({"devices": {"probe": {"label": "Detector", "protect_radius": 3000, "color": "red"}}}),
        encoding="utf-8",
    )
    spec = build_registry(service.config.modules)["suggest_fire_device_layout"]
    args = {
        "devices": ["probe"],
        "units": "m",
        "draw": True,
        "rules_path": str(file),
        "rooms": [{"polygon": [[0, 0], [5, 0], [5, 4], [0, 4]]}],
    }
    result = await _dispatch(spec, service, args)
    body = json.loads(result.content[0].text)
    assert not result.is_error, body
    assert body["candidate_layer_prefix"] == "AI-Fire-Candidate-"
    assert doc.ModelSpace[0].Layer == body["candidate_layer_prefix"] + "Detector"
