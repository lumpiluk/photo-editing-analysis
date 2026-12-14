from datetime import datetime
import logging
import pathlib
from urllib.parse import parse_qs, unquote

import dash
import numpy as np
import pandas as pd
import plotly.colors as pc
import plotly.graph_objects as go
from dash import html, dcc, callback, Input, Output
import dash_ag_grid as dag
import dash_bootstrap_components as dbc

from photography_analysis import data
from photography_analysis.dashboard.config import settings
from photography_analysis.dashboard.data_fetcher import (
    load_asset_people,
    load_photos,
    load_ranges,
)


logger = logging.getLogger(__name__)

dash.register_page(__name__, path="/events-detail")

RAW_GLOB = "*.CR3"
EDITED_GLOB = "converted*/*.jpg"

# standard shutter-speed stops, in seconds
SHUTTER_STOPS = [
    1/8000, 1/4000, 1/2000, 1/1000, 1/500, 1/250, 1/125, 1/60, 1/30,
    1/15, 1/8, 1/4, 1/2, 1, 2, 4, 8, 15, 30,
]

PALETTE = pc.qualitative.Plotly

layout = html.Div(dbc.Container([
    dcc.Location(id="events-detail-url"),
    dcc.RadioItems(
        id="events-compare-mode",
        options=[
            {"label": "Combine selected events", "value": "combined"},
            {"label": "Separate entry per event", "value": "separate"},
        ],
        value="combined",
        inline=True,
        inputStyle={"marginLeft": "1rem", "marginRight": "0.3rem"},
    ),
    html.Div(id="events-detail-content"),
]))


# --- paths, dates and groups ---

def resolve_event_dir(path_str: str) -> pathlib.Path:
    return pathlib.Path(settings.photos_dir) / path_str


def parse_paths(search):
    params = parse_qs((search or "").lstrip("?"))
    return [unquote(p) for p in params.get("paths", [""])[0].split(",") if p]


def event_dates_from_paths(paths):
    raw = [pathlib.Path(p).name.split("_")[0] for p in paths]
    return pd.to_datetime(raw).tz_localize("UTC")


def make_groups(paths, event_dates, separate):
    """One group per event if `separate`, otherwise one combined group."""
    event_dirs = [resolve_event_dir(p) for p in paths]
    if separate and len(paths) > 1:
        return [
            {"label": pathlib.Path(p).name, "dirs": [d], "dates": event_dates[[i]]}
            for i, (p, d) in enumerate(zip(paths, event_dirs))
        ]
    return [{"label": None, "dirs": event_dirs, "dates": event_dates}]


def gather_files(event_dirs, glob_pattern):
    return [
        f
        for d in event_dirs
        for f in d.glob(glob_pattern, case_sensitive=False)
    ]


# --- trace styling shared by all plots ---

def series_style(group_idx, n_groups, category=None):
    if n_groups > 1:
        return {
            "color": PALETTE[group_idx % len(PALETTE)],
            "dash": "dash" if category == "Edited" else "solid",
        }
    if category == "Edited":
        return {"color": PALETTE[1], "dash": "solid"}
    return {"color": PALETTE[0], "dash": "solid"}


def series_name(group_label, category=None):
    parts = [p for p in (category, group_label) if p]
    return " – ".join(parts) if parts else "All selected events"


def ecdf_trace(values, name, color=None, dash="solid"):
    x = np.sort(np.asarray(values, dtype=float))
    y = np.arange(1, len(x) + 1) / len(x)
    # start at (x_min, 0) so a single value still draws a vertical step
    x_plot = np.concatenate([[x[0]], x])
    y_plot = np.concatenate([[0.0], y])
    return go.Scatter(
        x=x_plot, y=y_plot, mode="lines", name=name,
        line=dict(shape="hv", color=color, dash=dash),
    )


def make_ecdf_trace(values, group_idx, n_groups, group_label, category=None):
    """Return a styled ECDF trace, or None if there is nothing to plot."""
    if len(values) == 0:
        return None
    return ecdf_trace(
        values,
        series_name(group_label, category),
        **series_style(group_idx, n_groups, category),
    )


# --- Immich-based people table / ECDFs ---

def days_since_previous_photo(photos, event_dates):
    """Per person: days between their first appearance within the selected
    events and their last photo before that date (NaN if there is none)."""
    first = (
        photos[photos["date"].isin(event_dates)]
        .groupby("person_id")["date"].min()
        .rename("first")
    )
    merged = photos[["person_id", "date"]].join(first, on="person_id", how="inner")
    previous = (
        merged[merged["date"] < merged["first"]]
        .groupby("person_id")["date"].max()
    )
    return (first - previous.reindex(first.index)).dt.days


def build_people_table(photos, event_dates, name_by_id):
    at_event = photos[photos["date"].isin(event_dates)]
    counts = at_event.groupby("person_id").size()
    n_events = at_event.groupby("person_id")["date"].nunique()
    gaps = days_since_previous_photo(photos, event_dates)

    rows = [
        {
            "name": name_by_id.get(pid) or pid,
            "id": pid,
            "n_photos": int(n),
            "n_events": int(n_events[pid]),
            "days_since_last": None if pd.isna(gaps[pid]) else int(gaps[pid]),
        }
        for pid, n in counts.items()
    ]

    return html.Div(
        dag.AgGrid(
            columnDefs=[
                {
                    "headerName": "",
                    "cellRenderer": "PersonLinksRenderer",
                    "width": 70,
                    "sortable": False,
                    "filter": False,
                },
                {"field": "name", "headerName": "Name", "flex": 1, "sortable": True},
                {
                    "field": "n_events",
                    "headerName": f"Events (of {event_dates.nunique()})",
                    "width": 140,
                    "sortable": True,
                },
                {
                    "field": "n_photos",
                    "headerName": "Photos at event",
                    "width": 160,
                    "sortable": True,
                    "initialSort": "desc",
                },
                {
                    "field": "days_since_last",
                    "headerName": "Days since previous photo",
                    "width": 190,
                    "sortable": True,
                },
            ],
            rowData=rows,
            columnSize="sizeToFit",
            dashGridOptions={"context": {"immichHost": settings.immich_host}},
            style={"height": "100%", "width": "100%"},
        ),
        style={"resize": "both", "overflow": "auto", "height": "400px", "width": "100%"},
    )


def build_people_count_ecdf(photos, groups):
    fig = go.Figure()
    for i, g in enumerate(groups):
        counts = photos[photos["date"].isin(g["dates"])].groupby("person_id").size().values
        trace = make_ecdf_trace(counts, i, len(groups), g["label"])
        if trace is not None:
            fig.add_trace(trace)
    fig.update_layout(
        xaxis_title="Photos per person at this event",
        yaxis_title="Fraction of people ≤ x",
    )
    return fig


def build_gap_ecdf(photos, groups):
    fig = go.Figure()
    for i, g in enumerate(groups):
        gaps = days_since_previous_photo(photos, g["dates"]).dropna().values
        trace = make_ecdf_trace(gaps, i, len(groups), g["label"])
        if trace is not None:
            fig.add_trace(trace)
    fig.update_layout(
        xaxis_title="Days since person's previous photo",
        yaxis_title="Fraction of people ≤ x",
    )
    return fig


def build_people_per_photo_ecdf(asset_people, groups):
    fig = go.Figure()
    if asset_people:
        days = pd.to_datetime(
            pd.Series([r["date"] for r in asset_people]),
            format="ISO8601", utc=True,
        ).dt.normalize()
        n_people = pd.Series([len(r["people"]) for r in asset_people])
        for i, g in enumerate(groups):
            counts = n_people[days.isin(g["dates"])].values
            trace = make_ecdf_trace(counts, i, len(groups), g["label"])
            if trace is not None:
                fig.add_trace(trace)
    fig.update_layout(
        xaxis_title="Number of (known) people in photo",
        yaxis_title="Fraction of photos ≤ x",
    )
    return fig


# --- raw-vs-edited: mtimes based, fast, no caching needed ---

def build_delta_ecdf(groups, group_mtimes):
    fig = go.Figure()
    for i, (g, (raw, edited)) in enumerate(zip(groups, group_mtimes)):
        for mtimes, category in [(raw, "Raw"), (edited, "Edited")]:
            if len(mtimes) < 2:
                continue
            gaps = np.diff(sorted(mtimes))  # seconds
            fig.add_trace(make_ecdf_trace(gaps, i, len(groups), g["label"], category))
    fig.update_layout(
        xaxis_title="Time between photos (seconds)",
        yaxis_title="Fraction of gaps ≤ x",
        xaxis=dict(range=[0, 300]),  # matches CLI's ax.set_xlim(0, 300)
    )
    return fig


def compute_sessions(raw_mtimes, edited_mtimes):
    """Return {category: session durations in minutes}."""
    sessions = {}
    for mtimes, label in [(raw_mtimes, "Raw"), (edited_mtimes, "Edited")]:
        if len(mtimes) < 2:
            continue
        durations = list(data.get_sessions_from_time_series(
            timestamps_sec=sorted(mtimes),
            min_break_between_sessions_sec=60 * 30,
        ))
        if durations:
            sessions[label] = np.array(durations) / 60
    return sessions


def build_sessions_ecdf(groups, group_sessions):
    fig = go.Figure()
    for i, (g, sessions) in enumerate(zip(groups, group_sessions)):
        for category, minutes in sessions.items():
            fig.add_trace(make_ecdf_trace(minutes, i, len(groups), g["label"], category))
    fig.update_layout(
        xaxis_title="Session duration (minutes)",
        yaxis_title="Fraction of sessions ≤ x",
    )
    return fig


def build_sessions_summary(groups, group_sessions):
    def count(sessions, category):
        return len(sessions[category]) if category in sessions else "—"

    def hours(sessions, category):
        if category not in sessions:
            return "—"
        return f"{sessions[category].sum() / 60:.2f} h"

    rows = [
        html.Tr([
            html.Td(g["label"] or "All selected events"),
            html.Td(count(sessions, "Raw")),
            html.Td(count(sessions, "Edited")),
            html.Td(hours(sessions, "Raw")),
            html.Td(hours(sessions, "Edited")),
        ])
        for g, sessions in zip(groups, group_sessions)
    ]
    return dbc.Table(
        [
            html.Thead(html.Tr([
                html.Th("Event"),
                html.Th("Sessions (raw)"), html.Th("Sessions (edited)"),
                html.Th("Duration (raw)"), html.Th("Duration (edited)"),
            ])),
            html.Tbody(rows),
        ],
        striped=True, bordered=True, hover=True, responsive=True, size="sm",
    )


def format_exposure(x: float) -> str:
    if x >= 1:
        return f"{x:g}s"
    return f"1/{round(1 / x)}"


# --- exiftool metadata: cached per event folder, potentially slow ---

def parse_capture_hour(val):
    if not isinstance(val, str):
        return None
    try:
        dt = datetime.strptime(val.replace(":", "-", 2), "%Y-%m-%d %H:%M:%S")
        return dt.hour
    except ValueError:
        return None  # e.g. malformed dates like '1900:01:00 00:00:00'


def get_metadata_locked(files, cache_file, write_cache=True):
    if cache_file and cache_file.exists():
        return data.get_metadata(files=files, cache_file=cache_file, write_cache=write_cache)

    lock_file = cache_file.with_suffix(cache_file.suffix + ".lock")
    if lock_file.exists():
        raise RuntimeError(f"Metadata parsing already in progress for {cache_file}")

    lock_file.touch()
    try:
        return data.get_metadata(files=files, cache_file=cache_file, write_cache=write_cache)
    finally:
        lock_file.unlink(missing_ok=True)


def metadata_series(raw_meta, edited_meta, n_groups):
    # with several events side by side, raw is omitted for legibility
    if n_groups > 1:
        return [(edited_meta, None)]
    return [(raw_meta, "Raw"), (edited_meta, "Edited")]


def fetch_dir_metadata(d: pathlib.Path, include_raw: bool):
    raw = []
    if include_raw:
        raw = get_metadata_locked(
            files=list(d.glob(RAW_GLOB, case_sensitive=False)),
            cache_file=d / "metadata_raw.json",
        )
    edited = get_metadata_locked(
        files=list(d.glob(EDITED_GLOB, case_sensitive=False)),
        cache_file=d / "metadata_edited.json",
    )
    return raw, edited


def fetch_group_metadata(groups):
    """Return [(raw_meta, edited_meta)] per group; each folder is read once."""
    include_raw = len(groups) == 1
    per_dir = {}
    result = []
    for g in groups:
        raw, edited = [], []
        for d in g["dirs"]:
            if d not in per_dir:
                per_dir[d] = fetch_dir_metadata(d, include_raw)
            raw += per_dir[d][0]
            edited += per_dir[d][1]
        result.append((raw, edited))
    return result


def metadata_cache_exists(event_dirs, include_raw=True) -> bool:
    return all(
        (d / "metadata_edited.json").exists()
        and (not include_raw or (d / "metadata_raw.json").exists())
        for d in event_dirs
    )


def build_metadata_ecdf(
        groups,
        group_meta,
        tag,
        xlabel,
        log_scale=False,
        tickvals=None,
        ticktext=None,
        value_formatter=None,
):
    fig = go.Figure()
    for i, (g, (raw_meta, edited_meta)) in enumerate(zip(groups, group_meta)):
        for meta, category in metadata_series(raw_meta, edited_meta, len(groups)):
            values = [m[tag] for m in meta if tag in m]
            trace = make_ecdf_trace(values, i, len(groups), g["label"], category)
            if trace is None:
                continue
            if value_formatter:
                trace.customdata = [value_formatter(v) for v in trace.x]
                trace.hovertemplate = (
                    "%{customdata}<br>%{y:.0%} of photos ≤ this"
                    "<extra>%{fullData.name}</extra>"
                )
            fig.add_trace(trace)

    fig.update_layout(
        xaxis_title=xlabel,
        yaxis_title="Fraction of photos ≤ x",
    )
    if log_scale:
        fig.update_xaxes(type="log")
    if tickvals:
        fig.update_xaxes(
            tickmode="array",
            tickvals=tickvals,
            ticktext=ticktext or [str(t) for t in tickvals],
        )
    return fig


def build_hour_of_day_histogram(groups, group_meta):
    fig = go.Figure()
    for i, (g, (raw_meta, edited_meta)) in enumerate(zip(groups, group_meta)):
        for meta, category in [(raw_meta, "Raw"), (edited_meta, "Edited")]:
            hours = [
                h for h in (
                    parse_capture_hour(m.get("EXIF:DateTimeOriginal"))
                    for m in meta
                ) if h is not None
            ]
            if not hours:
                continue
            style = series_style(i, len(groups), category)
            fig.add_trace(go.Histogram(
                x=hours,
                name=series_name(g["label"], category),
                opacity=0.6,
                xbins=dict(start=-0.5, end=23.5, size=1),
                marker=dict(
                    color=style["color"],
                    pattern=dict(shape="/" if style["dash"] == "dash" else ""),
                ),
            ))
    fig.update_layout(
        barmode="overlay",
        xaxis_title="Hour of day",
        yaxis_title="Number of photos",
        xaxis=dict(tick0=0, dtick=2),
    )
    return fig


def build_all_metadata_figures(groups):
    group_meta = fetch_group_metadata(groups)

    return {
        "hour_of_day": build_hour_of_day_histogram(groups, group_meta),
        "focal_lengths": build_metadata_ecdf(
            groups, group_meta, "EXIF:FocalLength", "Focal length (mm)",
        ),
        "exposure_times": build_metadata_ecdf(
            groups, group_meta, "EXIF:ExposureTime", "Exposure time",
            log_scale=True,
            tickvals=SHUTTER_STOPS,
            ticktext=[format_exposure(s) for s in SHUTTER_STOPS],
            value_formatter=format_exposure,
        ),
        "apertures": build_metadata_ecdf(
            groups, group_meta, "EXIF:FNumber", "Aperture", log_scale=True,
            tickvals=[1 * 2 ** i for i in range(5)],
            ticktext=[f"1/{v:g}" for v in [1 * 2 ** i for i in range(5)]],
        ),
        "isos": build_metadata_ecdf(
            groups, group_meta, "EXIF:ISO", "ISO", log_scale=True,
            tickvals=[100 * 2 ** i for i in range(0, 9, 2)],
        ),
        "light_values": build_metadata_ecdf(
            groups, group_meta, "Composite:LightValue", "Light Value (EV @ ISO 100)",
        ),
    }


# --- page ---

@callback(
    Output("events-detail-content", "children"),
    Input("events-detail-url", "search"),
    Input("global-data-version", "data"),
    Input("demo-mode", "data"),
    Input("events-compare-mode", "value"),
)
def render_events_detail(search, _version, demo_mode, compare_mode):
    paths = parse_paths(search)
    if not paths:
        return html.Div("No events selected.")

    event_dates = event_dates_from_paths(paths)
    groups = make_groups(paths, event_dates, separate=compare_mode == "separate")
    all_dirs = [resolve_event_dir(p) for p in paths]

    # True only if "separate" is selected AND there are at least two events.
    # With one event there is nothing to compare, so raw photos stay visible.
    separate_view = len(groups) > 1

    asset_people = load_asset_people()
    ranges = load_ranges(demo_mode=demo_mode)
    photos = load_photos(demo_mode=demo_mode)
    photos["date"] = photos["date"].dt.normalize()
    name_by_id = ranges.set_index("id")["name"].to_dict()

    group_mtimes = [
        (
            list(data.collect_file_stats(gather_files(g["dirs"], RAW_GLOB))),
            list(data.collect_file_stats(gather_files(g["dirs"], EDITED_GLOB))),
        )
        for g in groups
    ]
    group_sessions = [compute_sessions(raw, edited) for raw, edited in group_mtimes]

    cache_ready = metadata_cache_exists(all_dirs, include_raw=not separate_view)

    return html.Div([
        html.H1("Event details"),
        html.P(f"Selected events: {', '.join(pathlib.Path(p).name for p in paths)}"),

        html.H2("Known people at this event"),
        build_people_table(photos, event_dates, name_by_id),

        html.H2("Photos per person (ECDF)"),
        dcc.Graph(figure=build_people_count_ecdf(photos, groups)),

        html.H2("Known people per photo"),
        dcc.Graph(figure=build_people_per_photo_ecdf(asset_people, groups)),

        html.H2("Days since last event, per person (ECDF)"),
        dcc.Graph(figure=build_gap_ecdf(photos, groups)),

        html.H2("Time between photos: raw vs. edited"),
        dcc.Graph(figure=build_delta_ecdf(groups, group_mtimes)),

        html.H2("Session durations: raw vs. edited"),
        dcc.Graph(figure=build_sessions_ecdf(groups, group_sessions)),
        build_sessions_summary(groups, group_sessions),

        html.P(
            "Metadata cache not found — reading EXIF data may take a few "
            "minutes on first load." if not cache_ready else "",
            style={"color": "orange"},
        ),
        html.P(
            "Comparing events separately: the metadata plots below show "
            "edited photos only.",
            style={"color": "gray"},
        ) if separate_view else None,

        html.H2("Photo capture hour of day"),
        dcc.Loading(type="circle", children=dcc.Graph(id="hour-of-day-graph")),

        html.H2("Focal lengths"),
        dcc.Loading(type="circle", children=dcc.Graph(id="focal-lengths-graph")),

        html.H2("Exposure times"),
        dcc.Loading(type="circle", children=dcc.Graph(id="exposure-times-graph")),

        html.H2("Apertures"),
        dcc.Loading(type="circle", children=dcc.Graph(id="apertures-graph")),

        html.H2("ISOs"),
        dcc.Loading(type="circle", children=dcc.Graph(id="isos-graph")),

        html.H2("Light values"),
        dcc.Loading(type="circle", children=dcc.Graph(id="light-values-graph")),
    ])


@callback(
    Output("hour-of-day-graph", "figure"),
    Output("focal-lengths-graph", "figure"),
    Output("exposure-times-graph", "figure"),
    Output("apertures-graph", "figure"),
    Output("isos-graph", "figure"),
    Output("light-values-graph", "figure"),
    Input("events-detail-url", "search"),
    Input("global-data-version", "data"),
    Input("events-compare-mode", "value"),
    background=True,
)
def render_metadata_plots(search, _version, compare_mode):
    paths = parse_paths(search)
    event_dates = event_dates_from_paths(paths)
    groups = make_groups(paths, event_dates, separate=compare_mode == "separate")

    try:
        figs = build_all_metadata_figures(groups)
    except RuntimeError:
        placeholder = go.Figure().update_layout(
            title="Metadata parsing already in progress — try again shortly."
        )
        return (placeholder,) * 6

    return (
        figs["hour_of_day"],
        figs["focal_lengths"],
        figs["exposure_times"],
        figs["apertures"],
        figs["isos"],
        figs["light_values"],
    )
