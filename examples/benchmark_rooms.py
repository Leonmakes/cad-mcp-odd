"""Time find_regions on 300 synthetic rooms, excluding CAD, imports and wall creation."""

import json
from statistics import median
from time import perf_counter

from cad_mcp_odd.extensions.geometry import Box
from cad_mcp_odd.extensions.tianzheng.extraction import RoomExtractor, WallBox


def run(nx: int, ny: int):
    horizontal = [WallBox(Box(0, i * 3000 - 100, nx * 3500, i * 3000 + 100)) for i in range(ny + 1)]
    vertical = [WallBox(Box(i * 3500 - 100, 0, i * 3500 + 100, ny * 3000)) for i in range(nx + 1)]
    extractor = RoomExtractor(horizontal + vertical, resolution=50, wall_dilate=0)
    start = perf_counter()
    rooms = extractor.find_regions()
    seconds = perf_counter() - start
    if len(rooms) != nx * ny:
        raise ValueError(f"Expected {nx * ny} rooms, got {len(rooms)}")
    return seconds, round(sum(r.area for r in rooms), 4), extractor.build_grid().shape


def main():
    run(3, 2)
    results = [run(20, 15) for _ in range(3)]
    if len({(r[1], r[2]) for r in results}) != 1:
        raise ValueError("Unstable area or grid")
    times = [r[0] for r in results]
    print(
        json.dumps(
            dict(shape=results[0][2], rooms=300, area=results[0][1], seconds=times, median=median(times))
        )
    )


if __name__ == "__main__":
    main()
