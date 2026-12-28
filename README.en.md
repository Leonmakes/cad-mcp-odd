# CAD-MCP-ODD 0.2.0

[中文说明](README.md) · [English client profile](examples/mcp.en.json) · [Offline room example](examples/fire_preview.py)

A local stdio MCP server for drawing inspection, batch editing, commands, plots and offline geometry. Live drawing operations target Windows CAD hosts through COM. Check your host version on a disposable drawing before using it on a project.

**The default catalog contains only the 47 general tools.** Neither regional extension loads at startup unless you request it. The basic installation needs no NumPy, SciPy, build123d or Tianzheng installation.

## Choose a profile

| CLI argument | Normal | Read-only | What it adds |
| --- | ---: | ---: | --- |
| `--modules core` or omit | 47 | 22 | General tools |
| `--modules fire` | 49 | 24 | Offline room outlines and candidate placement, including one legacy alias |
| `--modules tianzheng` | 48 | 23 | Room extraction from supported Tianzheng drawing objects |
| `--modules all` | 50 | 25 | Both extensions and direct drawing-to-preview input |

The same wheel includes both extensions. Installing extras makes dependencies available. Enabling modules selects the tools to publish. `--read-only` is a separate opt-in policy enforced by the server. It permits local evidence snapshots and offline previews and prevents launching, switching, zooming, editing and sending commands to CAD.

## Install and inspect

Python 3.11+ is required. These commands use the source folder and Python 3.12 on Windows.

```powershell
py -3.12 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -e .
& $python -m cad_mcp_odd --version
& $python -m cad_mcp_odd --tool-language en --list-tools
& $python -m cad_mcp_odd --tool-language en --modules fire --read-only --list-tools
```

For Tianzheng extraction install `".[tianzheng]"` with pip from this directory, then select `--modules tianzheng` or `--modules all`. The CAD host must also understand those objects. Install `".[cad]"` for actual STEP and DXF exports. Install `".[dev,tianzheng,cad]"` for all tests.

Pass the absolute path to your environment's Python executable to the client. Restart the MCP server after a profile change. An example for inspecting an already running host follows.

```json
{
  "mcpServers": {
    "cad": {
      "command": "C:\\cad-mcp-odd\\.venv\\Scripts\\python.exe",
      "args": ["-m", "cad_mcp_odd", "--modules", "core", "--tool-language", "en", "--read-only"]
    }
  }
}
```

`--tool-language en` selects English server instructions and tool and field descriptions. Default discovery text is Chinese. Field names, defaults and access checks are the same in both modes. Some runtime errors, layer names and domain warnings remain in Chinese. Use the drawing's own font style for all labels by setting `cad.text_style.mode` to `drawing`. The default `auto` uses the configured override only for labels containing Han characters.

An explicit `--config` JSON file can set `"modules":["fire"]`, `"tool_language":"en"` and `"read_only":true`. Environment variables `CAD_MCP_ODD_MODULES`, `CAD_MCP_ODD_TOOL_LANGUAGE` and `CAD_MCP_ODD_READ_ONLY` override these settings. CLI options take priority. Use `--modules core` to clear an inherited selection. See [configuration](config.example.json) for the remaining fields.

## Use local rules without Tianzheng

```powershell
& $python .\examples\fire_preview.py
```

This runs a real read-only stdio session with [synthetic rooms](examples/fire_rooms.json) and [demonstration rules](examples/fire_rules_demo.json). The 8 m by 6 m room has a 2 m by 2 m opening, leaving 44 m² and two example candidates. It needs no CAD process.

In the `fire` profile supply `rooms` to `suggest_fire_device_layout`. Each room has a `polygon` of [x,y] pairs and optional `holes` and `name`. With `all` you may instead omit `rooms` to scan a millimetre drawing. Keep scan options separate from explicit room inputs.

- Choose `units` from `mm`, `m`, `in` or `ft`. Returned coordinates, wall clearance and optional drawing symbols use that unit. Check that the target drawing uses the same units. Rule distances always use millimetres and areas always use square metres. Complete records from `extract_rooms` must stay in millimetres.
- Select local JSON with `rules_path` or `CAD_MCP_ODD_FIRE_RULES`. An explicit path takes priority. The fallback is a China-specific example. Copy and review a separate file for your region. Device keys, labels and positive `protect_radius` values are required. Custom rules keep small rooms by default. Optional drawing uses `AI-Fire-Candidate-` layers for custom rules.
- Check `rules_origin`, `scan_complete`, `missing_constraints`, `unverified_rule_fields`, room counts and warnings. `coverage_2d` reports sampled points in the processed rooms. The result always has `compliance_verified=false`. Have a qualified local professional verify the complete design, including structure, ceilings, airflow, compartments and escape routes.
- Both extensions preview by default. Only `draw=true` writes to CAD. `place_fire_devices` is the deprecated alias.

## Use the CAD tools

1. Check `cad_status` for the active profile, revision and COM availability. Call `cad_connect` with `{"launch_if_absent":false}` to attach only. In writable mode an explicit `cad_connect` with omitted arguments can start CAD.
2. Verify the process, drawing path and window. Pass the entire returned `binding` as `expected_binding` wherever accepted. Refresh after switching, reopening or saving under a new name.
3. Start `query_entities` at `cursor=0` and follow `next_cursor` until null, including empty pages. Keep filters and drawing fixed. Inspect every page for read failures or model space changes. Handle values are specific to one drawing.
4. For batch edits include `op` in each item. Check individual results. Undo groups do not guarantee rollback. If `outcome_unknown` is true, inspect the original drawing before any further operation. Never automatically replay an uncertain write.
5. A command receipt or an idle host cannot prove the requested change. Inspect geometry or compare complete snapshots. Commands can invoke plugins or AutoLISP. Use trusted local clients and protect logs, screenshots, snapshots and command journals.
6. Outputs default to no overwrite. Relative destinations stay under the configured output directory. Explicit absolute paths are supported. STEP and DXF source-only modes still write Python source files.

For offline validation run `python -m pytest -q` in the development environment. The test suite uses simulated host objects, real MCP transport and optional local modelling libraries. Test with your actual CAD host separately.
