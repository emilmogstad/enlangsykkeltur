"""Preserve unambiguous manual sections and fill the remaining route with suggestions."""

import logging

import numpy as np
import pandas as pd

from .data_handler import SEGMENT_COLUMNS
from .smoothing import EARTH_RADIUS_M, haversine_m

MATCH_METRES = 100
SAMPLE_METRES = 50
PROGRESS_WINDOW = 0.05
REVIEW_COLUMNS = ["risk_comment", "manual_risk"]
log = logging.getLogger("worker")


def _line(points):
    frame = pd.DataFrame(points)
    if not {"route_order", "lat", "lon"}.issubset(frame.columns):
        raise ValueError("Preservation requires route point orders and coordinates.")
    frame = frame.sort_values("route_order")
    values = frame[["route_order", "lat", "lon"]].to_numpy(dtype=float)
    if len(values) < 2 or not np.isfinite(values).all() or (np.diff(values[:, 0]) <= 0).any():
        raise ValueError("Preservation requires at least two finite, uniquely ordered route points.")
    if (np.abs(values[:, 1]) > 90).any() or (np.abs(values[:, 2]) > 180).any():
        raise ValueError("Preservation coordinates are outside latitude/longitude bounds.")
    distances = np.r_[0.0, np.cumsum(haversine_m(
        values[:-1, 1], values[:-1, 2], values[1:, 1], values[1:, 2]))]
    if distances[-1] <= 0:
        raise ValueError("Cannot preserve segments on a route with no geographic length.")
    return values, distances


def route_anchors(points):
    values, distances = _line(points)
    return [
        {"route_order": int(order), "lat": float(lat), "lon": float(lon), "progress": float(progress)}
        for (order, lat, lon), progress in zip(values, distances / distances[-1])
    ]


def snapshot_segments(segments, points):
    """Keep the effective layout and the old geometry before the worker replaces any points."""
    if segments.empty:
        return []
    values, distances = _line(points)
    saved = segments.sort_values("start_route_order").astype(object)
    rows = saved.where(saved.notna(), None).to_dict("records")
    for row in rows:
        order = float(row["start_route_order"])
        if not values[0, 0] <= order < values[-1, 0]:
            raise ValueError("A saved segment starts outside the old route.")
        row.update(
            lat=float(np.interp(order, values[:, 0], values[:, 1])),
            lon=float(np.interp(order, values[:, 0], values[:, 2])),
            progress=float(np.interp(order, values[:, 0], distances) / distances[-1]),
            is_start=bool(order == values[0, 0]),
        )
    rows[0]["route_points"] = [
        {"route_order": int(order), "lat": float(lat), "lon": float(lon)}
        for order, lat, lon in values
    ]
    return rows


def _section(line, start, end):
    values, _ = line
    interior = values[(values[:, 0] > start) & (values[:, 0] < end)]
    endpoints = [
        [order, np.interp(order, values[:, 0], values[:, 1]), np.interp(order, values[:, 0], values[:, 2])]
        for order in (start, end)
    ]
    return _line(pd.DataFrame(np.vstack([endpoints[0], interior, endpoints[1]]),
                              columns=["route_order", "lat", "lon"]))


def _match_boundary(old, new, order):
    old_values, old_distances = old
    values, distances = new
    lat = np.interp(order, old_values[:, 0], old_values[:, 1])
    lon = np.interp(order, old_values[:, 0], old_values[:, 2])
    if order in (old_values[0, 0], old_values[-1, 0]):
        index = 0 if order == old_values[0, 0] else -1
        return float(values[index, 0]) if haversine_m(lat, lon, *values[index, 1:]) <= MATCH_METRES else None

    progress = np.interp(order, old_values[:, 0], old_distances) / old_distances[-1]
    # Project onto edges, rather than snapping to vertices; GPX sampling density may have changed.
    x = np.radians(values[:, 2] - lon) * EARTH_RADIUS_M * np.cos(np.radians(lat))
    y = np.radians(values[:, 1] - lat) * EARTH_RADIUS_M
    dx, dy = np.diff(x), np.diff(y)
    squared = dx * dx + dy * dy
    fraction = np.divide(-(x[:-1] * dx + y[:-1] * dy), squared,
                         out=np.zeros_like(squared), where=squared > 0).clip(0, 1)
    along = distances[:-1] + fraction * np.diff(distances)
    metres = np.hypot(x[:-1] + fraction * dx, y[:-1] + fraction * dy)
    candidates = np.flatnonzero(np.abs(along / distances[-1] - progress) <= PROGRESS_WINDOW)
    if not len(candidates):
        return None
    best = candidates[np.argmin(metres[candidates])]
    if metres[best] > MATCH_METRES:
        return None
    ambiguous = (np.abs(along[candidates] - along[best]) > 2 * MATCH_METRES) & (
        metres[candidates] <= metres[best] + 5)
    if ambiguous.any():
        return None
    matched = float(values[best, 0] + fraction[best] * (values[best + 1, 0] - values[best, 0]))
    return float(round(matched)) if abs(matched - round(matched)) < 1e-7 else matched


def _same_path(old, new):
    old_values, old_distances = old
    values, distances = new
    if abs(old_distances[-1] - distances[-1]) > MATCH_METRES:
        return False
    samples = np.linspace(0, 1, max(2, int(np.ceil(max(old_distances[-1], distances[-1]) / SAMPLE_METRES)) + 1))
    old_lat = np.interp(samples * old_distances[-1], old_distances, old_values[:, 1])
    old_lon = np.interp(samples * old_distances[-1], old_distances, old_values[:, 2])
    lat = np.interp(samples * distances[-1], distances, values[:, 1])
    lon = np.interp(samples * distances[-1], distances, values[:, 2])
    return bool((haversine_m(old_lat, old_lon, lat, lon) <= MATCH_METRES).all())


def preserve_segments(suggested, points, snapshot):
    """Return a continuous layout and a mask identifying the retained manual segments.

    Matching allows 100 m of displacement/length change and 5% of whole-route progress.
    Ordered 50 m samples also check the interior, not just the two boundary locations.
    """
    columns = [*SEGMENT_COLUMNS, *REVIEW_COLUMNS]
    generated = suggested.sort_values("start_route_order").reindex(columns=columns)
    if not snapshot:
        return generated.reset_index(drop=True), np.zeros(len(generated), dtype=bool)
    source_points = snapshot[0].get("route_points")
    if not source_points:
        raise ValueError("The replacement snapshot has no old route geometry. Apply the updated "
                         "replace_race_gpx SQL before replacing a GPX; the saved snapshot has been retained.")
    old, new = _line(source_points), _line(points)
    saved = pd.DataFrame(snapshot).sort_values("start_route_order")
    starts = saved["start_route_order"].to_numpy(dtype=float)
    if (not np.isfinite(starts).all() or starts[0] != old[0][0, 0]
            or starts[-1] >= old[0][-1, 0] or (np.diff(starts) <= 0).any()):
        raise ValueError("The saved manual layout does not cover the old route in order.")
    ends = np.r_[starts[1:], old[0][-1, 0]]
    unchanged = np.array_equal(old[0], new[0])
    boundaries = [float(order) if unchanged else _match_boundary(old, new, order)
                  for order in np.r_[starts, ends[-1]]]
    kept = []
    for index, (_, row) in enumerate(saved.iterrows()):
        start, end = boundaries[index:index + 2]
        reason = None
        if start is None or end is None:
            reason = "unmatched or ambiguous boundary"
        elif end <= start or (kept and start < kept[-1]["end_route_order"]):
            reason = "boundaries no longer follow route order"
        elif not unchanged and not _same_path(
                _section(old, starts[index], ends[index]), _section(new, start, end)):
            reason = "route inside the segment changed"
        if reason:
            log.warning("Discarding manual segment %s (%s): %s", row["segment"], row["segment_name"], reason)
            continue
        item = row.reindex(columns).to_dict()
        item.update(start_route_order=start, end_route_order=end)
        kept.append(item)

    if not kept:
        log.info("Manual segments preserved: 0/%s; using automatic suggestions", len(saved))
        return generated.reset_index(drop=True), np.zeros(len(generated), dtype=bool)
    finish = float(new[0][-1, 0])
    generated_starts = generated["start_route_order"].to_numpy(dtype=float)
    boundaries = set(generated_starts)
    for item in kept:
        start, end = item["start_route_order"], item["end_route_order"]
        boundaries = {order for order in boundaries if not start < order < end}
        boundaries.update((start, end))
    boundaries = sorted(order for order in boundaries if order < finish)
    manual = {item["start_route_order"]: item for item in kept}
    manual_ends = {item["end_route_order"] for item in kept}
    rows, retained = [], []
    for index, start in enumerate(boundaries):
        end = boundaries[index + 1] if index + 1 < len(boundaries) else finish
        is_manual = start in manual
        if is_manual:
            item = {column: manual[start].get(column) for column in columns}
        else:
            position = int(np.searchsorted(generated_starts, start, side="right") - 1)
            if position < 0:
                raise ValueError("Automatic suggestions do not cover the start of the new route.")
            item = generated.iloc[position].to_dict()
            if start in manual_ends:
                item["from"] = "Preserved segment end"
            if end in manual:
                item["to"] = "Preserved segment start"
        item.update(segment=index + 1, start_route_order=start)
        rows.append(item)
        retained.append(is_manual)
    log.info("Manual segments preserved: %s/%s; regenerated the remaining sections", len(kept), len(saved))
    return pd.DataFrame(rows, columns=columns), np.asarray(retained, dtype=bool)
