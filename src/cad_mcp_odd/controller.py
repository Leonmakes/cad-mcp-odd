"""CAD ActiveX 访问层。代理对象仅在 STA 线程使用，读取可重试，写入只提交一次。

每份文档都有独立的身份和句柄记录。撤销组只提供操作分组，最终状态须另行核实。
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from .colors import resolve_color, resolve_lineweight
from .config import CadConfig, discover_progids
from .describe import describe
from .errors import (
    CadError,
    ErrorCode,
    classify,
    extract_hresults,
    is_disconnect,
    is_dispatch_hiccup,
    is_retryable,
)
from .outputs import check_output, output_path
from .query import ModelScan

try:  # pragma: no cover - 非 Windows 环境导入失败是预期的
    import pythoncom
    import win32com.client
except ImportError:  # pragma: no cover
    pythoncom = None  # type: ignore[assignment]
    win32com = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

T = TypeVar("T")

Point = tuple[float, float, float]

#: acAllViewports
_REGEN_ALL = 1


def _as3d(pt: Sequence[float]) -> Point:
    if len(pt) == 2:
        return (float(pt[0]), float(pt[1]), 0.0)
    if len(pt) == 3:
        return (float(pt[0]), float(pt[1]), float(pt[2]))
    raise CadError(
        ErrorCode.INVALID_ARGS,
        f"坐标点必须是 2 或 3 个数字，收到 {len(pt)} 个",
        hint="用 [x, y] 或 [x, y, z] 的形式给出坐标。",
    )


class CadController:
    """封装 CAD 的 COM 自动化接口。"""

    def __init__(self, config: CadConfig) -> None:
        self.config = config
        self.app: Any = None
        self.doc: Any = None
        self._entities: dict[str, dict[str, Any]] = {}
        self._last_handle: str | None = None
        self._text_style_ready = False
        self._owner_thread: int | None = None
        self._before_write: Callable[[], None] | None = None
        self._job_start = 0
        self._writes_attempted = 0
        #: 当前文档名，仅用于显示
        self._registry_doc: str | None = None
        #: 当前文档的 COM 身份（IUnknown 指针）。文档名不唯一，不能拿来判身份。
        self._doc_identity: Any = None
        self._document_epoch = 0
        self._undo_start: tuple[int, int] | None = None
        self._undo_candidate: tuple[int, int] | None = None

    # ================================================================ 线程校验
    def bind_thread(self) -> None:
        """记录当前线程为 COM 属主线程。由 ComWorker 首次调用时设置。"""
        self._owner_thread = threading.get_ident()

    def _check_thread(self) -> None:
        if self._owner_thread is None:
            self.bind_thread()
        elif self._owner_thread != threading.get_ident():  # pragma: no cover
            raise CadError(
                ErrorCode.INTERNAL,
                "跨线程访问 COM 对象——违反 STA 套间模型",
                hint="所有 CAD 操作必须经由 ComWorker.call() 提交。",
            )

    # ================================================================ COM 原语
    def _retry(
        self,
        fn: Callable[[], T],
        *,
        label: str = "COM 调用",
        retry_missing_attribute: bool = True,
    ) -> T:
        """仅读取操作可对瞬态失败退避重试。写入统一使用 _write。

        retry_missing_attribute=False 用于"可选属性探测"：那种场景下 AttributeError
        通常就是"这个 CAD 版本没有这个属性"，退避重试 5 次纯属浪费（实测每个不存在的
        属性要白等 4.5 秒）。必需读取则保留重试，因为忙碌的 CAD 也会抛 AttributeError。
        """
        delay = self.config.retry_base_delay
        last: BaseException | None = None

        for attempt in range(1, self.config.retry_max_attempts + 1):
            try:
                return fn()
            except CadError:
                raise
            except Exception as exc:
                last = exc
                if is_disconnect(exc):
                    self.disconnect()
                    raise classify(exc, context=label) from exc
                if not retry_missing_attribute and is_dispatch_hiccup(exc):
                    raise classify(exc, context=label) from exc
                if not is_retryable(exc) or attempt == self.config.retry_max_attempts:
                    raise classify(exc, context=label) from exc
                logger.warning(
                    "%s 失败（第 %d/%d 次），%.2fs 后重试: %s",
                    label,
                    attempt,
                    self.config.retry_max_attempts,
                    delay,
                    exc,
                )
                time.sleep(delay)
                delay *= self.config.retry_backoff_factor

        raise classify(last or RuntimeError("重试耗尽"), context=label)  # pragma: no cover

    def guarded_job(self, fn: Callable[[], T], before_write: Callable[[], None]) -> T:
        """在 STA 建立请求期限。已提交写入后的回读失败不能建议重发。"""
        self._check_thread()
        previous, start = self._before_write, self._writes_attempted
        prior_start, self._job_start = self._job_start, start
        self._before_write = before_write
        try:
            return fn()
        except Exception as exc:
            if self._writes_attempted == start:
                raise
            error = classify(exc, context="CAD 写入后检查")
            error.retryable = False
            error.details["write_attempts"] = self._writes_attempted - start
            if error.code == ErrorCode.TIMEOUT or error.details.get("submitted") is False:
                error.details.update(submitted=True, outcome_unknown=True)
                error.message = "请求已过期，后续写入已停止，先前操作可能已生效"
            error.details.setdefault("outcome_unknown", True)
            if error.details["outcome_unknown"]:
                error.hint = "操作可能已部分生效，先核实原图和输出文件，不要重复提交。"
            if error is exc:
                raise
            raise error from exc
        finally:
            self._before_write = previous
            self._job_start = prior_start

    def check_write(self) -> None:
        """发布本地文件等非 COM 写入也要在提交前检查请求权限和期限。"""
        if self._before_write is not None:
            self._before_write()

    def _write(self, fn: Callable[[], T], *, label: str, cleanup: bool = False) -> T:
        """写操作不重发。恢复已改动的宿主状态不受业务超时中断。"""
        self._check_thread()
        if not cleanup or self._writes_attempted == self._job_start:
            self.check_write()
        self._writes_attempted += 1
        try:
            return fn()
        except CadError:
            raise
        except Exception as exc:
            error = classify(exc, context=label)
            if is_disconnect(exc):
                self.disconnect()
            raise CadError(
                error.code,
                error.message,
                retryable=False,
                hint="不要自动重试。请核对原窗口、图纸或输出文件，确认本次写入的实际结果。",
                details={**error.details, "outcome_unknown": True, "operation": label},
            ) from exc

    def _item(self, collection: Any, key: int | str, label: str) -> Any:
        return self._retry(lambda: collection.Item(key), label=label)

    def _required(self, obj: Any, name: str, label: str) -> Any:
        return self._retry(lambda: getattr(obj, name), label=label)

    def _get(self, obj: Any, prop: str, default: Any = None) -> Any:
        """读取可选属性；失败返回 default。

        不重试 AttributeError——可选属性不存在是常态，不该为此白等几秒。
        凡是"读取结果会改变行为"的地方，用 _retry 而不是这个。
        """
        try:
            return self._retry(
                lambda: getattr(obj, prop),
                label=f"读取 .{prop}",
                retry_missing_attribute=False,
            )
        except CadError as exc:
            logger.debug("可选属性 .%s 读取失败: %s", prop, exc.message)
            return default

    def _set(self, obj: Any, prop: str, value: Any, *, cleanup: bool = False) -> None:
        self._write(lambda: setattr(obj, prop, value), label=f"设置 .{prop}", cleanup=cleanup)

    def set_verified(self, obj: Any, prop: str, value: Any) -> None:
        """显式指定的实体属性须被宿主实际接受。角度允许等价的整周差。"""
        self._set(obj, prop, value)
        actual = self._required(obj, prop, f"回读 {prop}")
        if prop in {"Layer", "StyleName"}:
            matches = isinstance(actual, str) and actual.casefold() == value.casefold()
        elif prop in {"Rotation", "PatternAngle"}:
            matches = (
                isinstance(actual, (int, float)) and abs(math.remainder(actual - value, math.tau)) <= 1e-9
            )
        elif isinstance(value, float):
            matches = isinstance(actual, (int, float)) and math.isclose(actual, value, rel_tol=1e-10)
        else:
            matches = actual == value
        if not matches:
            raise CadError(
                ErrorCode.COM_ERROR,
                f"实体属性 {prop} 回读不符",
                details={"expected": value, "actual": actual, "outcome_unknown": True},
            )

    @staticmethod
    def _variant(values: Iterable[float]) -> Any:
        """构造 COM 的 double 数组 VARIANT。"""
        return win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])

    def _point(self, pt: Sequence[float]) -> Any:
        return self._variant(_as3d(pt))

    # ================================================================ 连接
    def connect(self, *, launch_if_absent: bool = True) -> dict[str, Any]:
        """连接 CAD：优先附着到已运行实例，否则按需启动新实例。"""
        self._check_thread()
        progid = self.config.progid
        name = self.config.display_name

        if self.is_running():
            return self.status()

        attached, tried = self._attach_running(progid, name)
        if not attached:
            if not launch_if_absent:
                raise CadError(
                    ErrorCode.CAD_NOT_RUNNING,
                    f"未找到运行中的 {name} 实例",
                    hint=(
                        f"请先手动启动 {name}，或用 launch_if_absent=true 让服务代为启动。"
                        "若 CAD 明明开着仍报此错，通常是它还在加载（插件/模板），稍等几秒重试。"
                    ),
                    details={"tried_progids": tried},
                )
            logger.info("未找到运行实例，正在启动 %s...", name)
            try:
                self.app = self._write(lambda: win32com.client.Dispatch(progid), label=f"启动 {name}")
                self._set(self.app, "Visible", True)
                # 在 STA 工作线程上 sleep，不会阻塞事件循环
                time.sleep(self.config.startup_wait_time)
            except CadError:
                raise
            except Exception as launch_exc:  # noqa: BLE001
                raise CadError(
                    ErrorCode.CAD_NOT_RUNNING,
                    f"启动 {name} 失败: {launch_exc}",
                    hint=f"确认 {name} 已正确安装，且 COM 组件已注册（ProgID: {progid}）。",
                    details={"tried_progids": tried},
                ) from launch_exc

        self._doc_identity = None  # 新连接，旧身份一律作废
        self._bind_document(self._acquire_document(create_if_empty=launch_if_absent))
        # Connecting/observing must not create or activate a text style. Text
        # insertion initializes its style lazily in draw_text().
        logger.info("已连接 %s，当前文档: %s", name, self._registry_doc)
        return self.status()

    @staticmethod
    def _com_identity(obj: Any) -> Any:
        """COM 对象身份 —— QueryInterface 到 IUnknown 得到的指针，可用 == 比较。

        为什么不能用文档名判身份：Name 甚至 FullName 都不唯一。实测把一张图
        SaveAs 到另一张（只读打开的）同路径图纸上，AutoCAD 里就会同时存在两个
        Name 和 FullName 都相同的文档。按名字判身份会把两个都标成"当前文档"。
        """
        try:
            return obj._oleobj_.QueryInterface(pythoncom.IID_IUnknown)
        except Exception:  # noqa: BLE001 - 身份读取失败时禁止变更绑定
            return None

    def _is_same_document(self, doc: Any) -> bool:
        identity = self._com_identity(doc)
        return identity is not None and identity == self._doc_identity

    def _bind_document(self, doc: Any) -> bool:
        """把控制器切到指定文档；文档确实变了就作废实体缓存。返回是否发生了切换。

        handle 只在单个文档内唯一——换了文档还沿用旧缓存，会把 A 图里的 handle
        解析成 B 图里的另一个实体。参考实现只支持单文档，从未面对这个问题。
        """
        identity = self._com_identity(doc)
        if identity is None:
            raise CadError(ErrorCode.COM_ERROR, "无法确认文档 COM 身份，拒绝按名称绑定")
        if self.doc is not None and identity == self._doc_identity:
            # ActiveDocument may return a fresh dispatch wrapper. Keep the
            # original proxy and avoid Name/GetIDsOfNames while a command is
            # waiting for input; identity already proves it is the same DWG.
            return False

        # Complete required reads before changing any binding state. Otherwise
        # a busy Name property could leave the new document paired with the old
        # epoch and entity cache, allowing handles to address the wrong DWG.
        name = self._retry(lambda: doc.Name, label="读取文档名")
        self._document_epoch += 1
        if self._registry_doc is not None:
            logger.info("文档切换 %s -> %s，作废实体缓存", self._registry_doc, name)
        self._entities.clear()
        self._last_handle = None
        self._text_style_ready = False
        self._doc_identity = identity
        self.doc = doc
        self._registry_doc = name
        return True

    def sync_active_document(self) -> bool:
        """对齐到 CAD 当前的活动文档。用户在界面里切了图纸也能跟上。

        返回是否发生了切换。每次工具调用开头做一次即可，不必每个图元都做。
        """
        if not self.is_running():
            return False
        doc = self._retry(lambda: self.app.ActiveDocument, label="读取活动文档")
        return self._bind_document(doc)

    def _attach_running(self, progid: str, name: str) -> tuple[bool, list[str]]:
        """依次尝试各个 ProgID，附着到任何一个正在运行的实例。

        单个 ProgID 是不够的：GetActiveObject 把 ProgID 解析成 CLSID 后去运行对象表
        里查，装了多版本 CAD 时通用 ProgID 指向的 CLSID 未必是运行中那个版本的。
        详见 config.discover_progids 的说明。
        """

        def running(candidate: str) -> Any:
            try:
                return win32com.client.GetActiveObject(candidate)
            except Exception as exc:
                # MK_E_UNAVAILABLE、REGDB_E_CLASSNOTREG、CO_E_CLASSSTRING。
                # 忙碌、权限失败和断连均不代表可以切换另一个版本或启动新实例。
                if set(extract_hresults(exc)) & {0x800401E3, 0x80040154, 0x800401F3}:
                    return None
                raise

        tried: list[str] = []
        for candidate in discover_progids(progid):
            tried.append(candidate)
            instance = self._retry(partial(running, candidate), label=f"附着 {candidate}")
            if instance is None:
                continue
            self.app = instance
            if candidate != progid:
                logger.info("已附着到运行中的 %s（通过 %s）", name, candidate)
            else:
                logger.info("已附着到运行中的 %s", name)
            return True, tried

        logger.info("以下 ProgID 均无运行中的实例: %s", ", ".join(tried))
        return False, tried

    def _acquire_document(self, *, create_if_empty: bool = True) -> Any:
        """取得可用文档：有活动文档就用，确实一张都没有才新建。

        这里**必须**用会抛错的 _retry 而不是吞异常的 _get。CAD 正忙时（用户正在
        执行命令、或停在对话框上）读 Documents.Count 会拿到 RPC_E_CALL_REJECTED；
        若把它吞成默认值 0，就会被判定成"没有文档"，从而在用户的 CAD 里凭空新建
        一张图纸——一个瞬态错误绝不该产生副作用。让 COM_BUSY 如实抛出去，
        调用方看到 retryable=true 自己重试即可。
        """
        docs = self._retry(lambda: self.app.Documents, label="读取文档集合")
        count = self._retry(lambda: docs.Count, label="读取文档数量")

        if count == 0:
            if not create_if_empty:
                raise CadError(
                    ErrorCode.NO_DOCUMENT,
                    "CAD 没有打开的图纸，连接未新建文档",
                    hint="请先手动打开测试图纸，或显式允许启动/新建。",
                )
            logger.info("当前无打开的文档，新建一个")
            return self._write(lambda: docs.Add(), label="新建文档")

        doc = self._retry(lambda: self.app.ActiveDocument, label="读取活动文档")
        # 读一个属性验证对象确实可用（同样要能抛出 COM_BUSY）
        self._retry(lambda: doc.Name, label="校验活动文档")
        return doc

    # ================================================================ 文档管理
    def open_drawing(self, file_path: str, *, read_only: bool = False) -> dict[str, Any]:
        """打开一张已有的 DWG。

        参考实现完全没有这个能力——全仓库没有 Documents.Open，只能在当前活动文档上
        画然后另存为。真实用户手里全是存量图纸，这是最大的一个缺口。
        """
        self._check_thread()
        if self.app is None:
            raise CadError(ErrorCode.CAD_NOT_RUNNING, "尚未连接到 CAD", hint="先调用 cad_connect。")
        path = os.path.abspath(file_path)
        if not os.path.isfile(path):
            raise CadError(
                ErrorCode.IO_ERROR,
                f"文件不存在: {path}",
                hint="确认路径正确、且是本机可访问的 .dwg/.dxf 文件。",
            )

        docs = self._retry(lambda: self.app.Documents, label="读取文档集合")
        # 路径亦可能重复。必须匹配唯一实例，且不得把可写文档冒充只读打开。
        matching = [
            doc
            for doc in self._iter_documents(docs)
            if os.path.normcase(self._required(doc, "FullName", "读取文档路径") or "")
            == os.path.normcase(path)
        ]
        if len(matching) > 1:
            raise CadError(
                ErrorCode.INVALID_ARGS, "该路径有多个已打开实例，请核对 list_documents 后按 index 选择"
            )
        if matching:
            doc = matching[0]
            self._verify_open_mode(doc, read_only)
            self._write(lambda: doc.Activate(), label="激活已有图纸")
        else:
            doc = self._write(lambda: docs.Open(path, read_only), label=f"打开 {os.path.basename(path)}")
            self._verify_open_mode(doc, read_only)
            actual = self._retry(lambda: doc.FullName, label="核对打开路径")
            if os.path.normcase(actual or "") != os.path.normcase(path):
                raise CadError(ErrorCode.COM_ERROR, "CAD 实际打开的文档路径不符，请核对窗口")
        self._bind_document(doc)
        logger.info("已打开图纸: %s", path)
        return self.status()

    def _verify_open_mode(self, doc: Any, read_only: bool) -> None:
        actual = self._retry(lambda: doc.ReadOnly, label="核对文档只读属性")
        if actual is None or bool(actual) != read_only:
            raise CadError(
                ErrorCode.COM_ERROR,
                "实际文档只读状态与请求不符，拒绝采用该文档",
                details={"requested_read_only": read_only, "actual_read_only": actual},
            )

    def new_drawing(self, template: str | None = None) -> dict[str, Any]:
        """新建图纸，可指定 .dwt 模板。"""
        self._check_thread()
        if self.app is None:
            raise CadError(ErrorCode.CAD_NOT_RUNNING, "尚未连接到 CAD")
        docs = self._retry(lambda: self.app.Documents, label="读取文档集合")

        if template:
            tpl = os.path.abspath(template)
            if not os.path.isfile(tpl):
                raise CadError(
                    ErrorCode.IO_ERROR,
                    f"模板不存在: {tpl}",
                    hint="模板通常是 .dwt 文件，检查路径。",
                )
            doc = self._write(lambda: docs.Add(tpl), label="按模板新建图纸")
        else:
            doc = self._write(lambda: docs.Add(), label="新建图纸")

        self._bind_document(doc)
        return self.status()

    def list_documents(self) -> list[dict[str, Any]]:
        """列出已打开的文档。index 是消歧用的——文档名可能重复。"""
        self._check_thread()
        if self.app is None:
            raise CadError(ErrorCode.CAD_NOT_RUNNING, "尚未连接到 CAD")
        docs = self._retry(lambda: self.app.Documents, label="读取文档集合")
        return [
            {
                "index": index,
                "name": self._get(doc, "Name", "?"),
                "path": self._get(doc, "FullName", ""),
                "saved": self._get(doc, "Saved"),
                "read_only": self._get(doc, "ReadOnly"),
                "active": self._is_same_document(doc),
            }
            for index, doc in enumerate(self._iter_documents(docs))
        ]

    def activate_document(self, name: str | None = None, index: int | None = None) -> dict[str, Any]:
        """切换活动图纸。按 index 精确定位，或按 name（重名时报错要求消歧）。"""
        self._check_thread()
        if self.app is None:
            raise CadError(ErrorCode.CAD_NOT_RUNNING, "尚未连接到 CAD")
        if name is None and index is None:
            raise CadError(
                ErrorCode.INVALID_ARGS,
                "必须给出 name 或 index",
                hint="用 list_documents 查看可选文档。",
            )

        docs = self._retry(lambda: self.app.Documents, label="读取文档集合")
        opened = self._iter_documents(docs)
        names = [self._required(doc, "Name", "读取文档名") for doc in opened]

        if index is not None:
            if not 0 <= index < len(opened):
                raise CadError(
                    ErrorCode.NO_DOCUMENT,
                    f"文档序号 {index} 越界（当前打开 {len(opened)} 张）",
                    hint=f"可选序号 0..{len(opened) - 1}；见 list_documents。",
                    details={"available": names},
                )
            if name is not None and names[index] != name:
                raise CadError(ErrorCode.INVALID_ARGS, "文档序号与文档名不匹配，拒绝切换")
            target = opened[index]
        else:
            matches = [i for i, n in enumerate(names) if n == name]
            if not matches:
                raise CadError(
                    ErrorCode.NO_DOCUMENT,
                    f"没有名为 {name} 的已打开文档",
                    hint=f"当前打开的文档: {', '.join(names) or '（无）'}",
                    details={"available": names},
                )
            if len(matches) > 1:
                # 重名是真会发生的（见 _com_identity 的说明），必须要求消歧
                raise CadError(
                    ErrorCode.INVALID_ARGS,
                    f"有 {len(matches)} 个文档都叫 {name}，无法确定要切换到哪一个",
                    hint=f"改用 index 指定：{matches}。见 list_documents。",
                    details={"candidate_indexes": matches, "available": names},
                )
            target = opened[matches[0]]

        self._write(lambda: target.Activate(), label="激活文档")
        self._bind_document(target)
        return self.status()

    def collection(self, items: Any, name: str) -> Iterator[Any]:
        """数量、索引及枚举后的数量必须可信，不能静默漏项。"""
        count = self._required(items, "Count", f"读取{name}数量")
        if type(count) is not int or count < 0:
            raise CadError(ErrorCode.COM_ERROR, f"{name}数量无效")
        for i in range(count):
            yield self._item(items, i, f"读取{name}第 {i} 项")
        if self._required(items, "Count", f"复核{name}数量") != count:
            raise CadError(ErrorCode.COM_ERROR, f"{name}在枚举期间变化，拒绝使用不稳定的结果")

    def _iter_documents(self, docs: Any) -> list[Any]:
        return list(self.collection(docs, "文档集合"))

    def is_running(self) -> bool:
        return self.app is not None and self.doc is not None

    def require_doc(self) -> Any:
        self._check_thread()
        if not self.is_running():
            raise CadError(
                ErrorCode.CAD_NOT_RUNNING,
                "尚未连接到 CAD",
                hint="先调用 cad_connect 建立连接。",
            )
        return self.doc

    def status(self) -> dict[str, Any]:
        if not self.is_running():
            return {"connected": False, "cad_type": self.config.type}
        return {
            "connected": True,
            "cad_type": self.config.type,
            "cad_name": self.config.display_name,
            "document": self._get(self.doc, "Name", "?"),
            "path": self._get(self.doc, "FullName", ""),
            "saved": self._get(self.doc, "Saved", None),
            "active_layer": self._get(self._get(self.doc, "ActiveLayer"), "Name", "?"),
            "tracked_entities": len(self._entities),
            "text_style_ready": self._text_style_ready,
        }

    def disconnect(self) -> None:
        self._undo_start = self._undo_candidate = None
        self.app = None
        self.doc = None
        self._entities.clear()
        self._last_handle = None
        self._text_style_ready = False
        self._doc_identity = None
        self._registry_doc = None

    # ================================================================ 中文字体
    def style_for(self, text: str) -> str | None:
        """逐条选择文字样式。先前的中文标注不能影响下一条常规文字。"""
        style = self.config.text_style
        if style.mode == "drawing":
            return None
        if style.mode == "auto" and not re.search(
            r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]", text
        ):
            return None
        return style.name if self.ensure_text_style() else None

    def ensure_text_style(self) -> bool:
        """复用同名样式，仅为新增文字指定 StyleName，不改用户的 ActiveTextStyle。"""
        if self._text_style_ready:
            return True
        doc = self.require_doc()
        cfg = self.config.text_style
        styles = self._retry(lambda: doc.TextStyles, label="读取文字样式集合")
        for current in self.collection(styles, "文字样式"):
            name = self._required(current, "Name", "复核文字样式")
            if name.casefold() == cfg.name.casefold():
                self._text_style_ready = True
                return True

        style = self._write(lambda: styles.Add(cfg.name), label="新建文字样式")
        try:
            self._write(
                lambda: style.SetFont(cfg.font_name, False, False, cfg.charset, 0), label="指定文字样式字体"
            )
        except CadError as exc:
            # 只清理本次创建且尚未使用的样式，禁止猜测并尝试其他字体。
            if self.is_running():
                try:
                    self._write(lambda: style.Delete(), label="清理未配置的文字样式", cleanup=True)
                except CadError as cleanup:
                    exc.details["cleanup_error"] = cleanup.message
            raise
        self._text_style_ready = True
        return True

    # ================================================================ 实体登记
    def _register(self, com_obj: Any, entity_type: str) -> str:
        handle = self._retry(lambda: com_obj.Handle, label=f"读取 {entity_type} 的句柄")
        if not isinstance(handle, str) or not handle.strip():
            raise CadError(
                ErrorCode.COM_ERROR,
                f"创建 {entity_type} 后无法读取 Handle",
                hint="图元可能未真正创建，检查 CAD 是否处于命令进行中状态。",
            )
        self._entities[handle.upper()] = {"type": entity_type, "handle": handle}
        self._last_handle = handle
        return handle

    def resolve(self, handle: str) -> Any:
        """代理可能在撤销或外部删除后失效。每次从已绑定的文档按句柄解析。"""
        doc = self.require_doc()
        try:
            entity = self._retry(lambda: doc.HandleToObject(handle), label="按 handle 解析实体")
        except CadError as exc:
            if exc.code != ErrorCode.COM_ERROR:
                raise
            self._entities.pop(handle.upper(), None)
            raise CadError(
                ErrorCode.ENTITY_NOT_FOUND,
                f"找不到 handle 为 {handle} 的实体",
                hint="实体可能已删除或属于另一文档，请重新查询。",
                details={"handle": handle, "cause": exc.message},
            ) from exc
        actual = self._retry(lambda: entity.Handle, label="复核实体句柄")
        if not isinstance(actual, str) or actual.casefold() != handle.casefold():
            raise CadError(ErrorCode.COM_ERROR, "CAD 返回了不匹配的实体句柄")
        return entity

    def register_parts(self, source: str, parts: Any, kind: str) -> list[str]:
        """偏移或炸开后必须保留全部新句柄，任何缺失均不能证明写入完整。"""
        handles = []
        seen = {source.casefold()}
        try:
            if not isinstance(parts, (tuple, list)) or not parts:
                raise CadError(ErrorCode.COM_ERROR, "CAD 未返回预期的新实体")
            for item in parts:
                handle = self._required(item, "Handle", "复核新实体句柄") if item is not None else None
                if not isinstance(handle, str) or not handle.strip() or handle.casefold() in seen:
                    raise CadError(ErrorCode.COM_ERROR, "返回的新句柄缺失或重复")
                seen.add(handle.casefold())
                handles.append(self._register(item, kind))
        except CadError as exc:
            exc.retryable = False
            exc.details.update(original_handle=source, parts=handles, outcome_unknown=True)
            exc.hint = "请检查原对象和已生成的实体，不要重发。"
            raise
        return handles

    @property
    def last_handle(self) -> str | None:
        return self._last_handle

    def tracked(self) -> list[dict[str, str]]:
        return [{"handle": h, "type": v["type"]} for h, v in self._entities.items()]

    # ================================================================ 图层
    def ensure_layer(self, name: str) -> Any:
        doc = self.require_doc()
        layers = self._retry(lambda: doc.Layers, label="读取图层集合")
        try:
            return self._retry(lambda: layers.Item(name), label="按名称读取图层")
        except CadError as exc:
            if exc.code is not ErrorCode.COM_ERROR:
                raise
        # Item 抛错不一定表示图层不存在。只有枚举完整且确实缺失时才创建。
        for layer in self.collection(layers, "图层"):
            if self._required(layer, "Name", "复核图层名").casefold() == name.casefold():
                return layer
        return self._write(lambda: layers.Add(name), label=f"创建图层 {name}")

    def set_current_layer(self, name: str) -> str:
        doc = self.require_doc()
        layer = self.ensure_layer(name)
        self._set(doc, "ActiveLayer", layer)
        try:
            active = self._retry(lambda: doc.ActiveLayer.Name, label="回读当前图层")
            if not isinstance(active, str) or active.casefold() != name.casefold():
                raise CadError(ErrorCode.COM_ERROR, "切换图层后回读不符")
        except CadError as exc:
            exc.retryable = False
            exc.details["outcome_unknown"] = True
            raise
        return active

    def _apply_props(
        self,
        entity: Any,
        *,
        layer: str | None = None,
        color: int | str | None = None,
        lineweight: int | None = None,
    ) -> None:
        if layer is not None:
            self.ensure_layer(layer)
            self.set_verified(entity, "Layer", layer)
        if color is not None:
            aci = resolve_color(color)
            if aci is None:
                raise CadError(ErrorCode.INVALID_ARGS, f"无效颜色 {color!r}")
            self.set_verified(entity, "Color", aci)
        if lineweight is not None:
            lw = resolve_lineweight(lineweight)
            if lw is None:
                raise CadError(ErrorCode.INVALID_ARGS, f"无效线宽 {lineweight!r}")
            self.set_verified(entity, "Lineweight", lw)

    # ================================================================ 绘图
    def _model_space(self) -> Any:
        doc = self.require_doc()
        return self._retry(lambda: doc.ModelSpace, label="读取模型空间")

    def _finish(
        self,
        entity: Any,
        kind: str,
        *,
        attributes: dict[str, Any] | None = None,
        configure: Callable[[], None] | None = None,
        **props: Any,
    ) -> str:
        """仅用于刚刚创建的代理。显式属性失败时只能清理该代理，不执行全局撤销。"""
        try:
            for key, value in (attributes or {}).items():
                self.set_verified(entity, key, value)
            self._apply_props(entity, **props)
            if configure is not None:
                configure()
            handle = self._register(entity, kind)
        except Exception as exc:
            error = classify(exc, context=f"完成 {kind}")
            cleanup = False
            if self.is_running():
                try:
                    self._write(lambda: entity.Delete(), label="清理未完整创建的实体", cleanup=True)
                    cleanup = True
                except CadError as cleanup_error:
                    error.details["cleanup_error"] = cleanup_error.message
            error.details["cleanup_submitted"] = cleanup
            error.details["outcome_unknown"] = True
            error.retryable = False
            error.hint = "新实体未完成设置。请核对实际图层及残留对象，不要自动重试。"
            if error is exc:
                raise
            raise error from exc
        if self.config.command_delay:
            time.sleep(self.config.command_delay)
        return handle

    def draw_line(self, start: Sequence[float], end: Sequence[float], **props: Any) -> str:
        ms = self._model_space()
        p1, p2 = self._point(start), self._point(end)
        entity = self._write(lambda: ms.AddLine(p1, p2), label="绘制直线")
        return self._finish(entity, "line", **props)

    def draw_circle(self, center: Sequence[float], radius: float, **props: Any) -> str:
        if radius <= 0:
            raise CadError(
                ErrorCode.INVALID_ARGS,
                f"半径必须大于 0，收到 {radius}",
                hint="检查半径是否误传成了直径的一半以外的值，或单位换算出错。",
            )
        ms = self._model_space()
        c = self._point(center)
        entity = self._write(lambda: ms.AddCircle(c, float(radius)), label="绘制圆")
        return self._finish(entity, "circle", **props)

    def draw_arc(
        self,
        center: Sequence[float],
        radius: float,
        start_angle: float,
        end_angle: float,
        **props: Any,
    ) -> str:
        """圆弧。角度用**度**，内部转弧度（COM 接口要弧度）。逆时针从起始角到终止角。"""
        if radius <= 0:
            raise CadError(ErrorCode.INVALID_ARGS, f"半径必须大于 0，收到 {radius}")
        ms = self._model_space()
        c = self._point(center)
        a1, a2 = math.radians(start_angle), math.radians(end_angle)
        entity = self._write(lambda: ms.AddArc(c, float(radius), a1, a2), label="绘制圆弧")
        return self._finish(entity, "arc", **props)

    def draw_polyline(self, points: Sequence[Sequence[float]], *, closed: bool = False, **props: Any) -> str:
        """多段线。全部点 z=0 时用 LWPOLYLINE（更轻、更标准），否则用 3D POLYLINE。"""
        if len(points) < 2:
            raise CadError(
                ErrorCode.INVALID_ARGS,
                f"多段线至少需要 2 个点，收到 {len(points)} 个",
            )
        pts = [_as3d(p) for p in points]
        ms = self._model_space()
        is_flat = all(abs(p[2]) < 1e-9 for p in pts)

        if is_flat:
            flat = [c for p in pts for c in (p[0], p[1])]
            arr = self._variant(flat)
            entity = self._write(lambda: ms.AddLightWeightPolyline(arr), label="绘制多段线")
            kind = "lwpolyline"
        else:
            flat = [c for p in pts for c in p]
            arr = self._variant(flat)
            entity = self._write(lambda: ms.Add3DPoly(arr), label="绘制三维多段线")
            kind = "3dpolyline"

        return self._finish(entity, kind, attributes={"Closed": True} if closed else {}, **props)

    def draw_rectangle(self, corner1: Sequence[float], corner2: Sequence[float], **props: Any) -> str:
        """矩形 = 闭合 LWPOLYLINE（单一实体，比拼 4 条线更便于后续编辑）。"""
        x1, y1, z1 = _as3d(corner1)
        x2, y2, z2 = _as3d(corner2)
        if abs(z1 - z2) > 1e-9:
            raise CadError(ErrorCode.INVALID_ARGS, "矩形对角点必须位于同一水平面")
        if abs(x2 - x1) < 1e-9 or abs(y2 - y1) < 1e-9:
            raise CadError(
                ErrorCode.INVALID_ARGS,
                f"矩形宽或高为 0（对角点 {(x1, y1)} / {(x2, y2)}）",
                hint="两个对角点的 x 和 y 都必须不同。",
            )
        pts = [(x1, y1, z1), (x2, y1, z1), (x2, y2, z1), (x1, y2, z1)]
        return self.draw_polyline(pts, closed=True, **props)

    def draw_text(
        self,
        position: Sequence[float],
        text: str,
        *,
        height: float = 2.5,
        rotation: float = 0.0,
        **props: Any,
    ) -> str:
        if height <= 0:
            raise CadError(ErrorCode.INVALID_ARGS, f"字高必须大于 0，收到 {height}")
        style = self.style_for(text)
        ms = self._model_space()
        pos = self._point(position)
        entity = self._write(lambda: ms.AddText(text, pos, float(height)), label="添加文字")
        attributes: dict[str, Any] = {}
        if style is not None:
            attributes["StyleName"] = style
        if rotation:
            attributes["Rotation"] = math.radians(rotation)
        return self._finish(entity, "text", attributes=attributes, **props)

    def draw_hatch(
        self,
        *,
        boundary_handles: Sequence[str] | None = None,
        points: Sequence[Sequence[float]] | None = None,
        pattern: str = "SOLID",
        scale: float = 1.0,
        angle: float = 0.0,
        associative: bool = False,
        evaluate: bool = True,
        **props: Any,
    ) -> str:
        """图案填充。

        边界二选一：给已有闭合实体的 handle，或给一圈点（会先生成闭合多段线当边界）。

        关于 evaluate：参考实现的作者在笔记里写「避免使用 hatch.Evaluate() —— 最重的
        COM 调用」，实测确实可能很慢。但不 Evaluate 填充就不会显示。折中做法是默认
        Evaluate、允许显式关掉；真遇到卡顿时可以先关掉批量画完，最后统一 Regen。
        associative 默认关闭——关联填充会让后续每次改动边界都触发重算，更容易卡。
        """
        ms = self._model_space()
        if not boundary_handles and not points:
            raise CadError(
                ErrorCode.INVALID_ARGS,
                "填充需要边界：给 boundary_handles 或 points",
                hint="points 会自动生成一条闭合多段线作为边界。",
            )

        created_boundary: str | None = None
        if boundary_handles:
            loop = [self.resolve(h) for h in boundary_handles]
        else:
            assert points is not None
            if len(points) < 3:
                raise CadError(
                    ErrorCode.INVALID_ARGS,
                    f"用点生成填充边界至少需要 3 个点，收到 {len(points)} 个",
                )
            created_boundary = self.draw_polyline(points, closed=True, **props)
            loop = [self.resolve(created_boundary)]

        # 外环数据必须在 AddHatch 前构造好。未添加外环的 Hatch 不允许任何其他操作。
        loop_array = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, loop)
        hatch = self._write(lambda: ms.AddHatch(0, pattern, bool(associative)), label="创建填充")
        self._write(lambda: hatch.AppendOuterLoop(loop_array), label="设置填充边界", cleanup=True)
        attributes = {}
        if scale != 1.0 and pattern.upper() != "SOLID":
            attributes["PatternScale"] = float(scale)
        if angle:
            attributes["PatternAngle"] = math.radians(angle)

        def calculate() -> None:
            if evaluate:
                self._write(lambda: hatch.Evaluate(), label="计算填充")

        handle = self._finish(hatch, "hatch", attributes=attributes, configure=calculate, **props)
        if created_boundary:
            logger.debug("填充 %s 的边界多段线: %s", handle, created_boundary)
        return handle

    # ================================================================ 实体修改
    def move_entity(self, handle: str, displacement: Sequence[float]) -> str:
        entity = self.resolve(handle)
        origin = self._variant((0.0, 0.0, 0.0))
        target = self._point(displacement)
        self._write(lambda: entity.Move(origin, target), label="移动实体")
        return handle

    def rotate_entity(self, handle: str, base_point: Sequence[float], angle: float) -> str:
        """绕基点旋转。angle 用度数，逆时针为正。"""
        entity = self.resolve(handle)
        base = self._point(base_point)
        radians = math.radians(angle)
        self._write(lambda: entity.Rotate(base, radians), label="旋转实体")
        return handle

    def scale_entity(self, handle: str, base_point: Sequence[float], factor: float) -> str:
        if factor <= 0:
            raise CadError(
                ErrorCode.INVALID_ARGS,
                f"缩放系数必须大于 0，收到 {factor}",
                hint="要镜像请用 mirror，不要用负的缩放系数。",
            )
        entity = self.resolve(handle)
        base = self._point(base_point)
        self._write(lambda: entity.ScaleEntity(base, float(factor)), label="缩放实体")
        return handle

    def copy_entity(self, handle: str, displacement: Sequence[float]) -> str:
        entity = self.resolve(handle)
        clone = self._write(lambda: entity.Copy(), label="复制实体")
        origin = self._variant((0.0, 0.0, 0.0))
        target = self._point(displacement)
        kind = self._entities.get(handle.upper(), {}).get("type", "unknown")
        return self._finish(
            clone, kind, configure=lambda: self._write(lambda: clone.Move(origin, target), label="移动副本")
        )

    def mirror_entity(
        self,
        handle: str,
        point1: Sequence[float],
        point2: Sequence[float],
        *,
        delete_source: bool = False,
    ) -> str:
        entity = self.resolve(handle)
        p1, p2 = self._point(point1), self._point(point2)
        mirrored = self._write(lambda: entity.Mirror(p1, p2), label="镜像实体")
        kind = self._entities.get(handle.upper(), {}).get("type", "unknown")
        new_handle = self._finish(mirrored, kind)
        if delete_source:
            self._write(lambda: entity.Delete(), label="删除原实体")
            self._entities.pop(handle.upper(), None)
        return new_handle

    def offset_entity(self, handle: str, distance: float) -> list[str]:
        """偏移。返回新实体的 handle 列表——Offset 可能一次产生多个结果。"""
        if distance == 0:
            raise CadError(ErrorCode.INVALID_ARGS, "偏移距离不能为 0")
        entity = self.resolve(handle)
        created = self._write(lambda: entity.Offset(float(distance)), label="偏移实体")
        kind = self._entities.get(handle.upper(), {}).get("type", "unknown")
        return self.register_parts(handle, created, kind)

    def erase_entity(self, handle: str) -> str:
        entity = self.resolve(handle)
        self._write(lambda: entity.Delete(), label="删除实体")
        self._entities.pop(handle.upper(), None)
        return handle

    # ================================================================ 标注
    def dim_aligned(
        self,
        point1: Sequence[float],
        point2: Sequence[float],
        text_position: Sequence[float],
        **props: Any,
    ) -> str:
        ms = self._model_space()
        p1, p2, tp = self._point(point1), self._point(point2), self._point(text_position)
        entity = self._write(lambda: ms.AddDimAligned(p1, p2, tp), label="对齐标注")
        return self._finish(entity, "dim_aligned", **props)

    def dim_rotated(
        self,
        point1: Sequence[float],
        point2: Sequence[float],
        dim_line_point: Sequence[float],
        rotation: float = 0.0,
        **props: Any,
    ) -> str:
        """线性标注。rotation 用度数：0=水平，90=垂直。"""
        ms = self._model_space()
        p1, p2 = self._point(point1), self._point(point2)
        dp = self._point(dim_line_point)
        radians = math.radians(rotation)
        entity = self._write(lambda: ms.AddDimRotated(p1, p2, dp, radians), label="线性标注")
        return self._finish(entity, "dim_rotated", **props)

    def dim_radial(
        self,
        center: Sequence[float],
        chord_point: Sequence[float],
        leader_length: float = 5.0,
        **props: Any,
    ) -> str:
        ms = self._model_space()
        c, cp = self._point(center), self._point(chord_point)
        entity = self._write(lambda: ms.AddDimRadial(c, cp, float(leader_length)), label="半径标注")
        return self._finish(entity, "dim_radial", **props)

    def dim_diametric(
        self,
        chord_point: Sequence[float],
        far_chord_point: Sequence[float],
        leader_length: float = 5.0,
        **props: Any,
    ) -> str:
        ms = self._model_space()
        cp, fp = self._point(chord_point), self._point(far_chord_point)
        entity = self._write(lambda: ms.AddDimDiametric(cp, fp, float(leader_length)), label="直径标注")
        return self._finish(entity, "dim_diametric", **props)

    def dim_angular(
        self,
        vertex: Sequence[float],
        point1: Sequence[float],
        point2: Sequence[float],
        text_position: Sequence[float],
        **props: Any,
    ) -> str:
        ms = self._model_space()
        v, p1 = self._point(vertex), self._point(point1)
        p2, tp = self._point(point2), self._point(text_position)
        entity = self._write(lambda: ms.AddDimAngular(v, p1, p2, tp), label="角度标注")
        return self._finish(entity, "dim_angular", **props)

    # ================================================================ 查询
    def entity_info(self, handle: str) -> dict[str, Any]:
        """单个实体的完整信息（含包围盒）。"""
        entity = self.resolve(handle)
        return describe(entity, geometry=True, bbox=True)

    def query_entities(self, **options: Any) -> dict[str, Any]:
        return ModelScan(self._model_space(), self._retry).query(**options)

    def drawing_summary(self) -> dict[str, Any]:
        """按类型和图层汇总，明确标记无法读取的实体。"""
        return {
            "document": self._registry_doc,
            **ModelScan(self._model_space(), self._retry).summary(),
            "layers": self.list_layers(),
            "extents": self._extents(),
            "limits": self._sysvar_box("LIMMIN", "LIMMAX"),
        }

    def _extents(self) -> dict[str, list[float]] | None:
        """图形范围。

        注意：AutoCAD 的 Document/Application 上**没有** ExtentsMin/ExtentsMax 属性，
        范围要通过 EXTMIN / EXTMAX 系统变量读。而且它们只在 Regen 之后才是最新的。
        """
        return self._sysvar_box("EXTMIN", "EXTMAX")

    def _sysvar_box(self, min_var: str, max_var: str) -> dict[str, list[float]] | None:
        doc = self.require_doc()
        try:
            lo = doc.GetVariable(min_var)
            hi = doc.GetVariable(max_var)
            return {
                "min": [round(float(v), 4) for v in lo],
                "max": [round(float(v), 4) for v in hi],
            }
        except Exception as exc:  # noqa: BLE001 - 系统变量取不到不该拖垮整个概览
            logger.debug("读取系统变量 %s/%s 失败: %s", min_var, max_var, exc)
            return None

    def list_layers(self) -> list[dict[str, Any]]:
        doc = self.require_doc()
        layers = self._required(doc, "Layers", "读取图层集合")
        return [
            {
                "name": self._required(layer, "Name", "读取图层名"),
                "color": self._get(layer, "Color"),
                "frozen": self._get(layer, "Freeze"),
                "locked": self._get(layer, "Lock"),
                "on": self._get(layer, "LayerOn"),
            }
            for layer in self.collection(layers, "图层")
        ]

    # ================================================================ 事务
    def _undo_state(self, doc: Any) -> tuple[int, int]:
        """只在原图、命令行空闲且启用完整撤销时允许管理撤销组。"""
        if not self._is_same_document(self.app.ActiveDocument):
            raise CadError(ErrorCode.COM_ERROR, "活动图纸与撤销组目标不符")
        if int(doc.GetVariable("CMDACTIVE")) or str(doc.GetVariable("CMDNAMES") or "").strip():
            raise CadError(ErrorCode.COM_BUSY, "有活动命令，拒绝操作撤销组")
        flags = int(doc.GetVariable("UNDOCTL"))
        if not flags & 1 or flags & 2:
            raise CadError(ErrorCode.COM_ERROR, "当前 CAD 未启用完整撤销")
        return flags, int(doc.ModelSpace.Count)

    def start_undo_mark(self) -> None:
        doc = self.require_doc()
        self._undo_candidate = None
        flags, count = self._retry(lambda: self._undo_state(doc), label="校验撤销状态")
        if flags & 8 or self._undo_start is not None:
            raise CadError(ErrorCode.COM_BUSY, "已有撤销组，不能嵌入用户或其他程序的操作")
        self._write(lambda: doc.StartUndoMark(), label="开始撤销组")
        self._undo_start = (self._document_epoch, count)

    def end_undo_mark(self) -> None:
        start, self._undo_start = self._undo_start, None
        if not self.is_running() or start is None or start[0] != self._document_epoch:
            raise CadError(ErrorCode.COM_ERROR, "撤销组已失去原文档绑定", details={"outcome_unknown": True})
        doc = self.require_doc()
        try:
            flags, count = self._retry(lambda: self._undo_state(doc), label="核对撤销组")
            if not flags & 8:
                raise CadError(ErrorCode.COM_ERROR, "CAD 未确认本次撤销组")
        except Exception as exc:
            raise CadError(
                ErrorCode.COM_ERROR,
                f"无法核实撤销组：{exc}",
                hint="未调用 EndUndoMark 或 U，请在原图检查撤销组状态。",
                details={"outcome_unknown": True, "end_submitted": False},
            ) from exc
        self._write(lambda: doc.EndUndoMark(), label="结束撤销组", cleanup=True)
        if count != start[1]:
            self._undo_candidate = (start[0], count)

    def undo_last_group(self) -> bool | None:
        """仅允许请求撤销刚结束且有可观测增删的组。正常返回 None 表示已提交、结果未核实。"""
        candidate, self._undo_candidate = self._undo_candidate, None
        if candidate is None or candidate[0] != self._document_epoch:
            return False
        doc = self.require_doc()
        try:
            flags, count = self._undo_state(doc)
        except Exception:
            return False
        if flags & 8 or count != candidate[1]:
            return False
        try:
            self._write(lambda: doc.SendCommand("_.U "), label="请求撤销本批操作")
        finally:
            self._entities.clear()
            self._last_handle = None
            self._text_style_ready = False
        return None

    # ================================================================ 视图/文件
    def zoom_extents(self) -> None:
        self.require_doc()
        self._write(lambda: self.app.ZoomExtents(), label="缩放到全图")

    def regen(self) -> None:
        doc = self.require_doc()
        try:
            self._write(lambda: doc.Regen(_REGEN_ALL), label="重生成图纸")
        except Exception as exc:  # noqa: BLE001 - Regen 失败不影响图元已创建的事实
            logger.debug("Regen 失败: %s", exc)

    def save_as(self, file_path: str, *, overwrite: bool = False) -> str:
        """保存图纸需要保持 CAD 实际文件绑定，不能用临时文件重命名代替 SaveAs。"""
        doc = self.require_doc()
        target = output_path(Path.cwd(), file_path, ".dwg")
        check_output(target, overwrite=overwrite)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CadError(ErrorCode.IO_ERROR, f"无法创建输出目录：{exc}") from exc
        current = self._retry(lambda: doc.FullName, label="核对保存目标")
        if current and Path(current).is_absolute() and Path(current).resolve() == target:
            if not overwrite or self._retry(lambda: doc.ReadOnly, label="检查可写状态"):
                raise CadError(ErrorCode.IO_ERROR, "原图只读或未确认覆盖，请指定新的图纸路径")
            self._write(lambda: doc.Save(), label="保存当前图纸")
        else:
            if target.exists():
                docs = self._retry(lambda: self.app.Documents, label="读取文档集合")
                for opened in self._iter_documents(docs):
                    path = self._required(opened, "FullName", "复核已有文件路径")
                    if path and Path(path).is_absolute() and Path(path).resolve() == target:
                        raise CadError(ErrorCode.IO_ERROR, "目标文件正在本进程打开，拒绝覆盖")
            check_output(target, overwrite=overwrite)
            self._write(lambda: doc.SaveAs(str(target)), label="另存图纸")
        try:
            if Path(doc.FullName).resolve() != target or not doc.Saved or not target.stat().st_size:
                raise ValueError("路径、已保存状态或文件长度不符")
        except Exception as exc:
            raise CadError(
                ErrorCode.IO_ERROR,
                f"保存后无法确认目标文件：{exc}",
                details={"path": str(target), "outcome_unknown": True},
            ) from exc
        return str(target)
