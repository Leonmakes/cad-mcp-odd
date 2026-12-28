"""Optional English MCP discovery text, keyed by tool and input model fields.

Schemas come from the same models for every language. This module may change
description strings only. Extension-specific text is owned by its extension.
"""

from __future__ import annotations

from typing import Any

from .tool_spec import ToolSpec

_TOOLS = {
    "cad_connect": "Attach to CAD and return a binding. Set launch_if_absent=false to use an existing instance only. Confirm the process and drawing before editing.",
    "cad_status": "Report the active tool profile, COM availability, worker and connection state. Compare current_target with binding before changing drawings.",
    "cad_bind_session": "Explicitly acknowledge the drawing observed in cad_status.current_target. This cannot switch processes or reconnect a lost host.",
    "command_receipt": "Read the command, timestamps and submission state for a request in this session without waiting on CAD. Verify the actual result separately.",
    "close_document": "Close exactly the bound document once. Requires the full binding and an explicit save or discard decision. Check document_operation_status after a timeout.",
    "reopen_document": "Reopen a confirmed closed file in the same process. Supply the pre-close binding and close_request_id. Use the new binding to verify persisted data.",
    "document_operation_status": "Check a close or reopen request in the current session without submitting another operation.",
    "drawing_snapshot": "Store a local v2 snapshot of model space entities and layers using the complete binding. Review gaps, truncation and unsupported geometry.",
    "diff_snapshots": "Compare two snapshot IDs from this session without CAD. An incomplete capture cannot prove that the drawing stayed unchanged.",
    "cad_batch": "Draw, edit and dimension in one ordered batch. Include op in every item. Check results and handles. An undo request can remain unconfirmed.",
    "send_command": "Send a complete command and responses or AutoLISP once. This can edit drawings and run plugins. Verify effects separately before considering another submission.",
    "command_status": "Read host activity, dialog indicators and document ID. Activity alone cannot distinguish computation from a prompt.",
    "wait_for_idle": "Wait for a continuous idle interval. Verify the command's intended effect independently.",
    "cancel_command": "Request cancellation with two Ctrl+C characters if CAD is active and responsive. Completed edits remain. A blocked host may require manual Esc.",
    "generate_three_view": "Preview front, top and right views of a plate with optional through holes. Only draw=true writes the drawing. Verify the geometry.",
    "generate_support_frame_drawing": "Preview the MSFA-001 assembly and flange detail. Check geometry_warnings, including the default D1 hole interference. Only draw=true writes to CAD.",
    "generate_step_model": "Generate a rectangular plate with through holes and a Python source file. The cad extra enables STEP export. No live drawing is edited.",
    "generate_assembly_step": "Generate a STEP assembly and Python source from explicit box and cylinder dimensions and transforms. The cad extra enables export.",
    "project_step_to_dxf": "Project STEP to front, top and right DXF views and write a Python source file. Install the cad extra for export. Review curves and visibility.",
    "drawing_summary": "Summarize model space contents and drawing metadata. Inspect scan limits and unreadable items before relying on counts.",
    "query_entities": "Inspect model space with optional filters. Start with cursor=0 and follow next_cursor until null, even after an empty page. Check read_error_count and modelspace_changed.",
    "get_entity": "Read an entity by handle in the bound document. Handles belong to one drawing.",
    "open_drawing": "Open a DWG or DXF and return the new binding. Prefer read_only=true for inspection.",
    "new_drawing": "Create and activate a drawing using the default or supplied template. Keep the returned binding.",
    "list_documents": "List open drawings and identify the active one.",
    "activate_document": "Activate a drawing by unique name or index and return its binding. Re-query handles after switching.",
    "capture_view": "Capture a PNG of the drawing area or CAD window. A full window image cannot verify the document. Check entity geometry separately.",
    "zoom_extents": "Fit drawing extents in the active view.",
    "set_current_layer": "Activate a layer for subsequent drawing, creating it if necessary.",
    "save_drawing": "Save As DWG and refresh the binding. Existing files are protected unless overwrite=true.",
    "create_block": "Define a block from existing entities. By default replace the source entities with a reference at the base point.",
    "list_blocks": "List block definitions in the bound drawing.",
    "block_attributes": "Read a block reference's attributes. Supplying values updates the specified tags.",
    "add_attribute_definition": "Add an attribute definition to a block definition.",
    "explode_block": "Explode a block reference into its constituent entities.",
    "plot_to_pdf": "Plot a layout or extents to PDF. Check printer and paper names first. Review the resulting page and layout.",
    "list_layouts": "List layouts in the current drawing.",
    "activate_layout": "Activate a named layout in the bound document.",
    "list_plot_configs": "List the CAD host's plot configurations. Use the installed names.",
    "list_paper_sizes": "List canonical paper sizes for the active or specified plot configuration.",
    "drawing_settings": "Read drawing units and scales. Supply values to update the selected settings.",
    "draw_line": "Draw a line between two points. Use cad_batch for multiple entities.",
    "draw_circle": "Draw a circle using a center and positive radius.",
    "draw_arc": "Draw a circular arc counterclockwise with angles in degrees.",
    "draw_polyline": "Draw an open or closed polyline. Points off the XY plane use a 3D polyline.",
    "draw_rectangle": "Draw one closed polyline from opposite corners.",
    "draw_text": "Insert single-line text. The default font override applies only to labels containing Han characters.",
}

_POINT = "Coordinates [x,y] or [x,y,z]."
_FIELDS = {
    **dict.fromkeys(
        (
            "base_point",
            "center",
            "chord_point",
            "corner1",
            "corner2",
            "end",
            "far_chord_point",
            "point1",
            "point2",
            "points",
            "position",
            "start",
            "vertex",
        ),
        _POINT,
    ),
    "angle": "Angle in degrees, positive counterclockwise.",
    "annotate_dimensions": "Include basic dimensions.",
    "append_enter": "Append one Enter if missing. Existing blank lines are preserved.",
    "area": "Plot the drawing extents or the chosen layout.",
    "assembly_name": "Assembly name used for default output filenames.",
    "associative": "Link the hatch to its boundary.",
    "atomic": "On failure, attempt undo only for an identifiable non-empty group. A null rolled_back value is unconfirmed.",
    "attributes": "Attribute values keyed by tag.",
    "axis": "Cylinder axis before rotation about assembly Z.",
    "backend": "Geometry backend to use for file generation.",
    "base_hole_diameter": "Base mounting hole diameter in mm.",
    "base_hole_edge_x": "Hole offset from the end in mm.",
    "base_hole_edge_y": "Hole offset from the side in mm.",
    "CreateBlockInput.base_point": "Block base point aligned to the insertion point.",
    "base_thickness": "Base plate thickness in mm.",
    "bbox": "Include bounding boxes. Additional host calls are required.",
    "block_name": "Block definition that receives the attribute.",
    "boundary_handles": "Existing closed boundary handles. Supply these or points.",
    "PlotInput.center": "Center the plot on paper where supported.",
    "close_request_id": "ID of the confirmed close request in this session.",
    "color": "ACI index 0–256 or a color name such as red or bylayer.",
    "column_depth": "Column depth in plan in mm.",
    "column_offset": "Column offset from the base end in mm.",
    "column_thickness": "Column plate thickness in mm.",
    "components": "Explicit list of box and cylinder components.",
    "config_name": "Plot configuration name from list_plot_configs.",
    "cursor": "Use 0 for the first page, then next_cursor from the previous page with the same filters and unchanged drawing.",
    "curve_samples": "Samples for projected curves other than lines, circles and circular arcs.",
    "default": "Default attribute value.",
    "delete_source": "Remove the source after mirroring.",
    "diameter": "Hole diameter in mm.",
    "dim_line_point": "Point on the dimension line.",
    "displacement": "Translation vector [dx,dy] or [dx,dy,dz].",
    "distance": "Signed nonzero offset distance.",
    "document_id": "Document ID from the current session.",
    "draw": "Write to the active drawing only when true. Preview by default.",
    "end_angle": "End angle in degrees, counterclockwise.",
    "entity_handles": "Source entity handles for the block definition.",
    "expected_binding": "Pass the last confirmed binding from this session. A full window capture verifies only the cached binding.",
    "expected_document": "Expected active drawing name or full path. A mismatch prevents submission.",
    "factor": "Positive uniform scale factor.",
    "file_path": "File path on the server machine.",
    "SaveInput.file_path": "DWG destination. Omit to use the configured output filename.",
    "PlotInput.file_path": "PDF output path.",
    "fit_to_paper": "Scale to fit the page or retain the layout scale.",
    "flange_diameter": "D1 outside diameter in mm.",
    "flange_hole_circle_radius": "D1 bolt circle radius in mm.",
    "flange_hole_count": "Number of D1 bolt holes.",
    "flange_hole_diameter": "D1 bolt hole diameter in mm.",
    "gap": "Distance between views in mm.",
    "geometry": "Read entity geometry where supported.",
    "handle": "Entity handle in the bound drawing.",
    "height": "Text height in drawing units.",
    "AssemblyComponentInput.height": "Box or cylinder height in mm.",
    "holes": "Circular through holes perpendicular to the plate in mm.",
    "include_bounds": "Capture bounding boxes. Missing extents are reported as gaps.",
    "include_centerlines": "Add centerlines.",
    "include_hidden_lines": "Include hidden edges.",
    "include_special": "Include layout and anonymous blocks.",
    "index": "Document index from list_documents.",
    "invisible": "Hide this attribute.",
    "kind": "Primitive type, box or cylinder.",
    "landscape": "Landscape orientation. Omit to use the layout setting.",
    "launch_if_absent": "Start CAD when no running instance can be attached.",
    "layer": "Target layer, created if missing.",
    "QueryInput.layer": "Return only entities on this layer.",
    "layout": "Layout name. Omit to use the current layout.",
    "length": "Length along the horizontal axis in mm.",
    "limit": "Maximum matching entities returned on this page.",
    "lineweight": "Lineweight in hundredths of a millimeter, e.g. 30 for 0.30 mm.",
    "max_scan": "Maximum model space indices visited per page, including unreadable items.",
    "mode": "Use command for complete input on an idle host. Continuing an interactive prompt with input may fail.",
    "model_name": "Model name used for default output filenames.",
    "name": "Name of the target object.",
    "InsertBlockOp.name": "Block name or path to a DWG to insert.",
    "AssemblyComponentInput.name": "Unique component name in this assembly.",
    "ActivateDocumentInput.name": "Unique drawing name. Use index if ambiguous.",
    "LayerInput.name": "Layer to activate or create.",
    "LayoutInput.name": "Layout to activate.",
    "offset": "Legacy pagination. Skip matching records. Cannot be combined with cursor.",
    "ops": "Ordered operations. Each item must specify op.",
    "origin": "Lower left point of the front view.",
    "AssemblyComponentInput.origin": "Component origin [x,y,z] in assembly coordinates in mm.",
    "output_path": "Destination path. Relative names resolve under the output directory.",
    "overall_height": "Overall height in mm.",
    "overwrite": "Explicitly allow replacing existing output files including any generated source file.",
    "paper_size": "Canonical paper name from list_paper_sizes.",
    "pattern": "Hatch pattern such as SOLID or ANSI31.",
    "projection": "First-angle or third-angle arrangement of the views.",
    "prompt": "Prompt shown at insertion.",
    "radius": "Cylinder radius in mm.",
    "read_only": "Open the drawing in read-only mode.",
    "reference_image_path": "Optional provenance only. Dimensions are never inferred from pixels.",
    "replace_source": "Replace source entities with a block reference.",
    "request_id": "Unique request ID in this session. Deduplication does not survive a server restart.",
    "responses": "With a single-line command, supply responses as one list. Use a final empty string for a final blank line.",
    "rotation": "Rotation in degrees, positive counterclockwise.",
    "rotation_z": "Rotation around assembly Z in degrees.",
    "save_path": "Optional PNG destination. Relative paths resolve under the output directory.",
    "save_policy": "Explicitly save an existing writable file or discard unsaved changes.",
    "scale": "Scale factor.",
    "scope": "Drawing area or entire CAD window. Separate dialogs may be absent.",
    "sentinels": "Map local names to model space handles.",
    "settle_seconds": "Required continuous idle interval in seconds.",
    "shaft_axis_height": "Shaft center height above the base plate in mm.",
    "shaft_diameter": "Shaft diameter in mm.",
    "shaft_length": "Shaft length in mm.",
    "start_angle": "Start angle in degrees from positive X, counterclockwise.",
    "step_path": "Existing STEP or STP input path.",
    "stop_on_error": "Stop on the first failed operation.",
    "tag": "Attribute tag.",
    "template": "Optional DWT template on the CAD host.",
    "text": "Complete command or subsequent input. Use real line breaks for Enter.",
    "text_position": "Dimension text location.",
    "thickness": "Plate thickness in mm.",
    "top_beam_thickness": "Top beam plate thickness in mm.",
    "types": "Filter on entity types, e.g. line, circle, polyline, text, block or dimension.",
    "validate_step": "Read back the STEP file and verify the generated solids.",
    "StepProjectionInput.validate_step": "Read back the exported DXF with ezdxf.",
    "values": "Values to write. Omit to query the current values.",
    "wait": "Observe idle state after submission. SendCommand itself may block even if false.",
    "width": "Width in mm.",
    "write_dxf": "Generate DXF. False still writes the Python source file.",
    "write_step": "Generate STEP. False still writes the Python source file.",
    "x": "Hole center along the plate length in mm.",
    "y": "Hole center along the plate width in mm.",
    "zoom_extents": "Fit drawing extents in the active view.",
    "CaptureInput.zoom_extents": "Fit extents before capturing. Omit to use the configured drawing setting or false for the full window.",
}

_MODELS = {
    "LineOp": "Draw a line.",
    "CircleOp": "Draw a circle.",
    "ArcOp": "Draw a counterclockwise circular arc in degrees.",
    "PolylineOp": "Draw a planar or 3D polyline.",
    "RectangleOp": "Draw one closed rectangular polyline.",
    "TextOp": "Insert single-line text.",
    "HatchOp": "Hatch an existing closed boundary or a supplied polygon.",
    "InsertBlockOp": "Insert a block reference.",
    "MoveOp": "Move an entity.",
    "CopyOp": "Copy and translate an entity.",
    "RotateOp": "Rotate about a base point.",
    "ScaleOp": "Scale uniformly about a base point.",
    "MirrorOp": "Mirror across the axis through two points.",
    "OffsetOp": "Offset an entity and return all resulting handles.",
    "EraseOp": "Erase an entity.",
    "DimAlignedOp": "Dimension parallel to the measured segment.",
    "DimAngularOp": "Add an angular dimension.",
    "DimDiametricOp": "Dimension a diameter between two points on a circle.",
    "DimRadialOp": "Dimension a radius.",
    "DimRotatedOp": "Add a linear dimension at a given angle.",
    "AssemblyComponentInput": "One explicitly dimensioned assembly component.",
    "SupportFrameInput": "Dimensions for an MSFA-001 support frame preview.",
}


class EnglishCatalog:
    def __init__(self, modules: tuple[str, ...]):
        self.tools = _TOOLS.copy()
        self.fields = _FIELDS.copy()
        self.models = _MODELS.copy()
        if modules:
            from .extensions import add_english_help

            add_english_help(self, modules)

    def describe(self, spec: ToolSpec, schema: dict[str, Any]) -> str:
        self._translate(schema)
        return self.tools[spec.name]

    def _translate(self, value: Any, model: str = "", field: str = "") -> None:
        if isinstance(value, list):
            for child in value:
                self._translate(child, model, field)
            return
        if not isinstance(value, dict):
            return
        if "properties" in value:
            model = value.get("title", model)
        if "description" in value:
            if "const" in value and "default" in value:
                value["description"] = "Fixed in read-only mode."
            elif field:
                value["description"] = self.fields.get(
                    f"{model}.{field}", self.fields.get(field, value["description"])
                )
            else:
                value["description"] = self.models.get(model, value["description"])
        for key, child in value.items():
            if key == "properties":
                for name, prop in child.items():
                    self._translate(prop, model, name)
            elif key == "$defs":
                for definition in child.values():
                    self._translate(definition)
            elif key in {"allOf", "oneOf", "anyOf", "items", "additionalProperties", "prefixItems"}:
                self._translate(child, model, field)
