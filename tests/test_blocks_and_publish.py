"""图块属性与出图设置测试 —— 用假 COM 对象，不需要 CAD。"""

from __future__ import annotations

import pytest

from cad_mcp_odd import blocks as blocks_mod
from cad_mcp_odd import publish as publish_mod
from cad_mcp_odd.config import CadConfig
from cad_mcp_odd.controller import CadController
from cad_mcp_odd.errors import CadError, ErrorCode


class FakeAttr:
    def __init__(self, tag: str, value: str = ""):
        self.TagString = tag
        self.TextString = value


class FakeBlockRef:
    def __init__(self, name: str, attrs: list[FakeAttr] | None = None):
        self.Name = name
        self._attrs = attrs
        self.HasAttributes = bool(attrs)
        self.Handle = "B1"

    def GetAttributes(self):
        if self._attrs is None:
            raise RuntimeError("该块参照没有属性")
        return tuple(self._attrs)


class FakeDoc:
    def __init__(self, variables=None):
        self.Name = "Drawing1.dwg"
        self._vars = dict(variables or {})
        self.readonly_vars: set[str] = set()

    def GetVariable(self, name):
        if name not in self._vars:
            raise RuntimeError(f"未知系统变量 {name}")
        return self._vars[name]

    def SetVariable(self, name, value):
        if name in self.readonly_vars:
            raise RuntimeError(f"{name} 只读")
        self._vars[name] = value


def _ctrl(doc=None) -> CadController:
    ctrl = CadController(CadConfig(retry_base_delay=0, retry_max_attempts=2))
    ctrl.app = object()
    ctrl.doc = doc or FakeDoc()
    ctrl.bind_thread()
    return ctrl


# ------------------------------------------------------------------ 块属性
def test_attributes_are_written_case_insensitively():
    """标题栏字段名大小写千变万化，标签匹配不该因大小写失败。"""
    ref = FakeBlockRef("标题栏", [FakeAttr("图号"), FakeAttr("SCALE"), FakeAttr("Designer")])
    ctrl = _ctrl()

    written = blocks_mod._write_attributes(ctrl, ref, {"图号": "A-01", "scale": "1:100", "DESIGNER": "张三"})

    assert written == {"图号": "A-01", "scale": "1:100", "DESIGNER": "张三"}
    assert [a.TextString for a in ref._attrs] == ["A-01", "1:100", "张三"]


def test_unknown_attribute_tag_is_reported_with_alternatives():
    """写错标签必须报错并列出可用标签——静默丢弃会让标题栏莫名其妙是空的。"""
    ref = FakeBlockRef("标题栏", [FakeAttr("图号"), FakeAttr("比例")])
    ctrl = _ctrl()

    with pytest.raises(CadError) as exc:
        blocks_mod._write_attributes(ctrl, ref, {"图号": "A-01", "日期": "2026-08-01"})

    err = exc.value
    assert err.code is ErrorCode.INVALID_ARGS
    assert "日期" in err.message
    assert err.details["available_tags"] == ["图号", "比例"]


def test_writing_to_a_block_without_attributes_is_explicit():
    ctrl = _ctrl()
    with pytest.raises(CadError) as exc:
        blocks_mod._write_attributes(ctrl, FakeBlockRef("普通块", None), {"图号": "A"})
    assert "没有任何属性" in exc.value.message


def test_reading_attributes_of_a_plain_block_returns_empty():
    """无属性块读属性不该炸——它只是没有属性而已。"""
    ctrl = _ctrl()
    assert blocks_mod._read_attributes(ctrl, FakeBlockRef("普通块", None)) == {}


def test_read_attributes_maps_tag_to_value():
    ref = FakeBlockRef("标题栏", [FakeAttr("图号", "A-01"), FakeAttr("比例", "1:100")])
    assert blocks_mod._read_attributes(_ctrl(), ref) == {"图号": "A-01", "比例": "1:100"}


# ------------------------------------------------------------------ 图纸设置
def test_drawing_settings_are_read_with_friendly_names():
    doc = FakeDoc({"INSUNITS": 4, "LUNITS": 2, "DIMSCALE": 100.0, "LTSCALE": 1.0})
    settings = publish_mod.get_drawing_settings(_ctrl(doc))

    assert settings["insunits"] == 4
    assert settings["insunits_name"] == "毫米"
    assert settings["length_format_name"] == "小数"
    assert settings["dim_scale"] == 100.0


def test_missing_system_variables_are_skipped_not_fatal():
    """不同 CAD 版本/行业插件支持的系统变量不同，缺几个不该让概览失败。"""
    settings = publish_mod.get_drawing_settings(_ctrl(FakeDoc({"INSUNITS": 4})))
    assert settings["insunits"] == 4
    assert "dim_scale" not in settings


def test_settings_are_written_with_the_right_types():
    doc = FakeDoc({"INSUNITS": 1, "DIMSCALE": 1.0})
    result = publish_mod.set_drawing_settings(_ctrl(doc), insunits=4, dim_scale=50)

    assert result["applied"] == {"insunits": 4, "dim_scale": 50.0}
    assert doc._vars["INSUNITS"] == 4
    assert isinstance(doc._vars["DIMSCALE"], float)


def test_readonly_variable_failure_is_reported():
    doc = FakeDoc({"INSUNITS": 1, "DIMSCALE": 1.0})
    doc.readonly_vars.add("DIMSCALE")

    with pytest.raises(CadError) as exc:
        publish_mod.set_drawing_settings(_ctrl(doc), insunits=4, dim_scale=50)

    assert exc.value.details["applied"] == {"insunits": 4}
    assert exc.value.details["failed"] == ["dim_scale"]


def test_unknown_setting_key_is_rejected():
    with pytest.raises(CadError) as exc:
        publish_mod.set_drawing_settings(_ctrl(), 图纸比例=100)
    assert exc.value.code is ErrorCode.INVALID_ARGS


def test_empty_settings_call_is_rejected():
    with pytest.raises(CadError):
        publish_mod.set_drawing_settings(_ctrl())


# ------------------------------------------------------------------ 打印参数
def test_plot_area_names_map_to_autocad_constants():
    assert publish_mod._PLOT_AREAS["extents"] == publish_mod.PLOT_EXTENTS
    assert publish_mod._PLOT_AREAS["layout"] == publish_mod.PLOT_LAYOUT


def test_pdf_devices_are_discovered_not_hardcoded():
    """回归：打印设备名因安装而异，不能硬编码。实测一台装了 T20天正 的机器上
    根本没有 'DWG To PDF.pc3'，只有 '输出PDF.pc3' / 'Microsoft Print to PDF' /
    '导出为WPS PDF'——照着硬编码名字试必然失败。"""
    devices = [
        "无",
        "导出为WPS PDF",
        "Microsoft XPS Document Writer",
        "Microsoft Print to PDF",
        "输出DWF.pc3",
        "输出PDF.pc3",
        "输出PNG.pc3",
    ]
    ranked = publish_mod._rank_pdf_devices(devices)

    # .pc3 的 PDF 配置最可靠，排第一；系统打印机可能弹保存框，排后面
    assert ranked[0] == "输出PDF.pc3"
    assert set(ranked) == {"输出PDF.pc3", "导出为WPS PDF", "Microsoft Print to PDF"}
    assert "输出PNG.pc3" not in ranked and "无" not in ranked


def test_known_configs_win_when_present():
    devices = ["输出PDF.pc3", "DWG To PDF.pc3", "Microsoft Print to PDF"]
    assert publish_mod._rank_pdf_devices(devices)[0] == "DWG To PDF.pc3"


def test_no_pdf_device_yields_empty_ranking():
    assert publish_mod._rank_pdf_devices(["无", "Fax", "输出PLT.pc3"]) == []


def test_invalid_attribute_batch_writes_nothing():
    ref = FakeBlockRef("Title", [FakeAttr("NO", "keep")])
    for attrs in ({"NO": "new", "DATE": "2026"}, {"NO": "new", "no": "again"}):
        with pytest.raises(CadError):
            blocks_mod._write_attributes(_ctrl(), ref, attrs)
        assert ref._attrs[0].TextString == "keep"


@pytest.mark.parametrize("parts", [None, (), (None,), ("A", None), ("A", "A")])
def test_incomplete_explode_keeps_original(monkeypatch, parts):
    from types import SimpleNamespace
    from unittest.mock import Mock

    ctrl = _ctrl()
    ref = SimpleNamespace(
        ObjectName="AcDbBlockReference",
        Handle="B",
        Delete=Mock(),
        Explode=lambda: (
            None if parts is None else tuple(SimpleNamespace(Handle=h) if h else None for h in parts)
        ),
    )
    monkeypatch.setattr(ctrl, "resolve", lambda handle: ref)
    with pytest.raises(CadError) as exc:
        blocks_mod.explode_block(ctrl, "B")
    assert exc.value.details["outcome_unknown"]
    ref.Delete.assert_not_called()


@pytest.mark.parametrize("failure", ["insert", "move", "copy_count", "delete", "duplicate"])
def test_block_replacement_keeps_sources_until_copy_and_insert_succeed(monkeypatch, failure):
    from types import SimpleNamespace
    from unittest.mock import Mock

    sequence = []
    block = SimpleNamespace(Count=0 if failure == "copy_count" else 1)

    def move(*args):
        sequence.append("move")
        if failure == "move":
            raise RuntimeError("move failed")

    block.Item = lambda n: SimpleNamespace(Move=move)

    def delete():
        sequence.append("delete")
        if failure == "delete":
            raise RuntimeError("delete failed")

    def insert(*args):
        sequence.append("insert")
        if failure == "insert":
            raise RuntimeError("insert failed")
        return SimpleNamespace(Handle="B")

    blocks = SimpleNamespace(Item=Mock(side_effect=KeyError), Add=Mock(return_value=block), Count=0)
    doc = SimpleNamespace(Blocks=blocks, CopyObjects=Mock(), ModelSpace=SimpleNamespace(InsertBlock=insert))
    ctrl = _ctrl(doc)
    monkeypatch.setattr(ctrl, "_point", tuple)
    monkeypatch.setattr(ctrl, "_variant", tuple)
    monkeypatch.setattr(blocks_mod, "_object_array", tuple)
    monkeypatch.setattr(ctrl, "resolve", lambda h: SimpleNamespace(Handle=h, Delete=delete))
    with pytest.raises(CadError) as exc:
        blocks_mod.create_block(ctrl, "B1", [10, 5], ["A", "a"] if failure == "duplicate" else ["A"])
    if failure == "delete":
        assert sequence == ["move", "insert", "delete"]
        assert exc.value.details["replacement_handle"] == "B"
    else:
        assert "delete" not in sequence
    if failure == "duplicate":
        blocks.Add.assert_not_called()


def test_insert_op_honors_all_requested_appearance_properties(monkeypatch):
    from types import SimpleNamespace

    from cad_mcp_odd.ops import InsertBlockOp

    ref = SimpleNamespace(Handle="B")
    doc = SimpleNamespace(ModelSpace=SimpleNamespace(InsertBlock=lambda *args: ref))
    ctrl = _ctrl(doc)
    monkeypatch.setattr(ctrl, "_point", tuple)
    monkeypatch.setattr(ctrl, "ensure_layer", lambda name: None)
    op = InsertBlockOp(name="demo", position=[0, 0], layer="Target", color="红色", lineweight=30)
    assert op.execute(ctrl) == "B"
    assert (ref.Layer, ref.Color, ref.Lineweight) == ("Target", 1, 30)


@pytest.mark.parametrize("bad", [{"typo": 2}, {"length_format": 4.9}, {"text_size": float("nan")}])
def test_settings_reject_the_entire_invalid_patch_before_writing(bad):
    doc = FakeDoc({"INSUNITS": 1, "LUNITS": 2, "TEXTSIZE": 3})
    original = doc._vars.copy()
    with pytest.raises(CadError):
        publish_mod.set_drawing_settings(_ctrl(doc), insunits=4, **bad)
    assert doc._vars == original


class PlotLayout:
    Name = "Model"
    ModelType = True
    ConfigName = "old.pc3"
    CanonicalMediaName = "old paper"
    StandardScale = 4
    UseStandardScale = False
    CenterPlot = False
    PlotType = 0
    PlotRotation = 0
    fields = (
        "ConfigName",
        "CanonicalMediaName",
        "StandardScale",
        "UseStandardScale",
        "CenterPlot",
        "PlotType",
        "PlotRotation",
    )

    def __init__(self):
        self.deleted = False

    def CopyFrom(self, source):
        for name in self.fields:
            setattr(self, name, getattr(source, name))

    def Delete(self):
        self.deleted = True

    def RefreshPlotDeviceInfo(self):
        pass

    def GetPlotDeviceNames(self):
        return ["old.pc3", "DWG To PDF.pc3"]

    def GetCanonicalMediaNames(self):
        return [self.ConfigName + "-paper"]


class PlotDoc(FakeDoc):
    def __init__(self, effect="ok"):
        from types import SimpleNamespace

        super().__init__({"BACKGROUNDPLOT": 2})
        self.ActiveLayout = PlotLayout()
        self.temp = []
        self.paths = []
        self.PlotConfigurations = SimpleNamespace(Add=self._new)
        self.Plot = self
        self.effect = effect

    def _new(self, *args):
        self.temp.append(PlotLayout())
        return self.temp[-1]

    def PlotToFile(self, path, *args):
        from pathlib import Path

        self.paths.append(path)
        assert self.GetVariable("BACKGROUNDPLOT") == 0
        assert self.ActiveLayout.ConfigName == "DWG To PDF.pc3"
        if self.effect == "throw":
            raise RuntimeError("plot failed")
        if self.effect != "stale":
            Path(path).write_bytes(b"junk" if self.effect == "invalid" else b"%PDF-1.7\nnew page\n%%EOF\n")
        return self.effect != "false"


@pytest.mark.parametrize("effect", ["ok", "throw", "false", "stale", "invalid"])
def test_plot_validates_new_output_and_restores_cad_even_on_failure(tmp_path, effect):
    doc = PlotDoc(effect)
    layout = doc.ActiveLayout
    before = {key: getattr(layout, key) for key in layout.fields}
    path = tmp_path / "existing.pdf"
    path.write_bytes(b"keep")
    if effect == "ok":
        info = publish_mod.plot_to_pdf(_ctrl(doc), str(path), paper_size="A3", overwrite=True)
        assert info["path"] == str(path) and b"new page" in path.read_bytes()
    else:
        with pytest.raises(CadError):
            publish_mod.plot_to_pdf(_ctrl(doc), str(path), paper_size="A3", overwrite=True)
        assert path.read_bytes() == b"keep"
    assert len(doc.paths) == 1 and doc.paths[0] != str(path)
    assert doc.ActiveLayout is layout and all(getattr(layout, key) == val for key, val in before.items())
    assert doc.GetVariable("BACKGROUNDPLOT") == 2
    assert all(c.deleted for c in doc.temp)


def test_paper_sizes_for_another_device_does_not_change_the_active_layout():
    doc = PlotDoc()
    result = publish_mod.list_paper_sizes(_ctrl(doc), "DWG To PDF.pc3")
    assert result["sizes"] == ["DWG To PDF.pc3-paper"]
    assert doc.ActiveLayout.ConfigName == "old.pc3"
    assert all(c.deleted for c in doc.temp)


def test_attribute_read_failure_does_not_turn_into_no_attributes():
    ref = FakeBlockRef("Test", [FakeAttr("A")])
    ref.GetAttributes = lambda: (_ for _ in ()).throw(RuntimeError("no access"))
    with pytest.raises(CadError) as err:
        blocks_mod._read_attributes(_ctrl(), ref)
    assert err.value.code is ErrorCode.COM_ERROR


def test_ignored_titleblock_setter_is_not_reported_as_a_success():
    class Ignored:
        TagString = "A"

        @property
        def TextString(self):
            return "old"

        @TextString.setter
        def TextString(self, text):
            pass

    ref = FakeBlockRef("title", [Ignored()])
    with pytest.raises(CadError) as err:
        blocks_mod._write_attributes(_ctrl(), ref, {"A": "new"})
    assert err.value.details["outcome_unknown"]
    assert err.value.details["written_tags"] == []


def test_ignored_setting_stops_the_patch_with_the_verified_subset():
    doc = FakeDoc({"INSUNITS": 1, "DIMSCALE": 1.0, "LTSCALE": 1.0})

    def set_variable(name, value):
        if name != "DIMSCALE":
            doc._vars[name] = value

    doc.SetVariable = set_variable
    with pytest.raises(CadError) as error:
        publish_mod.set_drawing_settings(_ctrl(doc), insunits=4, dim_scale=50, linetype_scale=99)
    assert error.value.details["applied"] == {"insunits": 4}
    assert error.value.details["actual"] == 1.0
    assert doc._vars["LTSCALE"] == 1.0


@pytest.mark.parametrize("failure", ["ignored_restore", "ignored_background", "timeout", "media"])
def test_incomplete_or_late_print_must_not_replace_approved_pdf(tmp_path, failure):
    from cad_mcp_odd.errors import ErrorCode

    doc = PlotDoc()
    ctrl = _ctrl(doc)
    if failure == "ignored_restore":
        doc.ActiveLayout.CopyFrom = lambda source: None
    if failure == "ignored_background":
        doc.SetVariable = lambda name, value: doc._vars.update({name: 0})
    if failure == "media":

        class FixedMedia(PlotLayout):
            def __setattr__(self, key, value):
                if key != "CanonicalMediaName":
                    super().__setattr__(key, value)

        doc.ActiveLayout = FixedMedia()

    def before_write():
        if failure == "timeout" and doc.paths:
            raise CadError(ErrorCode.TIMEOUT, "打印已超时")

    target = tmp_path / "approved.pdf"
    target.write_bytes(b"old")
    with pytest.raises(CadError):
        ctrl.guarded_job(
            lambda: publish_mod.plot_to_pdf(ctrl, str(target), overwrite=True, paper_size="A3"), before_write
        )
    assert target.read_bytes() == b"old"
    assert (not doc.paths) if failure == "media" else len(doc.paths) == 1
    if failure not in {"ignored_restore", "ignored_background"}:
        assert doc.GetVariable("BACKGROUNDPLOT") == 2
        assert doc.ActiveLayout.ConfigName == "old.pc3"


@pytest.mark.parametrize("field", ["Color", "Lineweight", "Closed", "StyleName"])
def test_explicit_properties_must_be_observed_before_success(field):
    from unittest.mock import Mock

    class Ignored:
        Handle = "CA"
        Delete = Mock()
        Color = 256
        Lineweight = -1
        Closed = False
        StyleName = "Standard"

        def __setattr__(self, key, value):
            pass

    entity = Ignored()
    ctrl = _ctrl()
    props = {
        "Color": {"color": "red"},
        "Lineweight": {"lineweight": 30},
        "Closed": {"attributes": {"Closed": True}},
        "StyleName": {"attributes": {"StyleName": "Local"}},
    }
    with pytest.raises(CadError):
        ctrl._finish(entity, "object", **props[field])
    entity.Delete.assert_called_once()
    assert not ctrl.tracked()


@pytest.mark.parametrize("kind", ["Layers", "Blocks", "Layouts", "Attributes"])
def test_missing_collection_items_do_not_become_a_successful_empty_inventory(kind):
    from types import SimpleNamespace

    def missing(index):
        raise RuntimeError("bad index")

    items = SimpleNamespace(Count=1, Item=missing)
    doc = SimpleNamespace(
        Layers=items, Blocks=items, Layouts=items, ActiveLayout=SimpleNamespace(Name="Model")
    )
    ctrl = _ctrl(doc)
    with pytest.raises(CadError):
        {
            "Layers": ctrl.list_layers,
            "Blocks": lambda: blocks_mod.list_blocks(ctrl),
            "Layouts": lambda: publish_mod.list_layouts(ctrl),
            "Attributes": lambda: blocks_mod._definition_attribute_tags(ctrl, items),
        }[kind]()


def test_duplicate_attribute_definition_stops_before_creating_a_new_tag_or_style(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    existing = SimpleNamespace(ObjectName="AcDbAttributeDefinition", TagString="ID")
    block = SimpleNamespace(Count=1, Item=lambda i: existing, AddAttribute=Mock())
    ctrl = _ctrl(SimpleNamespace(Blocks=SimpleNamespace(Item=lambda name: block)))
    monkeypatch.setattr(ctrl, "_point", tuple)
    with pytest.raises(CadError) as err:
        blocks_mod.add_attribute_definition(ctrl, "Title", "id", [0, 0])
    assert err.value.code == ErrorCode.INVALID_ARGS
    block.AddAttribute.assert_not_called()
