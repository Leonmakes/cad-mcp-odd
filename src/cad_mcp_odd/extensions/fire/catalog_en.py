"""English descriptions for candidate previews with or without a room provider."""

from ...catalog_en import EnglishCatalog


def describe(catalog: EnglishCatalog, *, has_provider: bool) -> None:
    source = (
        "Provide rooms for offline use or omit them to scan a millimetre drawing."
        if has_provider
        else "Explicit rooms are required. Preview works without CAD."
    )
    catalog.tools["suggest_fire_device_layout"] = (
        f"Preview candidate device locations under the selected rules. {source} "
        "Only draw=true adds circles. 2D samples cannot establish compliance. Check the local rules and design."
    )
    catalog.tools["place_fire_devices"] = f"Deprecated alias for suggest_fire_device_layout. {source}"
    catalog.models["ExtractedRoom"] = (
        "A complete room record in mm. Only the name and boundaries are used. Area is recalculated."
    )
    catalog.fields.update(
        {
            "devices": "Device keys from the selected rule file, for example smoke in the bundled example.",
            "rooms": source,
            "polygon": "Outer ring of [x,y] pairs. The closing vertex may be repeated once.",
            "RoomOutline.holes": "Closed inner rings excluded from placement.",
            "ExtractedRoom.holes": "Closed inner rings excluded from placement.",
            "rules_path": "Server-side JSON rules. Overrides CAD_MCP_ODD_FIRE_RULES. The fallback is an example for China.",
            "units": "Input, output and drawing coordinates. Rule distances are in mm and areas in square metres.",
            "skip_small": "Skip small rooms for smoke and heat. Defaults to true only for the bundled rules.",
        }
    )
