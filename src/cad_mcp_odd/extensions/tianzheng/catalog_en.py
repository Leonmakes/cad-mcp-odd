"""English descriptions for floor selection and extraction."""

from ...catalog_en import EnglishCatalog


def describe(catalog: EnglishCatalog) -> None:
    catalog.tools["extract_rooms"] = (
        "Extract room polygons, holes and area from supported Tianzheng objects in millimetre drawings. "
        "Review plans_detected and plan_bounds before selecting plan_index. Only draw=true writes back. "
        "Incomplete scans prevent drawing."
    )
    catalog.fields.update(
        {
            "plan_index": "Zero-based plan index. Omit to preview the detected groups.",
            "region": "Restrict the drawing scan to [x1,y1,x2,y2] in mm.",
            "resolution": "Raster cell size in mm. Smaller cells cost more time and memory.",
            "wall_dilate": "Wall expansion in mm. Large values can close narrow openings.",
            "ExtractRoomsInput.layer": "Layer for the optional outline and label overlay.",
        }
    )
