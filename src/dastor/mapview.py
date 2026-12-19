"""
The fibre's layout for the viewer's map, read from the spool's inventory.

Everything about the fibre (where it lies, its labels, coupling,
measured columns, and the notes saying how well any of it is known) comes
from the DASCore inventory found in the data directory (`.inventory`);
dastor keeps none of it. The optional layers directory holds only background
drawings (GeoJSON) which describe the ground, not the fibre.
"""

from __future__ import annotations

import json
import logging
import threading
from functools import lru_cache
from pathlib import Path

import dascore as dc
import numpy as np
from dascore.core.inventory import axis_columns
from dascore.core.inventory_loader import find_inventory

log = logging.getLogger(__name__)

# The points of one path sent to the page are thinned to about this many;
# each segment keeps its two ends, so many short segments can exceed it.
MAX_POINTS = 6000
# The largest background layer served, in bytes: the page draws it whole.
MAX_LAYER_BYTES = 30_000_000
# The kinds of GeoJSON geometry the page draws.
DRAWN = {"Point", "MultiPoint", "LineString", "MultiLineString"}
DRAWN |= {"Polygon", "MultiPolygon"}


def load_inventory(directory: Path | None):
    """Return the inventory DASCore finds in a data directory, or None."""
    if directory is None:
        return None
    found = find_inventory(directory)
    return dc.inventory(found) if found is not None else None


def stamp(directory: Path | None) -> tuple:
    """
    Return a value which changes when the inventory's files change.

    It is the newest modification time and the count of the files DASCore
    would read, so an edited, added or removed file shows without a restart.
    """
    try:
        found = find_inventory(directory) if directory is not None else None
        if found is None:
            return ()
        root = Path(found)
        files = [x for x in root.rglob("*") if x.is_file()] if root.is_dir() else []
        times = [x.stat().st_mtime_ns for x in [root, *files]]
        return (str(root), len(times), max(times))
    except Exception:  # an unreadable inventory is reported when it is loaded
        return ("unreadable",)


def _clean(values, digits: int = 7) -> list:
    """Return floats for JSON, with None where a value is not stated."""
    return [None if v != v else round(float(v), digits) for v in values]


def _span(thing) -> list:
    """Return an object's time span as two ISO strings, None for an open end."""
    ends = (thing.time_min, thing.time_max)
    return [None if t is None or str(t) == "NaT" else str(t) for t in ends]


def _distance_map(acquisition, length: float) -> dict:
    """
    Return the acquisition's distance map as two equal lists of control points.

    A single point states an origin, from which one metre recorded is one
    metre of fibre: it is given as a straight line over the path's `length`.
    A map the page cannot follow by straight lines between control points
    (channels only) is left out and said so; the page then draws the fibre
    but links no distance to it.
    """
    dmap = acquisition.distance_map
    if dmap is None:  # the recording's distance is the optical distance
        return {"from": [], "to": []}
    src = list(dmap.acquisition_distance or ())
    dst = list(dmap.optical_distance or ())
    if len(src) == 1 and len(dst) == 1 and length == length:
        reach = max(float(length), 1.0)
        src = [src[0] - reach, src[0] + reach]
        dst = [dst[0] - reach, dst[0] + reach]
    if len(src) < 2 or len(src) != len(dst):
        return {"unmapped": True}
    return {"from": _clean(src, 3), "to": _clean(dst, 3)}


def frame(crs) -> dict:
    """
    Return how the inventory's coordinates are laid on the map.

    Longitude and latitude make a `geographic` frame, which web maps and
    GeoJSON layers share. Anything else (a projected grid, a local x, y, z)
    is a `plane`: its first two axes are drawn as they are, to scale, and
    nothing which is placed by longitude and latitude can be drawn with it.
    `axes` are the indices of the two axes drawn, across then up.
    """
    labels = tuple(crs.coordinate_labels)
    if "longitude" in labels and "latitude" in labels:
        axes = (labels.index("longitude"), labels.index("latitude"))
        return {"kind": "geographic", "axes": axes, "units": "degree", "name": crs.name}
    if len(labels) < 2:
        return {"kind": "none", "axes": (), "units": "", "name": crs.name}
    return {
        "kind": "plane",
        "axes": (0, 1),
        "labels": [labels[0], labels[1]],
        "units": str(crs.units[0]) if crs.units else "",
        "name": crs.name,
    }


def _start(geom) -> float:
    """Return the optical distance a geometry segment starts at."""
    return min(geom.optical_distance, default=np.inf)


def _column(geom, name: str | None, keep) -> np.ndarray:
    """Return the kept control points of a segment's column, NaN if it has none."""
    values = geom.columns.get(name)
    if values is None:
        return np.full(len(keep), np.nan)
    return np.asarray(values, dtype=float)[keep]


def _geometry(path, crs, where: dict) -> dict:
    """
    Return the path's control points, segment by segment.

    The segments are joined end to end in one list, and `breaks` holds the
    index at which each starts: values are never to be interpolated from one
    segment into the next, since a geometry may jump there. `notes` holds
    what the inventory says of each segment (how it was surveyed, say). `x`
    and `y` are
    the two axes the frame draws; any other axis of the CRS (an elevation,
    say) is given with the measured columns, since it can colour the fibre.
    """
    labels = tuple(crs.coordinate_labels)
    drawn = set(where["axes"])
    spare = {i: labels[i] for i in range(len(labels)) if i not in drawn}
    total = sum(len(g.optical_distance) for g in path.geometry)
    step = max(1, -(-total // MAX_POINTS))
    axis_names = {n for g in path.geometry for n in axis_columns(g, crs)}
    names = [n for n in path.geometry_columns() if n not in axis_names]
    columns = {n: {"units": "", "v": []} for n in names}
    for i, label in spare.items():
        units = str(crs.units[i]) if i < len(crs.units) else ""
        columns[label] = {"units": units, "v": []}
    out = {"d": [], "breaks": [], "notes": [], "columns": columns}
    xs, ys = [], []
    for geom in sorted(path.geometry, key=_start):
        dist = np.asarray(geom.optical_distance, dtype=float)
        if not len(dist):
            continue
        keep = np.unique(np.r_[np.arange(0, len(dist), step), len(dist) - 1])
        out["breaks"].append(len(out["d"]))
        out["notes"].append((geom.description or "").strip())
        out["d"] += _clean(dist[keep], 3)
        by_axis = {i: n for n, i in axis_columns(geom, crs).items()}

        def take(name, geom=geom, keep=keep):
            return _column(geom, name, keep)

        if len(drawn) == 2:
            xs += _clean(take(by_axis.get(where["axes"][0])))
            ys += _clean(take(by_axis.get(where["axes"][1])))
        for i, label in spare.items():
            columns[label]["v"] += _clean(take(by_axis.get(i)), 3)
        for name in names:
            columns[name]["v"] += _clean(take(name), 3)
            columns[name]["units"] = columns[name]["units"] or str(
                geom.units.get(name, "")
            )
    for label in spare.values():  # an axis no segment states is no column
        if all(v is None for v in columns[label]["v"]):
            del columns[label]
    if any(v is not None for v in xs) and any(v is not None for v in ys):
        out["x"], out["y"] = xs, ys
    return out


def _overlap(first, second) -> list:
    """Return the time two spans share, as ISO strings; None for an open end."""
    lows = [t for t in (first[0], second[0]) if t is not None]
    highs = [t for t in (first[1], second[1]) if t is not None]
    return [max(lows, default=None), min(highs, default=None)]


def _paths_of(inventory, key: str, acquisition, paths) -> list:
    """
    Return the optical paths an acquisition recorded, in the order of time.

    The inventory is asked where the acquisition was at its own start and at
    the start of each epoch which begins while it runs, so one which runs on
    over a re-laid fibre is put on both layouts, each for its own time.
    """
    low, high = acquisition.time_min, acquisition.time_max
    moments = [low]
    for path in paths:
        start = path.time_min
        if start is None or str(start) == "NaT":
            continue
        after = low is None or str(low) == "NaT" or start > low
        before = high is None or str(high) == "NaT" or start <= high
        if after and before:
            moments.append(start)
    found = []
    for moment in moments:
        try:
            path = inventory.resolve(key, moment).optical_path
        except Exception:  # not placed at this moment
            continue
        if not any(path is x for x in found):
            found.append(path)
    return found


def describe(inventory) -> list[dict]:
    """
    Return every optical path of the inventory, for the page.

    Each has its position, measured columns, labels and coupling along
    optical distance, its notes, and the acquisitions which recorded it. An
    acquisition is put on each path the inventory resolves it to while it
    runs, with the time it spent there, so a fibre re-laid between two epochs
    is not confused with itself. This does not depend on the caller;
    `visible` narrows it.
    """
    crs = inventory.coordinate_reference_system
    where = frame(crs)
    out = []
    for network in inventory.networks:
        for array in network.fiber_arrays:
            entries = {}
            codes = [x.location_code for x in array.optical_paths]
            for path in array.optical_paths:
                about = (
                    path.description,
                    array.description,
                    network.description,
                    inventory.description,
                )
                name = f"{network.code}.{array.code}.{path.location_code}"
                epoch = _span(path)
                if codes.count(path.location_code) > 1:  # one epoch of several
                    name += f"@{epoch[0]}"
                entry = {
                    "id": name,
                    "name": array.name or array.code,
                    "about": " ".join(t.strip() for t in about if t),
                    "epoch": epoch,
                    "length": path.optical_length,
                    "recordings": [],
                    "tracks": {},
                    **_geometry(path, crs, where),
                }
                for label in path.labels:
                    value = "yes" if label.value is None else label.value
                    entry["tracks"].setdefault(label.group, []).append(
                        [label.distance_min, label.distance_max, value]
                    )
                for item in path.coupling:
                    entry["tracks"].setdefault("coupling", []).append(
                        [item.distance_min, item.distance_max, item.coupling_type]
                    )
                entries[id(path)] = entry
                out.append(entry)
            for acq in array.acquisitions:
                key = f"{network.code}.{array.code}.{acq.location_code}.{acq.code}"
                placed = _paths_of(inventory, key, acq, array.optical_paths)
                placed = [x for x in placed if id(x) in entries]
                if not placed:
                    log.warning("the inventory places %s on no optical path", key)
                for path in placed:
                    entry = entries[id(path)]
                    entry["recordings"].append(
                        {
                            "key": key,
                            "about": (acq.description or "").strip(),
                            "time": _overlap(_span(acq), entry["epoch"]),
                            **_distance_map(acq, path.optical_length),
                        }
                    )
    return out


def visible(paths: list[dict], keys: set[str], whole: frozenset[str]) -> list[dict]:
    """
    Return the paths a caller may see, each with the recordings they may read.

    `keys` are the acquisition keys of the rows the caller may read and
    `whole` those all of whose files they may read. The join is the
    acquisition key and nothing else: data whose key the inventory does not
    hold is not on the map. A fibre is shown only through an acquisition seen
    whole, the rule annotation sets follow: its layout says where every file
    was recorded.
    """
    seen = keys & whole
    out = []
    for path in paths:
        recordings = [r for r in path["recordings"] if r["key"] in seen]
        if recordings:
            out.append({**path, "recordings": recordings})
    return out


def _drawings(directory: Path) -> dict[str, Path]:
    """
    Return a directory's GeoJSON files, by name without the ending.

    Only regular files which lie in the directory itself and are small enough
    to draw are taken; a hidden file, a link out of the directory, a link to
    something which is not GeoJSON, or a dangling one, is not.
    """
    root = directory.resolve()
    out = {}
    for path in sorted(directory.glob("*.geojson")):
        if path.name.startswith(".") or not _sendable(path.stem):
            continue
        try:
            real = path.resolve(strict=True)
            small = real.stat().st_size <= MAX_LAYER_BYTES
            inside = real.parent == root and real.suffix == ".geojson"
            if inside and real.is_file() and small:
                out[path.stem] = real
        except OSError:
            continue
    return out


def _sendable(name: str) -> bool:
    """Return True if a file's name is text, which a reply can hold."""
    try:
        name.encode()
    except UnicodeEncodeError:
        log.warning("the layer %r is left out: its name is not UTF-8", name)
        return False
    return True


def layers(directory: Path | None) -> dict[str, dict[str, Path]]:
    """
    Return the files of each background layer in a directory, by region.

    A GeoJSON file is a layer of one file, whose region is the empty string.
    A folder is one layer too, with a file for each region: the page draws
    the one the fibre on show lies in. A file goes before a folder of its
    name; a hidden folder, a link to one, or one with no drawing is no layer.
    """
    if directory is None or not directory.is_dir():
        return {}
    out = {name: {"": path} for name, path in _drawings(directory).items()}
    for folder in directory.iterdir():
        if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
            continue
        if not _sendable(folder.name):
            continue
        if folder.name not in out and (found := _drawings(folder)):
            out[folder.name] = found
    return dict(sorted(out.items()))


def regions(files: dict[str, Path]) -> dict[str, list[float]]:
    """
    Return the extent of each region of a layer, as GeoJSON's `bbox` has it.

    It is west, south, east, north. A region whose file cannot be read, or
    which holds no position, is left out.
    """
    out = {}
    for name, path in files.items():
        try:
            stat = path.stat()
            with _READING:
                box = _extent(path, stat.st_mtime_ns, stat.st_size)
        except OSError as error:  # not kept, as the next request may read it
            log.warning("the layer file %s cannot be read: %r", path, error)
            continue
        if box is not None:
            out[name] = list(box)
    return out


# Two requests at once do not both read every file.
_READING = threading.Lock()


@lru_cache(maxsize=4096)
def _extent(path: Path, mtime_ns: int, size: int) -> tuple[float, ...] | None:
    """Return the extent of a GeoJSON file; its time and size key the cache."""
    text = path.read_bytes()
    try:
        drawing = json.loads(text)
        box = _corners(drawing.get("bbox"))
        if box is None:
            box = _bounds(x.get("geometry") for x in drawing["features"])
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        OverflowError,
        RecursionError,
    ) as error:
        log.warning("the layer file %s cannot be read: %r", path, error)
        return None
    if box is None:
        log.warning("the layer file %s holds no position to place it by", path)
    return box


def _corners(stated) -> tuple[float, ...] | None:
    """Return west, south, east, north of a `bbox`, or None if it states none."""
    if not isinstance(stated, list) or len(stated) not in (4, 6):
        return None
    half = len(stated) // 2  # with heights, the two corners have three values each
    box = (*stated[:2], *stated[half : half + 2])
    if not all(type(v) in (int, float) and np.isfinite(v) for v in box):
        return None
    return tuple(map(float, box))


def _bounds(geometries) -> tuple[float, ...] | None:
    """Return the extent of the geometries which the page draws."""
    west = south = np.inf
    east = north = -np.inf
    stack = [g["coordinates"] for g in geometries if g and g.get("type") in DRAWN]
    while stack:
        item = stack.pop()
        if item and isinstance(item[0], list):
            stack.extend(item)
        elif item:
            lon, lat = item[:2]
            west, east = min(west, lon), max(east, lon)
            south, north = min(south, lat), max(north, lat)
    box = (west, south, east, north)
    return tuple(map(float, box)) if np.isfinite(box).all() else None
