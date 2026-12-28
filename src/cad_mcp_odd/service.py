"""组合图纸操作与离线几何计算。CAD 调用通过会话分派到同一 STA 线程。"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from . import blocks as blocks_mod
from . import capture as capture_mod
from . import publish as publish_mod
from .assembly_backend import (
    AssemblyBox,
    AssemblyComponent,
    AssemblyCylinder,
    AssemblyRequest,
)
from .assembly_backend import generate_assembly_step as generate_assembly_step_artifact
from .commands import CommandSession
from .config import AppConfig
from .errors import CadError, ErrorCode
from .mechanical import HoleSpec, PartSpec, ThreeViewPlan, build_three_view_plan
from .ops import _Op, execute_ops
from .outputs import check_output, staged_output
from .outputs import output_path as resolve_output
from .session import CadSession, pinned
from .snapshots import SnapshotStore, snapshot_document
from .step_backend import StepHole, StepModelRequest
from .step_backend import generate_step_model as generate_step_artifact
from .step_projection import StepProjectionRequest
from .step_projection import generate_step_projection as generate_step_projection_artifact
from .support_frame import SupportFramePlan, SupportFrameSpec, build_support_frame_plan

logger = logging.getLogger(__name__)


class CadService(CadSession):
    """组合绘图、查询、发布和离线建模。只有 CAD 相关工作进入 STA。"""

    def __init__(self, config: AppConfig) -> None:
        super().__init__(config)
        self.commands = CommandSession(self)
        self.snapshots = SnapshotStore(config.output.directory, self.session_id)

    # ---------------------------------------------------------------- 文档
    @pinned
    async def send_command(self, **kwargs: Any) -> dict[str, Any]:
        self._require_writable("send_command")
        return await self.commands.send(**kwargs)

    @pinned
    async def command_status(self, request_id: str | None = None) -> dict[str, Any]:
        return await self.commands.state(request_id=request_id)

    async def command_receipt(self, request_id: str) -> dict[str, Any]:
        return self.commands.receipt(request_id)

    @pinned
    async def wait_for_idle(self, **kwargs: Any) -> dict[str, Any]:
        return await self.commands.wait_idle(**kwargs)

    @pinned
    async def cancel_command(self, **kwargs: Any) -> dict[str, Any]:
        self._require_writable("cancel_command")
        result = await self.commands.send(text="", mode="cancel", append_enter=False, **kwargs)
        result["cancellation_succeeded"] = None
        result["recovery_required"] = not result.get("ok", False)
        result["recovery_hint"] = (
            "提交/空闲都不证明取消分支成功；结合取消前后实体断言。若COM阻塞，先command_receipt和整窗截图，"
            "停止自动写入；核对原窗口后人工Esc，再确认空闲及图纸状态。不要重发原命令。"
        )
        return result

    async def close_document(
        self, *, expected_binding: dict[str, Any], save_policy: str, request_id: str
    ) -> dict[str, Any]:
        return await self.documents.close(
            expected_binding=expected_binding, save_policy=save_policy, request_id=request_id
        )

    async def reopen_document(
        self,
        *,
        expected_binding: dict[str, Any],
        close_request_id: str,
        request_id: str,
        read_only: bool = True,
    ) -> dict[str, Any]:
        return await self.documents.reopen(
            expected_binding=expected_binding,
            close_request_id=close_request_id,
            request_id=request_id,
            read_only=read_only,
        )

    async def document_operation_status(self, request_id: str) -> dict[str, Any]:
        return self.documents.status(request_id)

    async def drawing_snapshot(
        self,
        *,
        sentinels: dict[str, str] | None = None,
        include_bounds: bool = True,
        max_entities: int = 5000,
        max_vertices: int = 4096,
    ) -> dict[str, Any]:
        def work():
            doc = self.controller.require_doc()
            self.documents._idle(doc)
            result = snapshot_document(
                doc,
                sentinels=sentinels,
                include_bounds=include_bounds,
                max_entities=max_entities,
                max_vertices=max_vertices,
            )
            self.documents._idle(doc)
            return result

        result = await self._on_document(work, label="读取结构化图纸快照")
        result["document_key"] = self.documents.document_key(result["binding"])
        return await asyncio.to_thread(self.snapshots.save, result)

    async def diff_snapshots(
        self, before_id: str, after_id: str, *, tolerance: float = 0, max_changes: int = 200
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.snapshots.compare, before_id, after_id, tolerance=tolerance, max_changes=max_changes
        )

    async def open_drawing(self, file_path: str, *, read_only: bool = False) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return self.controller.open_drawing(file_path, read_only=read_only)

        # 打开大图纸可能很慢
        timeout = self.config.cad.call_timeout * 3
        return await self._on_document(
            _work, label="打开图纸", timeout=timeout, side_effects=True, document_transition=True
        )

    async def new_drawing(self, template: str | None = None) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return self.controller.new_drawing(template)

        return await self._on_document(_work, label="新建图纸", side_effects=True, document_transition=True)

    async def list_documents(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return {"documents": self.controller.list_documents()}

        return await self._on_document(_work, label="列出文档")

    async def activate_document(self, name: str | None = None, index: int | None = None) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return self.controller.activate_document(name, index)

        return await self._on_document(
            _work,
            label=f"切换到 {name if name else f'#{index}'}",
            side_effects=True,
            document_transition=True,
        )

    # ---------------------------------------------------------------- 查询
    async def query_entities(self, **kwargs: Any) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return self.controller.query_entities(**kwargs)

        return await self._on_document(_work, label="查询实体")

    async def get_entity(self, handle: str) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return self.controller.entity_info(handle)

        return await self._on_document(_work, label=f"读取实体 {handle}")

    async def drawing_summary(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return self.controller.drawing_summary()

        # 大图纸要遍历全部实体
        return await self._on_document(_work, label="图纸概览", timeout=self.config.cad.call_timeout * 3)

    # ---------------------------------------------------------------- 图块
    async def create_block(
        self,
        name: str,
        base_point: Sequence[float],
        entity_handles: Sequence[str],
        *,
        replace_source: bool = True,
    ) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            self.controller.start_undo_mark()
            try:
                return blocks_mod.create_block(
                    self.controller,
                    name,
                    base_point,
                    entity_handles,
                    replace_source=replace_source,
                )
            finally:
                self.controller.end_undo_mark()

        return await self._on_document(_work, label=f"创建块 {name}", side_effects=True)

    async def list_blocks(self, *, include_special: bool = False) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return {"blocks": blocks_mod.list_blocks(self.controller, include_special=include_special)}

        return await self._on_document(_work, label="列出块")

    async def block_attributes(self, handle: str, values: dict[str, str] | None = None) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            if values:
                return blocks_mod.set_block_attributes(self.controller, handle, values)
            return blocks_mod.get_block_attributes(self.controller, handle)

        return await self._on_document(_work, label="块属性", side_effects=bool(values))

    async def add_attribute_definition(self, **kwargs: Any) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return blocks_mod.add_attribute_definition(self.controller, **kwargs)

        return await self._on_document(_work, label="添加块属性定义", side_effects=True)

    async def explode_block(self, handle: str) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            self.controller.start_undo_mark()
            try:
                return blocks_mod.explode_block(self.controller, handle)
            finally:
                self.controller.end_undo_mark()

        return await self._on_document(_work, label="炸开块", side_effects=True)

    # ---------------------------------------------------------------- 出图
    async def list_layouts(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return {"layouts": publish_mod.list_layouts(self.controller)}

        return await self._on_document(_work, label="列出布局")

    async def activate_layout(self, name: str) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return publish_mod.activate_layout(self.controller, name)

        return await self._on_document(_work, label=f"切换布局 {name}", side_effects=True)

    async def plot_to_pdf(self, file_path: str, *, overwrite: bool = False, **kwargs: Any) -> dict[str, Any]:
        self._require_writable("plot_to_pdf")
        target = resolve_output(self.config.output.directory, file_path, ".pdf")
        check_output(target, overwrite=overwrite)

        def _work() -> dict[str, Any]:
            return publish_mod.plot_to_pdf(self.controller, str(target), overwrite=overwrite, **kwargs)

        # 打印是重操作，尤其大图纸
        return await self._on_document(
            _work,
            label="打印 PDF",
            timeout=self.config.cad.call_timeout * 4,
            side_effects=True,
        )

    async def list_plot_configs(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return publish_mod.list_plot_configs(self.controller)

        return await self._on_document(_work, label="列出打印设备")

    async def list_paper_sizes(self, config_name: str | None = None) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return publish_mod.list_paper_sizes(self.controller, config_name)

        return await self._on_document(_work, label="列出图纸尺寸", side_effects=config_name is not None)

    async def drawing_settings(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            if values:
                return publish_mod.set_drawing_settings(self.controller, **values)
            return publish_mod.get_drawing_settings(self.controller)

        return await self._on_document(_work, label="图纸设置", side_effects=bool(values))

    # ---------------------------------------------------------------- 绘图
    async def run_ops(
        self,
        ops: Sequence[_Op],
        *,
        atomic: bool = True,
        stop_on_error: bool = True,
        zoom_extents: bool = False,
    ) -> dict[str, Any]:
        """一次提交跑完整批操作——批量绘图只有 1 次线程往返。"""

        def _work() -> dict[str, Any]:
            return execute_ops(
                self.controller,
                ops,
                atomic=atomic,
                stop_on_error=stop_on_error,
                regen=True,
                zoom_extents=zoom_extents,
            )

        if not ops:
            raise CadError(ErrorCode.INVALID_ARGS, "操作列表为空")
        label = f"批量操作({len(ops)} 项)" if len(ops) > 1 else f"执行 {ops[0].op}"
        return await self._on_document(_work, label=label, side_effects=True)

    async def generate_three_view(
        self,
        *,
        length: float,
        width: float,
        thickness: float,
        holes: Sequence[dict[str, float]] = (),
        projection: str = "first_angle",
        origin: Sequence[float] = (0.0, 0.0),
        gap: float = 20.0,
        include_hidden_lines: bool = True,
        include_centerlines: bool = True,
        annotate_dimensions: bool = False,
        draw: bool = False,
        zoom_extents: bool = False,
        layer_prefix: str = "AI-机械-三视图",
    ) -> dict[str, Any]:
        """把已确认尺寸生成三视图计划；可选一次性画入当前 CAD。"""
        if len(origin) < 2:
            raise ValueError("origin 至少需要 [x, y]")
        spec = PartSpec(
            length=length,
            width=width,
            thickness=thickness,
            holes=tuple(
                HoleSpec(
                    x=float(hole["x"]),
                    y=float(hole["y"]),
                    diameter=float(hole["diameter"]),
                )
                for hole in holes
            ),
            projection=projection,  # type: ignore[arg-type]
            origin=(float(origin[0]), float(origin[1])),
            gap=gap,
            include_hidden_lines=include_hidden_lines,
            include_centerlines=include_centerlines,
            annotate_dimensions=annotate_dimensions,
            layer_prefix=layer_prefix,
        )
        return await self._render_plan(build_three_view_plan(spec), draw, zoom_extents)

    async def generate_support_frame_drawing(
        self,
        *,
        length: float = 1200.0,
        width: float = 650.0,
        base_thickness: float = 12.0,
        overall_height: float = 880.0,
        shaft_diameter: float = 60.0,
        shaft_axis_height: float = 180.0,
        shaft_length: float = 490.0,
        column_thickness: float = 12.0,
        column_depth: float = 200.0,
        column_offset: float = 90.0,
        top_beam_thickness: float = 12.0,
        base_hole_diameter: float = 28.0,
        base_hole_edge_x: float = 90.0,
        base_hole_edge_y: float = 245.0,
        flange_diameter: float = 90.0,
        flange_hole_diameter: float = 18.0,
        flange_hole_count: int = 8,
        flange_hole_circle_radius: float = 32.0,
        origin: Sequence[float] = (0.0, 0.0),
        gap: float = 180.0,
        annotate_dimensions: bool = True,
        draw: bool = False,
        zoom_extents: bool = False,
        layer_prefix: str = "AI-MSFA-001",
    ) -> dict[str, Any]:
        """生成 MSFA-001 风格支架图；默认只返回候选计划，不修改 CAD。"""
        if len(origin) < 2:
            raise ValueError("origin 至少需要 [x, y]")
        spec = SupportFrameSpec(
            length=length,
            width=width,
            base_thickness=base_thickness,
            overall_height=overall_height,
            shaft_diameter=shaft_diameter,
            shaft_axis_height=shaft_axis_height,
            shaft_length=shaft_length,
            column_thickness=column_thickness,
            column_depth=column_depth,
            column_offset=column_offset,
            top_beam_thickness=top_beam_thickness,
            base_hole_diameter=base_hole_diameter,
            base_hole_edge_x=base_hole_edge_x,
            base_hole_edge_y=base_hole_edge_y,
            flange_diameter=flange_diameter,
            flange_hole_diameter=flange_hole_diameter,
            flange_hole_count=flange_hole_count,
            flange_hole_circle_radius=flange_hole_circle_radius,
            origin=(float(origin[0]), float(origin[1])),
            gap=gap,
            annotate_dimensions=annotate_dimensions,
            layer_prefix=layer_prefix,
        )
        return await self._render_plan(build_support_frame_plan(spec), draw, zoom_extents)

    async def _render_plan(
        self,
        plan: ThreeViewPlan | SupportFramePlan,
        draw: bool,
        zoom_extents: bool,
    ) -> dict[str, Any]:
        payload = plan.to_dict()
        if not draw:
            return {**payload, "drawn": False, "draw_result": None}

        result = await self.run_ops(plan.ops, atomic=True, stop_on_error=True, zoom_extents=zoom_extents)
        ok = result.get("ok") is True
        payload.update(
            ok=ok,
            drawn=ok,
            status="drawn" if ok else "draw_failed",
            draw_result=result,
            binding=result.get("binding"),
        )
        if not ok:
            payload["error"] = (
                result.get("error")
                or CadError(ErrorCode.BATCH_FAILED, "候选图未完整绘制，请核对 draw_result 和图纸").to_dict()
            )
        return payload

    async def generate_step_model(
        self,
        *,
        model_name: str,
        length: float,
        width: float,
        thickness: float,
        holes: Sequence[dict[str, float]] = (),
        backend: str = "auto",
        output_path: str | None = None,
        output_dir: str | Path | None = None,
        write_step: bool = True,
        overwrite: bool = False,
        validate: bool = True,
        reference_image_path: str | None = None,
    ) -> dict[str, Any]:
        """通过 STEP-first 参数化后端生成模型；不需要连接 CAD。"""
        self._require_writable("写入建模文件或脚本")
        request = StepModelRequest(
            model_name=model_name,
            length=length,
            width=width,
            thickness=thickness,
            holes=tuple(
                StepHole(
                    x=float(hole["x"]),
                    y=float(hole["y"]),
                    diameter=float(hole["diameter"]),
                )
                for hole in holes
            ),
            output_dir=Path(output_dir or self.config.output.directory),
            output_path=Path(output_path) if output_path else None,
            backend=backend,
            write_step=write_step,
            overwrite=overwrite,
            validate=validate,
            reference_image_path=reference_image_path,
        )
        # 几何内核和子进程都可能阻塞；不能占用 MCP 事件循环。
        return await asyncio.to_thread(generate_step_artifact, request)

    async def generate_assembly_step(
        self,
        *,
        assembly_name: str,
        components: Sequence[dict[str, Any]],
        backend: str = "auto",
        output_path: str | None = None,
        output_dir: str | Path | None = None,
        write_step: bool = True,
        overwrite: bool = False,
        validate: bool = True,
        reference_image_path: str | None = None,
    ) -> dict[str, Any]:
        """生成显式参数化装配体；不需要连接 CAD。"""
        parsed_components: list[AssemblyComponent] = []
        for component in components:
            kind = str(component.get("kind", ""))
            origin_values = component.get("origin", ())
            if len(origin_values) != 3:
                raise CadError(
                    ErrorCode.INVALID_ARGS,
                    f"构件 {component.get('name', '<unknown>')} 的 origin 必须有 3 个坐标",
                    hint="origin 格式为 [x, y, z]，单位为 mm。",
                )
            x, y, z = (float(value) for value in origin_values)
            name = str(component.get("name", ""))
            rotation = float(component.get("rotation_z", 0.0))
            if kind == "box":
                parsed_components.append(
                    AssemblyBox(
                        name=name,
                        origin=(x, y, z),
                        rotation_z=rotation,
                        length=float(component["length"]),
                        width=float(component["width"]),
                        height=float(component["height"]),
                    )
                )
            elif kind == "cylinder":
                parsed_components.append(
                    AssemblyCylinder(
                        name=name,
                        origin=(x, y, z),
                        rotation_z=rotation,
                        radius=float(component["radius"]),
                        height=float(component["height"]),
                        axis=str(component.get("axis", "z")),
                    )
                )
            else:
                raise CadError(
                    ErrorCode.INVALID_ARGS,
                    f"不支持的构件类型: {kind!r}",
                    hint="当前支持 kind='box' 或 kind='cylinder'。",
                )

        self._require_writable("写入建模文件或脚本")
        request = AssemblyRequest(
            assembly_name=assembly_name,
            components=tuple(parsed_components),
            output_dir=Path(output_dir or self.config.output.directory),
            output_path=Path(output_path) if output_path else None,
            backend=backend,
            write_step=write_step,
            overwrite=overwrite,
            validate=validate,
            reference_image_path=reference_image_path,
        )
        # 几何内核和子进程都可能阻塞；不能占用 MCP 事件循环。
        return await asyncio.to_thread(generate_assembly_step_artifact, request)

    async def project_step_to_dxf(
        self,
        *,
        step_path: str,
        projection: str = "first_angle",
        scale: float = 1.0,
        gap: float = 20.0,
        include_hidden_lines: bool = True,
        curve_samples: int = 24,
        backend: str = "auto",
        output_path: str | None = None,
        output_dir: str | Path | None = None,
        write_dxf: bool = True,
        overwrite: bool = False,
        validate: bool = True,
        reference_image_path: str | None = None,
    ) -> dict[str, Any]:
        """把既有 STEP 正投影为 DXF；不需要连接 CAD。"""
        self._require_writable("写入建模文件或脚本")
        request = StepProjectionRequest(
            step_path=Path(step_path),
            output_dir=Path(output_dir or self.config.output.directory),
            output_path=Path(output_path) if output_path else None,
            projection=projection,  # type: ignore[arg-type]
            scale=scale,
            gap=gap,
            include_hidden_lines=include_hidden_lines,
            curve_samples=curve_samples,
            backend=backend,
            write_dxf=write_dxf,
            overwrite=overwrite,
            validate=validate,
            reference_image_path=reference_image_path,
        )
        return await asyncio.to_thread(generate_step_projection_artifact, request)

    # ---------------------------------------------------------------- 视图
    @pinned
    async def capture_view(
        self,
        *,
        zoom_extents: bool | None = None,
        scope: str | None = None,
        save_path: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        if self.config.read_only:
            if zoom_extents or save_path:
                self._require_writable("截图缩放或另存")
            zoom_extents = False
        cfg = self.config.capture
        if scope is not None:
            if scope not in {"drawing", "window"}:
                raise CadError(ErrorCode.INVALID_ARGS, "scope 必须是 drawing 或 window")
            cfg = cfg.model_copy(update={"scope": scope})
        # Full-window evidence must preserve the test's view by default.
        if zoom_extents is None and cfg.scope == "window":
            zoom_extents = False
        if zoom_extents is not None:
            cfg = cfg.model_copy(update={"zoom_extents_first": zoom_extents})

        target = None
        if save_path:
            target = resolve_output(self.config.output.directory, save_path, ".png")
            check_output(target, overwrite=overwrite)

        def _work() -> dict[str, Any]:
            return capture_mod.capture(self.controller, cfg)

        if cfg.scope == "window" and not cfg.zoom_extents_first:
            requested = self._request_binding.get()
            if requested is not None and self._binding is not None:
                self._assert_target(requested, self._binding)
            if self._window_target is None:
                if not self.controller.is_running():
                    await self.connect(launch_if_absent=False)
                else:
                    self._window_target = await self._on_document(
                        lambda: capture_mod.window_target(self.controller),
                        label="读取截图窗口",
                        timeout=5,
                    )
            if self._window_target is None:
                raise CadError(ErrorCode.CAPTURE_FAILED, "无法绑定 CAD 截图窗口")
            capture_binding = deepcopy(self._binding)
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(capture_mod.capture_window_target, self._window_target, cfg), 15
                )
            except TimeoutError as exc:
                raise CadError(ErrorCode.CAPTURE_FAILED, "CAD 窗口截图超过 15 秒，未保存文件") from exc
            result["binding"] = capture_binding
            result["binding_note"] = "缓存的绑定；整窗截图仅验证窗口/进程，不验证当前文档"
        else:
            result = await self._on_document(_work, label="截取视图", side_effects=cfg.zoom_extents_first)
            result["document_verified"] = cfg.scope == "drawing"
        if target is not None:

            def save_png():
                with staged_output(target, overwrite=overwrite) as staged:
                    staged.write_bytes(base64.b64decode(result["data"], validate=True))

            await asyncio.to_thread(save_png)
            result["saved_path"] = str(target)
        return result

    async def zoom_extents(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            self.controller.zoom_extents()
            return {"zoomed": True}

        return await self._on_document(_work, label="缩放到全图", side_effects=True)

    # ---------------------------------------------------------------- 图层/文件
    async def set_current_layer(self, name: str) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            return {"active_layer": self.controller.set_current_layer(name)}

        return await self._on_document(_work, label=f"切换图层 {name}", side_effects=True)

    async def save_drawing(self, file_path: str | None = None, *, overwrite: bool = False) -> dict[str, Any]:
        self._require_writable("save_drawing")
        out = self.config.output
        target = resolve_output(out.directory, file_path or out.default_filename, ".dwg")
        check_output(target, overwrite=overwrite)

        def _work() -> dict[str, Any]:
            return {"path": self.controller.save_as(str(target), overwrite=overwrite)}

        return await self._on_document(_work, label="保存图纸", side_effects=True, allow_rename=True)
