"""控制器逻辑测试 —— 用假 COM 对象，不需要 CAD。"""

from __future__ import annotations

import pytest

from cad_mcp_odd.config import CadConfig
from cad_mcp_odd.controller import CadController, _as3d
from cad_mcp_odd.errors import CadError, ErrorCode


class FakeComError(Exception):
    """模拟 pywin32 的 com_error。"""

    def __init__(self, hresult: int):
        super().__init__(hresult, "COM 错误", None, None)
        self.hresult = hresult


#: RPC_E_CALL_REJECTED —— CAD 正忙时最常见的返回
BUSY = -2147418111


class FakeDocs:
    """Documents 集合：Count 会按脚本抛错，Add 记录是否被调用过。"""

    def __init__(self, count: int = 1, count_errors: int = 0):
        self._count = count
        self._count_errors = count_errors
        self.add_called = 0

    @property
    def Count(self):
        if self._count_errors > 0:
            self._count_errors -= 1
            raise FakeComError(BUSY)
        return self._count

    def Add(self):
        self.add_called += 1
        return FakeDoc("NewDrawing.dwg")


class FakeOleObj:
    """模拟 pywin32 的 _oleobj_：QueryInterface 返回一个按对象唯一的身份标记。"""

    def __init__(self, identity):
        self._identity = identity

    def QueryInterface(self, iid):
        return self._identity


class FakeDoc:
    def __init__(self, name: str = "Drawing1.dwg", identity=None, full_name: str = ""):
        self.Name = name
        self.FullName = full_name
        # 身份默认按对象自身取，保证两个同名文档身份不同
        self._oleobj_ = FakeOleObj(identity if identity is not None else id(self))


class FakeApp:
    def __init__(self, docs: FakeDocs, active: FakeDoc | None = None):
        self.Documents = docs
        self._active = active or FakeDoc()

    @property
    def ActiveDocument(self):
        return self._active


def _controller(app) -> CadController:
    # 重试延迟设为 0，测试不必真的等
    ctrl = CadController(CadConfig(retry_base_delay=0, retry_max_attempts=3))
    ctrl.app = app
    ctrl.bind_thread()
    return ctrl


def test_busy_cad_does_not_silently_create_a_new_drawing():
    """回归：CAD 正忙时读 Count 失败，绝不能被当成"没有文档"而新建图纸。

    吞异常的读取会把 RPC_E_CALL_REJECTED 变成默认值 0，从而在用户的 CAD 里
    凭空多开一张图 —— 瞬态错误不该产生副作用。
    """
    docs = FakeDocs(count=1, count_errors=99)  # 一直忙
    ctrl = _controller(FakeApp(docs))

    with pytest.raises(CadError) as exc:
        ctrl._acquire_document()

    assert exc.value.code is ErrorCode.COM_BUSY
    assert exc.value.retryable is True
    assert docs.add_called == 0, "CAD 只是忙，却被新建了图纸"


def test_transient_busy_is_retried_then_succeeds():
    """瞬态忙碌应当被退避重试消化掉，不该冒泡给调用方。"""
    docs = FakeDocs(count=1, count_errors=2)  # 前两次忙，第三次成功
    ctrl = _controller(FakeApp(docs))

    doc = ctrl._acquire_document()

    assert doc.Name == "Drawing1.dwg"
    assert docs.add_called == 0


def test_new_drawing_created_only_when_truly_empty():
    docs = FakeDocs(count=0)
    ctrl = _controller(FakeApp(docs))

    doc = ctrl._acquire_document()

    assert docs.add_called == 1
    assert doc.Name == "NewDrawing.dwg"


def test_attach_only_never_creates_a_document():
    docs = FakeDocs(count=0)
    ctrl = _controller(FakeApp(docs))
    with pytest.raises(CadError) as exc:
        ctrl._acquire_document(create_if_empty=False)
    assert exc.value.code is ErrorCode.NO_DOCUMENT
    assert docs.add_called == 0


def test_connect_does_not_prepare_text_style(monkeypatch):
    ctrl = _controller(FakeApp(FakeDocs()))
    monkeypatch.setattr(ctrl, "_attach_running", lambda *args: (True, []))
    touched = []
    monkeypatch.setattr(ctrl, "ensure_text_style", lambda: touched.append(True))
    assert ctrl.connect(launch_if_absent=False)["connected"] is True
    assert touched == []


def test_switching_document_invalidates_the_handle_cache():
    """handle 只在单张图内唯一。切了文档还沿用旧缓存，会把 A 图的 handle
    解析成 B 图里的另一个实体——多文档支持带来的新正确性风险。"""
    doc_a, doc_b = FakeDoc("A.dwg"), FakeDoc("B.dwg")
    ctrl = _controller(FakeApp(FakeDocs(), active=doc_a))

    ctrl._bind_document(doc_a)
    ctrl._entities["2A3"] = {"type": "line", "handle": "2A3", "com_obj": object()}
    ctrl._last_handle = "2A3"
    ctrl._text_style_ready = True

    ctrl._bind_document(doc_b)

    assert ctrl._entities == {}, "切换文档后必须清空实体缓存"
    assert ctrl._last_handle is None
    assert ctrl._text_style_ready is False, "文字样式是按文档建的，也要重新确认"


def test_same_name_documents_are_told_apart_by_com_identity():
    """回归：AutoCAD 里真的可能同时存在两个 Name 和 FullName 都相同的文档
    （把一张图 SaveAs 到另一张只读打开的同路径图纸上就会）。按名字判身份会把
    两个都标成"当前文档"，也无法确定该切到哪一个。必须用 COM 对象身份。"""
    path = r"C:\tmp\same.dwg"
    doc_a = FakeDoc("same.dwg", full_name=path)
    doc_b = FakeDoc("same.dwg", full_name=path)
    assert doc_a.Name == doc_b.Name and doc_a.FullName == doc_b.FullName

    ctrl = _controller(FakeApp(FakeDocs(), active=doc_a))
    ctrl._bind_document(doc_a)

    assert ctrl._is_same_document(doc_a) is True
    assert ctrl._is_same_document(doc_b) is False, "同名的另一个文档被误判成了同一个"

    # 切到同名的另一张图，缓存照样必须作废
    ctrl._entities["2A3"] = {"type": "line", "handle": "2A3", "com_obj": object()}
    assert ctrl._bind_document(doc_b) is True
    assert ctrl._entities == {}


def test_missing_identity_never_reuses_a_same_name_binding():
    class NoIdentity:
        Name = "X.dwg"
        FullName = ""

    original = FakeDoc("X.dwg")
    ctrl = _controller(FakeApp(FakeDocs(), active=original))
    ctrl._bind_document(original)
    ctrl._entities["A1"] = {"handle": "A1"}
    ctrl.app._active = NoIdentity()
    with pytest.raises(CadError, match="身份"):
        ctrl.sync_active_document()
    assert ctrl.doc is original
    assert ctrl._document_epoch == 1
    assert "A1" in ctrl._entities
    assert not ctrl._is_same_document(NoIdentity())


def test_rebinding_the_same_document_keeps_the_cache():
    """同一张图反复对齐不该白白丢掉缓存——每次工具调用都会对齐一次。"""
    doc = FakeDoc("A.dwg")
    ctrl = _controller(FakeApp(FakeDocs(), active=doc))
    ctrl._bind_document(doc)
    ctrl._entities["2A3"] = {"type": "line", "handle": "2A3", "com_obj": object()}

    ctrl._bind_document(doc)

    assert "2A3" in ctrl._entities


class BusyNamedDoc:
    """A dispatch wrapper whose identity works while its Name is rejected."""

    def __init__(self, identity):
        self._oleobj_ = FakeOleObj(identity)
        self.name_reads = 0

    @property
    def Name(self):
        self.name_reads += 1
        raise FakeComError(BUSY)


def test_same_identity_rebinding_keeps_original_proxy_without_reading_name():
    original = FakeDoc("A.dwg", identity=42)
    wrapper = BusyNamedDoc(identity=42)
    app = FakeApp(FakeDocs(), active=original)
    ctrl = _controller(app)
    ctrl._bind_document(original)
    epoch = ctrl._document_epoch
    ctrl._entities["A1"] = {"handle": "A1"}
    ctrl._last_handle = "A1"
    ctrl._text_style_ready = True

    app._active = wrapper
    assert ctrl.sync_active_document() is False

    assert wrapper.name_reads == 0
    assert ctrl.doc is original
    assert ctrl._registry_doc == "A.dwg"
    assert ctrl._document_epoch == epoch
    assert ctrl._entities == {"A1": {"handle": "A1"}}
    assert ctrl._last_handle == "A1"
    assert ctrl._text_style_ready is True


def test_failed_new_document_name_read_preserves_complete_old_binding():
    original = FakeDoc("A.dwg", identity=42)
    replacement = BusyNamedDoc(identity=43)
    ctrl = _controller(FakeApp(FakeDocs(), active=original))
    ctrl._bind_document(original)
    epoch = ctrl._document_epoch
    ctrl._entities["A1"] = {"handle": "A1"}
    ctrl._last_handle = "A1"
    ctrl._text_style_ready = True

    with pytest.raises(CadError) as exc:
        ctrl._bind_document(replacement)

    assert exc.value.code == ErrorCode.COM_BUSY
    assert replacement.name_reads == ctrl.config.retry_max_attempts
    assert ctrl.doc is original
    assert ctrl._doc_identity == 42
    assert ctrl._registry_doc == "A.dwg"
    assert ctrl._document_epoch == epoch
    assert ctrl._entities == {"A1": {"handle": "A1"}}
    assert ctrl._last_handle == "A1"
    assert ctrl._text_style_ready is True


def test_successful_new_document_binding_advances_epoch_once():
    original = FakeDoc("A.dwg", identity=42)
    replacement = FakeDoc("B.dwg", identity=43)
    ctrl = _controller(FakeApp(FakeDocs(), active=original))
    ctrl._bind_document(original)
    epoch = ctrl._document_epoch

    assert ctrl._bind_document(replacement) is True
    assert ctrl.doc is replacement
    assert ctrl._doc_identity == 43
    assert ctrl._registry_doc == "B.dwg"
    assert ctrl._document_epoch == epoch + 1
    assert ctrl._bind_document(FakeDoc("B.dwg", identity=43)) is False
    assert ctrl.doc is replacement
    assert ctrl._document_epoch == epoch + 1


def test_sync_reports_whether_the_active_document_changed():
    doc_a, doc_b = FakeDoc("A.dwg"), FakeDoc("B.dwg")
    app = FakeApp(FakeDocs(), active=doc_a)
    ctrl = _controller(app)
    ctrl.doc = doc_a
    ctrl._bind_document(doc_a)

    assert ctrl.sync_active_document() is False  # 没变

    app._active = doc_b
    assert ctrl.sync_active_document() is True  # 用户在界面里切了图
    assert ctrl._registry_doc == "B.dwg"


class SlowMissingAttr:
    """每次访问 missing 都抛 AttributeError，并记录被访问了多少次。"""

    def __init__(self):
        self.hits = 0

    def __getattr__(self, name):
        if name == "missing":
            self.hits += 1
            raise AttributeError(f"Fake.{name}")
        raise AttributeError(name)


def test_optional_property_probe_does_not_retry():
    """回归：可选属性不存在是常态。若按"AttributeError 可重试"处理，
    每探测一个不存在的属性都要退避重试 5 次白等几秒——实测 drawing_summary
    因此多花了十几秒。可选读取必须只试一次。"""
    obj = SlowMissingAttr()
    ctrl = _controller(FakeApp(FakeDocs()))

    assert ctrl._get(obj, "missing", "兜底") == "兜底"
    assert obj.hits == 1, f"可选属性被重试了 {obj.hits} 次"


def test_required_read_still_retries_dispatch_hiccups():
    """必需读取仍要重试——CAD 忙碌时同样会抛 AttributeError。"""
    obj = SlowMissingAttr()
    ctrl = _controller(FakeApp(FakeDocs()))

    with pytest.raises(CadError) as exc:
        ctrl._retry(lambda: obj.missing, label="必需读取")

    assert obj.hits == ctrl.config.retry_max_attempts
    assert exc.value.code is ErrorCode.COM_BUSY


def test_operations_require_a_connection():
    ctrl = CadController(CadConfig())
    with pytest.raises(CadError) as exc:
        ctrl.require_doc()
    assert exc.value.code is ErrorCode.CAD_NOT_RUNNING
    assert "cad_connect" in exc.value.hint


# ------------------------------------------------------------------ 坐标归一化
@pytest.mark.parametrize(
    ("raw", "expected"),
    [([1, 2], (1.0, 2.0, 0.0)), ([1, 2, 3], (1.0, 2.0, 3.0)), ((0, 0), (0.0, 0.0, 0.0))],
)
def test_points_are_normalised_to_3d(raw, expected):
    assert _as3d(raw) == expected


@pytest.mark.parametrize("bad", [[1], [1, 2, 3, 4], []])
def test_malformed_points_rejected(bad):
    with pytest.raises(CadError) as exc:
        _as3d(bad)
    assert exc.value.code is ErrorCode.INVALID_ARGS


@pytest.mark.parametrize("hr", [0x8001011F, 0x800706BE, 0x80010004, 0x80010108])
def test_drawing_rpc_failure_never_replays_a_possible_write(hr, monkeypatch):
    created = []

    class Model:
        def AddLine(self, start, end):
            created.append((start, end))
            raise FakeComError(hr)

    doc = FakeDoc()
    doc.ModelSpace = Model()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    monkeypatch.setattr(ctrl, "_point", tuple)

    with pytest.raises(CadError) as exc:
        ctrl.draw_line([0, 0], [1, 1])

    assert len(created) == 1
    assert exc.value.retryable is False
    assert exc.value.details["outcome_unknown"] is True


def test_missing_document_does_not_renumber_activation_targets():
    from unittest.mock import Mock

    b, c = FakeDoc("B.dwg"), FakeDoc("C.dwg")
    b.Activate, c.Activate = Mock(), Mock()
    docs = FakeDocs(count=3)
    docs.Item = Mock(side_effect=[RuntimeError("item unavailable"), b, c])
    ctrl = _controller(FakeApp(docs))
    with pytest.raises(CadError):
        ctrl.activate_document(index=1)
    b.Activate.assert_not_called()
    c.Activate.assert_not_called()


class UndoDoc(FakeDoc):
    def __init__(self):
        from types import SimpleNamespace

        super().__init__()
        self.ModelSpace = SimpleNamespace(Count=2)
        self.flags = 53
        self.sent = []

    def GetVariable(self, key):
        return {"UNDOCTL": self.flags, "CMDACTIVE": 0, "CMDNAMES": ""}[key]

    def StartUndoMark(self):
        self.flags |= 8

    def EndUndoMark(self):
        self.flags &= ~8

    def SendCommand(self, text):
        self.sent.append(text)


@pytest.mark.parametrize("state", ["empty", "switched", "external_change", "new_group", "original"])
def test_only_just_closed_nonempty_group_is_a_candidate(state):
    doc = UndoDoc()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    ctrl.start_undo_mark()
    if state != "empty":
        doc.ModelSpace.Count += 1
    ctrl.end_undo_mark()
    if state == "switched":
        ctrl.app._active = FakeDoc()
    elif state == "external_change":
        doc.ModelSpace.Count += 1
    elif state == "new_group":
        doc.flags |= 8
    if state == "original":
        assert ctrl.undo_last_group() is None
        assert doc.sent == ["_.U "]
    else:
        assert ctrl.undo_last_group() is False
        assert not doc.sent
    assert ctrl.undo_last_group() is False


@pytest.mark.parametrize("flags", [0, 2, 53 | 8])
def test_disabled_or_foreign_undo_group_fails_before_writing(flags):
    doc = UndoDoc()
    doc.flags = flags
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    with pytest.raises(CadError):
        ctrl.start_undo_mark()
    assert doc.flags == flags
    assert doc.sent == []


def test_rejected_layer_cannot_leave_an_unreported_circle_on_current_layer(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    class Locked:
        Handle = "A1"
        Delete = Mock()

        @property
        def Layer(self):
            return "CURRENT"

    new = Locked()
    doc = FakeDoc()
    doc.ModelSpace = SimpleNamespace(AddCircle=lambda *args: new)
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    monkeypatch.setattr(ctrl, "_point", tuple)
    monkeypatch.setattr(ctrl, "ensure_layer", lambda name: None)
    with pytest.raises(CadError):
        ctrl.draw_circle([0, 0], 2, layer="AI-候选")
    new.Delete.assert_called_once()
    assert not ctrl.tracked()


def test_z_coordinates_are_preserved_in_3d_polylines(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    doc = FakeDoc()
    entity = SimpleNamespace(Handle="3D")
    doc.ModelSpace = SimpleNamespace(Add3DPoly=Mock(return_value=entity), AddPolyline=Mock())
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    monkeypatch.setattr(ctrl, "_variant", tuple)
    assert ctrl.draw_polyline([[1, 2, 3], [4, 5, 6]]) == "3D"
    doc.ModelSpace.Add3DPoly.assert_called_once_with((1, 2, 3, 4, 5, 6))
    doc.ModelSpace.AddPolyline.assert_not_called()


def test_cannot_end_a_group_already_closed_by_cad():
    doc = UndoDoc()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    ctrl.start_undo_mark()
    doc.flags &= ~8
    ended = []
    doc.EndUndoMark = lambda: ended.append(True)
    with pytest.raises(CadError) as err:
        ctrl.end_undo_mark()
    assert err.value.details["outcome_unknown"]
    assert not ended and ctrl.undo_last_group() is False


def test_handle_lookup_never_holds_a_live_com_entity_or_reuses_a_deleted_one():
    from types import SimpleNamespace

    doc = FakeDoc()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    obj = SimpleNamespace(Handle="A1")
    ctrl._register(obj, "line")
    assert "com_obj" not in ctrl._entities["A1"]
    doc.HandleToObject = lambda h: (_ for _ in ()).throw(RuntimeError("deleted"))
    with pytest.raises(CadError) as err:
        ctrl.resolve("A1")
    assert err.value.code is ErrorCode.ENTITY_NOT_FOUND


def test_handle_resolution_preserves_busy_status():
    doc = FakeDoc()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    doc.HandleToObject = lambda h: (_ for _ in ()).throw(FakeComError(BUSY))
    with pytest.raises(CadError) as err:
        ctrl.resolve("A1")
    assert err.value.code is ErrorCode.COM_BUSY


def test_layer_write_must_be_confirmed_even_if_the_setter_returns_success():
    class Entity:
        @property
        def Layer(self):
            return "0"

        @Layer.setter
        def Layer(self, value):
            pass

    ctrl = _controller(FakeApp(FakeDocs()))
    ctrl.ensure_layer = lambda name: None
    with pytest.raises(CadError):
        ctrl._apply_props(Entity(), layer="AI-消防-候选-烟感")


@pytest.mark.parametrize("handles", [["11", "11"], ["11", None], ["11", "10"], []])
def test_offset_does_not_hide_unknown_or_partial_results(handles):
    from types import SimpleNamespace

    ctrl = _controller(FakeApp(FakeDocs()))
    ctrl.resolve = lambda h: SimpleNamespace(Offset=lambda d: [SimpleNamespace(Handle=x) for x in handles])
    with pytest.raises(CadError) as err:
        ctrl.offset_entity("10", 2)
    assert err.value.details["outcome_unknown"]


def test_busy_first_progid_cannot_trigger_fallback_or_cold_start(monkeypatch):
    from types import SimpleNamespace

    from cad_mcp_odd import controller as module

    called = []

    def attach(name):
        called.append(name)
        raise FakeComError(BUSY)

    monkeypatch.setattr(module, "discover_progids", lambda progid: [progid, "different"])
    client = SimpleNamespace(GetActiveObject=attach, Dispatch=lambda name: pytest.fail("unsafe launch"))
    monkeypatch.setattr(module, "win32com", SimpleNamespace(client=client))
    ctrl = _controller(None)
    with pytest.raises(CadError) as err:
        ctrl.connect()
    assert err.value.code is ErrorCode.COM_BUSY and set(called) == {"AutoCAD.Application"}


def test_unavailable_progid_can_try_next_registered_version(monkeypatch):
    from types import SimpleNamespace

    from cad_mcp_odd import controller as module

    instance = FakeApp(FakeDocs())

    def attach(name):
        if name != "available":
            raise FakeComError(0x800401E3)
        return instance

    monkeypatch.setattr(module, "discover_progids", lambda progid: ["absent", "available"])
    monkeypatch.setattr(module, "win32com", SimpleNamespace(client=SimpleNamespace(GetActiveObject=attach)))
    ctrl = _controller(None)
    assert ctrl.connect(launch_if_absent=False)["connected"]
    assert ctrl.app is instance


def test_inserted_text_has_its_own_style_without_changing_user_defaults(monkeypatch):
    from types import SimpleNamespace

    doc = FakeDoc()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)
    original = doc.ActiveTextStyle = object()
    style = SimpleNamespace(Name=ctrl.config.text_style.name)
    doc.TextStyles = SimpleNamespace(Count=1, Item=lambda n: style)
    text = SimpleNamespace(Handle="C1")
    doc.ModelSpace = SimpleNamespace(AddText=lambda *a: text)
    monkeypatch.setattr(ctrl, "_point", tuple)
    ctrl.draw_text([10, 20], "房间")
    assert doc.ActiveTextStyle is original
    assert text.StyleName == style.Name


def test_missing_style_index_must_not_trigger_add_or_create_unstyled_text():
    from types import SimpleNamespace

    doc = FakeDoc()
    ctrl = _controller(FakeApp(FakeDocs(), doc))
    ctrl._bind_document(doc)

    def missing(i):
        raise FakeComError(BUSY)

    doc.TextStyles = SimpleNamespace(
        Count=1, Item=missing, Add=lambda n: pytest.fail("unsafe style creation")
    )
    with pytest.raises(CadError) as err:
        ctrl.ensure_text_style()
    assert err.value.code is ErrorCode.COM_BUSY
