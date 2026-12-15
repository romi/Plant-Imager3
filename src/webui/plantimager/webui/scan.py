#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Scan Configuration and Execution Components for Plant Imager Web UI.

This module provides the user interface components and functionality for configuring
and executing plant scans in the Plant Imager system.

Key Features
------------
- TOML-based scan configuration editor
- Dataset name validation with real-time feedback
- Scan execution controls with status reporting
- Configuration file upload functionality
- Comprehensive error handling and user feedback
"""
import datetime
import logging
import os
import re
import tomllib
import traceback
from base64 import b64decode
from typing import Dict

import dash_bootstrap_components as dbc
import diskcache
import requests
import toml
import zmq
from dash import DiskcacheManager
from dash import Input
from dash import Output
from dash import State
from dash import callback
from dash import callback_context
from dash import clientside_callback
from dash import ctx
from dash import dcc
from dash import html
from dash import no_update
from dash.exceptions import PreventUpdate
from plantdb.client.metadata_app.field_spec import FIELD_SPECS
from plantdb.client.metadata_app.field_spec import flatten
from plantdb.client.metadata_app.field_spec import sections
from plantdb.client.metadata_app.field_spec import specs_for_section
from plantdb.client.metadata_app.field_spec import unflatten
from plantdb.client.rest_api.requests import request_api_token
from plantdb.client.rest_api.urls import plantdb_url
from plantdb.commons.auth.models import Permission
from plantimager.commons.RPC import NoResult
from plantimager.commons.logging import create_logger

from plantimager.webui.auth import ensure_valid_token
from plantimager.webui.controller_proxy import RPCController

logger = create_logger(__name__, level=logging.INFO)


def _trigger_props():
    """Prop ids that fired the current callback, or a placeholder outside one."""
    try:
        return [t["prop_id"] for t in callback_context.triggered]
    except Exception:
        return ["<no-context>"]

#: Characters not allowed in dataset names for system compatibility
FORBIDDEN_CHAR = [":", "/", "*", "#", "@", ">", "<", "?", "|", "\"", "\'"]

#: Get the directory where the current file is located
current_dir = os.path.dirname(os.path.abspath(__file__))

cache = diskcache.Cache("./cache")
background_callback_manager = DiskcacheManager(cache)

#: Number of camera configuration cards (fixed slots, shown/hidden).
MAX_CAMERAS = 6

#: Path kwargs shown per ``ScanPath.class_name``.
PATH_FIELDS = {
    "Circle": ["center_x", "center_y", "radius", "n_points"],
    "Line": ["x_0", "y_0", "x_1", "y_1", "pan", "n_points"],
}
#: Display order of every possible path kwarg input (all always rendered, toggled by class).
PATH_ORDER = ["center_x", "center_y", "radius",
              "n_points", "n_circles", "x_0", "y_0", "x_1", "y_1", "pan"]
#: Per-field (column, default, min, max) for the two-column kwargs menu.
#: ``None`` means no default / no bound. Column is 1 (left) or 2 (right).
PATH_SPEC = {
    "radius": (1, 350, 100, 375),
    "n_points": (1, 36, 3, 360),
    "center_x": (2, 375, None, None),
    "center_y": (2, 375, None, None),
    "x_0": (1, None, None, None),
    "y_0": (1, None, None, None),
    "x_1": (2, None, None, None),
    "y_1": (2, None, None, None),
    "pan": (2, None, None, None),
}
#: Camera offset axes (matches ``Pose``/``scanner`` offset contract).
CAMERA_AXES = ["x", "y", "z", "pan", "tilt"]

#: Top-level TOML sections that are not camera configurations.
#: ``timelapse`` holds the TimeLapse schedule (see scanner/timelapse.py) and must
#: survive camera add/remove edits untouched — never render it as a camera card.
NON_CAMERA_SECTIONS = ("ScanPath", "Metadata", "timelapse")


def _num(value):
    """Coerce a form value to ``int`` when integral else ``float``.

    Integral input (``n_points``, resolutions, offsets) must stay ``int``:
    the controller validates integer fields by type. Genuinely fractional
    values keep their decimals.
    """
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return int(number) if number.is_integer() else number


def _load_cfg(toml_text: str | None) -> dict:
    """Parse the hidden TOML source of truth into a config dict."""
    return tomllib.loads(toml_text) if toml_text else {}


def _dump(cfg: dict) -> str:
    """Serialize a config dict back to a TOML string (hidden source of truth)."""
    return toml.dumps(cfg)


def _free_camera_name(used: set[str]) -> str:
    """Return a default camera name (``picamera1``, ``picameraN``) not in ``used``."""
    i = 1
    name = f"picamera{i}"
    while name in used:
        i += 1
        name = f"picamera{i}"
    return name


def _bio_field_id(path: str) -> str:
    """Return a Dash-safe component id for a MIAPPE field path."""
    return "bio-" + path.replace(".", "__")


def _tooltip(spec: dict) -> str:
    """Build a compact tooltip string for a MIAPPE field spec."""
    tt = spec["tooltip"]
    lines = [tt["definition"]]
    if tt.get("format"):
        lines.append(f"Format: {tt['format']}")
    if tt.get("example"):
        lines.append(f"Example: {tt['example']}")
    if tt.get("codename"):
        lines.append(f"MIAPPE: {tt['codename']}")
    return " | ".join(lines)


def _should_run_scan(armed, job_id) -> bool:
    """Whether a background trigger matches the token that armed it.

    Dash re-dispatches background callbacks on page load with null values
    (plotly/dash#2911), so an empty or mismatched token marks a stale trigger.
    """
    return str(job_id or 0) == (armed or "")


def _path_form() -> html.Div:
    """Build the path configuration form: class dropdown (1/3) + kwargs menu (2/3).

    The class dropdown sits in the left third; the kwargs inputs for the selected
    class are laid out in a two-column menu on the remaining two thirds.
    """

    def field(f):
        col, default, lo, hi = PATH_SPEC.get(f, (1, None, None, None))
        return html.Div([
            dbc.InputGroup([
                dbc.InputGroupText(f, className="text-capitalize"),
                dbc.Input(id=f"path-kwarg-{f}", type="number", debounce=True,
                          min=lo, max=hi, placeholder=default),
            ]),
        ], id=f"path-kwarg-{f}-row", style={"display": "none"}, className="mb-1")

    cols = {1: [], 2: []}
    for f in PATH_ORDER:
        cols[PATH_SPEC.get(f, (1,))[0]].append(field(f))

    return html.Div([
        dbc.Row([
            dbc.Col([
                html.Div([
                    dbc.Label("Path type", className="mb-0 me-2 text-nowrap"),
                    dbc.Select(id="path-class", options=[{"label": c, "value": c} for c in PATH_FIELDS],
                               value="Circle", style={"minWidth": "75px", "maxWidth": "150px"}),
                ], className="d-flex align-items-center"),
            ], md=4),
            dbc.Col([
                dbc.Row([dbc.Col(cols[1], md=6), dbc.Col(cols[2], md=6)], className="g-1"),
            ], md=8),
        ], className="g-2 align-items-start"),
    ])


def _camera_card(i: int) -> dbc.Card:
    """Build one camera configuration card (fixed slot ``i``, hidden until active)."""
    offset_row = dbc.Row([
        dbc.Col(dbc.InputGroup([dbc.InputGroupText(axis), dbc.Input(id=f"cam-{i}-offset-{axis}", type="number")]),
                className="col")
        for axis in CAMERA_AXES
    ], className="mb-2 g-1")
    return dbc.Card([
        dbc.CardHeader([
            dbc.Row([
                dbc.Col(dbc.Label("Camera name", className="mb-0 me-2 text-nowrap"),
                        className="align-self-center", style={"maxWidth": "fit-content"}),
                dbc.Col(dbc.Input(id=f"cam-{i}-name", type="text", placeholder="camera name",
                                  style={"minWidth": "125px", "maxWidth": "250px"}),
                        className="align-self-center"),
                dbc.Col(dbc.Button("Remove", id=f"cam-{i}-remove", color="danger", size="sm"), width="auto"),
            ], className="g-1 align-items-center"),
        ]),
        dbc.CardBody([
            dbc.Row([
                dbc.Col(dbc.InputGroup([dbc.InputGroupText("res_x"), dbc.Input(id=f"cam-{i}-res-x", type="number")])),
                dbc.Col(dbc.InputGroup([dbc.InputGroupText("res_y"), dbc.Input(id=f"cam-{i}-res-y", type="number")])),
                dbc.Col(dbc.InputGroup([
                    dbc.InputGroupText("encoding"),
                    dbc.Select(id=f"cam-{i}-encoding", options=[{"label": e, "value": e} for e in ("jpeg", "png")]),
                ])),
                dbc.Col(dbc.Checkbox(id=f"cam-{i}-advanced", label="Advanced", className="mt-2 align-self-center"),
                        width="auto"),
            ], className="mb-2 g-1"),
            dbc.Label("Offset", className="mt-2 mb-1"),
            offset_row,
            dbc.Label("Advanced configuration", id=f"cam-{i}-config-label", className="mt-2 mb-1"),
            dbc.Textarea(id=f"cam-{i}-config", size="sm", placeholder="[picamera2 properties]",
                         style={"display": "none"}),
            # https://pip-assets.raspberrypi.com/categories/652-raspberry-pi-camera-module-2/documents/RP-008156-DS-3-picamera2-manual.pdf
        ]),
    ], id=f"camera-card-{i}", style={"display": "none"}, className="mb-2")


def _bio_form() -> dbc.Accordion:
    """Build the MIAPPE biological metadata form from ``field_spec``."""
    section_accordion = dbc.Accordion([], always_open=True)
    for section in sections():
        specs = specs_for_section(section)
        if not specs:
            continue
        rows = []
        for spec in specs:
            path = spec["path"]
            kind = {"type": "number"} if spec["type"] in ("int", "float") else {"type": "text"}
            rows.append(dbc.InputGroup([
                dbc.InputGroupText(html.Label(spec["label"]), className="align-self-center"),
                dbc.Input(id=_bio_field_id(path), debounce=True, **kind),
                dbc.InputGroupText(html.I(className="bi bi-question-circle", title=_tooltip(spec)),
                                   className="align-self-center"),
            ], className="mb-1 field-group"))
        section_accordion.children.append(dbc.AccordionItem(rows, title=section, className="mb-2"))
    return section_accordion


#: Timelapse modes (mirror ``TimeLapseMode`` values).
TIMELAPSE_MODES = ("interval", "fixed_times", "one_shot")

#: Defaults for a fresh ``[timelapse]`` section.
TIMELAPSE_DEFAULTS = {
    "mode": "interval", "interval": "30s", "n_shots": 5,
    "warmup_period": 45, "grace_period": 60, "standby_threshold_sec": 600,
    "on_scan_failed": "skip_scan", "scan_retries": 0,
}


def _tl_body_style(enabled):
    """Grey out the timelapse body when the switch is off (legacy single scan)."""
    if enabled:
        return {}
    return {"opacity": "0.4", "pointerEvents": "none"}


def _timelapse_form() -> html.Div:
    """Build the timelapse form: mode radio + schedule + advanced (switch lives in the title)."""
    d = TIMELAPSE_DEFAULTS

    def hint(text):
        return dbc.InputGroupText(
            html.I(className="bi bi-question-circle", title=text),
            className="align-self-center")

    def num_row(label, tip, cid, placeholder=None):
        return html.Div([
            dbc.InputGroup([
                dbc.InputGroupText(label),
                dbc.Input(id=cid, type="number", debounce=True, placeholder=placeholder),
                hint(tip),
            ]),
        ], id=f"{cid}-row", className="mb-1")
    return html.Div([
        html.Div([
            dbc.Label(["Mode ", html.I(className="bi bi-question-circle",
                                       title="interval: a scan every N; fixed_times: scans at the dates below; one_shot: a single scan after warmup.")],
                      className="mb-1"),
            dbc.RadioItems(id="tl-mode", inline=True,
                           options=[{"label": m, "value": m} for m in TIMELAPSE_MODES],
                           value=d["mode"], className="mb-2"),
            html.Div([
                dbc.InputGroup([
                    dbc.InputGroupText("Interval"),
                    dbc.Input(id="tl-interval", type="text", debounce=True,
                              placeholder="30s or 3600"),
                    hint("Delay between scans: seconds or a duration string like 30s or 1h30m. Interval mode only."),
                ]),
            ], id="tl-interval-row", className="mb-1"),
            num_row("N",
                    "Number of scans to run. Interval mode only.",
                    "tl-n-shots", d["n_shots"]),
            html.Div([
                dbc.Label(["Dates (local time) ", html.I(className="bi bi-question-circle",
                    title="One ISO datetime per line, in the controller's local time. Converted to UTC and sorted. Fixed-times mode only.")],
                    className="mb-1"),
                dbc.Textarea(id="tl-dates", placeholder="2026-10-09T10:00:00",
                             style={"font-family": "monospace"}),
            ], id="tl-dates-row", style={"display": "none"}, className="mb-1"),
            dbc.Button([html.I(className="bi bi-eye me-2"), "Preview schedule"],
                       id="tl-preview-btn", color="secondary", outline=True, size="sm",
                       class_name="mt-1 mb-1"),
            dcc.Markdown(id="tl-preview-output", className="mb-1"),
            dbc.Label("Advanced", className="mt-2 mb-1"),
            num_row("Warmup (s)",
                    "Seconds before the first scan. Ignored for fixed times; the controller enforces a minimum.",
                    "tl-warmup", d["warmup_period"]),
            num_row("Grace (s)",
                    "Overdue slots within this window still run; older slots are skipped.",
                    "tl-grace", d["grace_period"]),
            num_row("Standby Threshold (s)",
                    "Idles longer than this power the CNC down; shorter idles hold position. Minimum is 2x warmup.",
                    "tl-standby", d["standby_threshold_sec"]),
            html.Div([
                dbc.InputGroup([
                    dbc.InputGroupText("On Failure"),
                    dbc.Select(id="tl-policy",
                               options=[{"label": p, "value": p}
                                        for p in ("skip_scan", "fail_timelapse")],
                               value=d["on_scan_failed"]),
                    hint("skip_scan continues the timelapse after a failed slot; fail_timelapse aborts it."),
                ]),
            ], className="mb-1"),
            num_row("Retries",
                    "Re-attempts per slot before the failure policy applies.",
                    "tl-retries", d["scan_retries"]),
        ], id="tl-form-body"),
    ])


def _timelapse_title() -> html.Div:
    """Accordion title text (the switch floats over the header as a sibling overlay)."""
    return html.Div([
        html.Span("Timelapse", className="me-3"),
        dbc.FormText("Off = legacy single scan", color="muted"),
    ], className="d-flex align-items-center", style={"paddingRight": "120px"})


def _timelapse_item() -> html.Div:
    """Timelapse accordion item with the enable switch overlaid on its header.

    The switch is a *sibling* of the header button (not a child), so toggling
    it never triggers the accordion collapse — no JS event hacks needed.
    It is anchored to the header's fixed single-line height.
    """
    return html.Div([
        dbc.AccordionItem(_timelapse_form(), title=_timelapse_title(), item_id="timelapse"),
        html.Div([
            dbc.Switch(id="tl-enabled", value=True),
        ], id="tl-title-switch", style={
            "position": "absolute", "top": "26px", "transform": "translateY(-50%)",
            "right": "44px", "zIndex": 5,
        }),
    ], style={"position": "relative"})


# Card for scan configuration settings (path / camera / biological metadata accordion)
configuration_card = [
    dbc.Card(
        id="configuration-card",
        children=[
            dbc.CardHeader(
                dbc.Row([
                    dbc.Col([html.I(className="bi bi-code-square me-2"), "Configuration"],
                            className="align-self-center"),
                    dbc.Col([
                        dbc.Button(
                            children=[html.I(className="bi bi-eye me-2"), "View TOML"],
                            id="view-cfg-button", color="secondary", outline=True, size="sm", n_clicks=0,
                        )
                    ], width="auto", className="ms-auto"),
                ], className="g-0 align-items-center"),
            ),
            dbc.CardBody([
                dbc.Accordion([
                    dbc.AccordionItem(_path_form(), title="Path configuration", item_id="path"),
                    dbc.AccordionItem([
                        *[_camera_card(i) for i in range(MAX_CAMERAS)],
                        dbc.Button("+ Add camera", id="add-cam-btn", color="secondary", size="sm", class_name="mt-2"),
                        dcc.Store(id="cam-active", data=[]),
                    ], title="Camera configuration", item_id="camera"),
                    dbc.AccordionItem(_bio_form(), title="Biological metadata configuration", item_id="bio"),
                    _timelapse_item(),
                ], start_collapsed=True, always_open=True),
                # Hidden single source of truth, consumed by `run_scan`/`config_scan`.
                dbc.Textarea(id="scan-cfg-toml", style={"display": "none"}),
                dcc.Store(id="cfg-populate", data=None),
            ]),
            dbc.CardFooter([
                dcc.Upload(
                    children=[
                        html.I(className="bi bi-cloud-arrow-up me-2"),
                        "Drag and Drop or Select a TOML configuration file."
                    ],
                    id="cfg-upload",
                    style={
                        'width': '100%',
                        'height': '60px',
                        'lineHeight': '60px',
                        'borderWidth': '1px',
                        'borderStyle': 'dashed',
                        'borderRadius': '5px',
                        'textAlign': 'center',
                    },
                    accept=".toml",
                    multiple=False,
                ),
                dbc.Alert(
                    id="cfg-upload-alert",
                    color="danger",
                    dismissable=True,
                    is_open=False,
                    className="mt-2 mb-0",
                ),
                dcc.Store(id="uploaded-cfg", data=None),
            ]),
        ]
    )
]

# Card for dataset name input with validation
dataset_name_card = [
    dbc.Card(
        id="dataset-card",
        children=[
            dbc.CardHeader(children=[html.I(className="bi bi-tag me-2"), "Dataset"]),
            dbc.CardBody(children=[
                html.Div([
                    dbc.Label("Name of the dataset to create:", id="dataset-name-label"),
                    dbc.Input(id="dataset-input-name", placeholder="Dataset name",
                              class_name="mb-3", invalid=True, persistence=True,
                                  style={"minWidth": "125px", "maxWidth": "250px"}),
                    dbc.FormText(dcc.Markdown(
                        "The list of forbidden characters is: " + ', '.join([f'`{c}`' for c in FORBIDDEN_CHAR])
                    )),
                ]),
                html.Div(children=[
                    dbc.Alert(
                        "Dataset name already exists. Please choose a different name.",
                        color="danger",
                        dismissable=True
                    )
                ], id='dataset-exists-message', style={'display': 'none'}),
            ]),
        ]
    )
]

camera_card = [
    dbc.Card(
        id="camera-card",
        children=[
            dbc.CardHeader(children=[html.I(className="bi bi-camera me-2"), "Camera"]),
            dbc.CardBody(
                children=[
                    dcc.Markdown(id="available-cameras", children="No camera connected")
                ]
            ),
        ]
    )
]

# Card showing the active timelapse state (badge + progress), polled every 4s.
timelapse_status_card = [
    dbc.Card(
        id="timelapse-status-card",
        children=[
            dbc.CardHeader(children=[html.I(className="bi bi-clock-history me-2"), "Timelapse"]),
            dbc.CardBody([
                dbc.Row([
                    dbc.Col(dbc.Badge("No timelapse", color="secondary", id="tl-status-badge"),
                            width="auto"),
                    dbc.Col(html.Div(id="tl-status-text", className="text-muted"),
                            className="align-self-center"),
                ], className="g-2 align-items-center"),
                dbc.Button([html.I(className="bi bi-table me-2"), "View schedule"],
                           id="tl-view-schedule-btn", color="secondary", outline=True, size="sm",
                           class_name="mt-2"),
            ]),
        ]
    )
]


# Card containing scan controls and status information
scan_card = [
    dbc.Card(
        id="scan-card",
        children=[
            dbc.CardHeader(children=[html.I(className="bi bi-upc-scan me-2"), "Scan"]),
            dbc.CardBody([
                dbc.Row([
                    # --- Scanner Configuration Button ---
                    dbc.Col([
                        dbc.Button(
                            children=[
                                html.I(className="bi bi-gear-fill me-2"),
                                'Configure Scanner'
                            ],
                            id='config-scan-button',
                            color="primary",
                            style={'width': '100%'},
                        ),
                    ], width=3),
                    # --- Start Scan Button ---
                    dbc.Col([
                        dbc.Button(
                            children=[
                                html.I(className="bi bi-play-fill me-2"),
                                'Start Scanning'
                            ],
                            id='start-scan-button',
                            color="success",
                            style={'width': '100%'},
                        ),
                    ], width=3),
                    # --- Cancel Scan Button ---
                    dbc.Col([
                        dbc.Button(
                            children=[
                                html.I(className="bi bi-x-circle-fill me-2"),
                                'Cancel Scan'
                            ],
                            id='cancel-scan-button',
                            disabled=True,  # inactive by default
                            color="danger",
                            style={'width': '100%'},
                        ),
                    ], width=3),
                ], align="center"),
                # --- Scan Output Section
                dbc.Row([
                    dbc.Col([
                        dbc.Alert(
                            id='scan-response',
                            children="Configure or start a scann to the the ouptut here...",
                            color="secondary",
                            className="mb-0",
                            style={'display': 'none', 'color': 'gray'}
                        )
                    ], width="auto"),
                ], align="center", style={"margin-top": "15px"}),
                # --- Scan ProgressBar Section
                dbc.Row([
                    dbc.Col([
                        dbc.Progress(
                            id='scan-progress', style={"margin-top": "15px"}, className="mb-3"
                        ),
                    ])
                ])
            ]),
            dbc.CardFooter([
                dbc.Accordion(
                    dbc.AccordionItem(children=[
                        dcc.Markdown(id="scan-output", children="_Run a scan first..._"),
                    ],
                        title="Detailed scan output:"
                    ),
                    start_collapsed=True, flush=True
                )
            ], style={'bs-accordion-btn-bg': '#21252908'})
        ]
    )
]

# Main container for the "scan" layout: two equally sized columns
# Left column, containing the configuration card
# Right column, containing multiple stacked cards
scan_layout = html.Div(
    children=[
        dcc.Interval(id='main-interval', disabled=False, interval=4000),
        # Arm token for the background scan. Memory-only like scan-job-id:
        # a page reload clears both, so a stale job id can never launch a
        # scan (see run_scan). The token must match the triggering job id.
        dcc.Store(id='scan-armed', data=''),
        # Persist scan TOML config across page refreshes.
        dcc.Store(id='scan-cfg-cache', storage_type='local'),
        dbc.Row([
            dbc.Col(configuration_card, md=6),
            dbc.Col(dataset_name_card + [html.Br()] + camera_card + [html.Br()] + scan_card
                    + [html.Br()] + timelapse_status_card, md=6)
        ]),
        # Modal showing the current TOML configuration (read-only).
        dbc.Modal(id="view-cfg-modal", is_open=False, size="lg", scrollable=True,
                  children=[
                      dbc.ModalHeader(
                          dbc.ModalTitle(
                              children=[html.I(className="bi bi-code-square me-2"), "Current TOML configuration"])
                      ),
                      dbc.ModalBody([
                          dcc.Markdown(id="view-cfg-content"),
                          html.Div(id="cfg-hljs-trigger", style={"display": "none"}),
                      ]),
                      dbc.ModalFooter([
                          dbc.Button("Close", id="view-cfg-close", color="secondary", className="ms-auto"),
                      ]),
                  ]),
        # Modal asking to confirm overriding the current config with the uploaded file.
        dbc.Modal(id="override-modal", is_open=False, size="lg", children=[
            dbc.ModalHeader(
                dbc.ModalTitle(children=[html.I(className="bi bi-arrow-repeat me-2"), "Override configuration?"])
            ),
            dbc.ModalBody([
                dbc.Alert(
                    "The uploaded TOML file is valid. Overriding will replace the current configuration.",
                    color="info", className="mb-3",
                ),
                dbc.Label("Uploaded configuration:"),
                dbc.Textarea(id="override-cfg-content", readOnly=True, style={"font-family": "monospace"}),
            ]),
            dbc.ModalFooter([
                dbc.Button("Abort", id="override-abort", color="secondary", className="ms-auto"),
                dbc.Button([html.I(className="bi bi-check-lg me-2"), "Override"], id="override-confirm",
                           color="primary"),
            ]),
        ]),
        # Modal showing the timelapse schedule (mirrors the controller TimelapsePanel list).
        dbc.Modal(id="view-schedule-modal", is_open=False, size="lg", scrollable=True,
                  children=[
                      dbc.ModalHeader(
                          dbc.ModalTitle(
                              children=[html.I(className="bi bi-table me-2"), "Timelapse schedule"])
                      ),
                      dbc.ModalBody([
                          html.Div(id="tl-schedule-body"),
                      ]),
                      dbc.ModalFooter([
                          dbc.Button("Close", id="view-schedule-close", color="secondary",
                                     className="ms-auto"),
                      ]),
                  ]),
    ], id="scan-page-layout"
)


# Callback to update the default configuration file once the app is running
@callback(
    Output('scan-cfg-toml', 'value'),
    Output('cfg-populate', 'data'),
    Input('url', 'pathname'),
    State('scan-cfg-cache', 'data'),
)
def load_default_toml_cfg(_, cached_toml):
    # Reuse browser-cached TOML so config survives page refresh.
    if cached_toml:
        return cached_toml, cached_toml
    # Construct the path to the sample TOML config file (`assets` directory)
    default_toml_path = os.path.join(current_dir, 'assets', 'config_scan.toml')
    # Load the default TOML configuration file into a string variable
    with open(default_toml_path, 'r') as f:
        default_toml = f.read()
    return default_toml, default_toml


@callback(
    Output('scan-cfg-cache', 'data'),
    Input('scan-cfg-toml', 'value'),
)
def cache_scan_toml(toml_text):
    """Persist the current scan TOML in browser localStorage."""
    return toml_text


CAM_FIELDS = ['name', 'res-x', 'res-y', 'encoding',
              *[f'offset-{a}' for a in CAMERA_AXES], 'config']


# --- Path configuration -------------------------------------------------------
@callback(
    Output('path-class', 'value'),
    *[Output(f'path-kwarg-{f}', 'value') for f in PATH_ORDER],
    Input('cfg-populate', 'data'),
)
def populate_path(toml_text):
    """Fill the path form from the hidden config (single source of truth)."""
    cfg = _load_cfg(toml_text)
    sp = cfg.get("ScanPath") or {}
    cls = sp.get("class_name", "Circle")
    kwargs = sp.get("kwargs") or {}
    vals = {f: "" for f in PATH_ORDER}
    if cls == "Cylinder":
        logger.warning("Cylinder path not supported in PIv3")
        raise PreventUpdate
    else:
        for f in PATH_FIELDS.get(cls, []):
            vals[f] = kwargs.get(f)
    out = [cls]
    for f in PATH_ORDER:
        v = vals[f]
        if v is None:
            v = PATH_SPEC.get(f, (1, None))[1]
        out.append("" if v is None else str(v))
    return out


@callback(
    *[Output(f'path-kwarg-{f}-row', 'style') for f in PATH_ORDER],
    Input('path-class', 'value'),
)
def toggle_path_rows(cls):
    """Show only the kwargs inputs used by the selected path class."""
    show = set(PATH_FIELDS.get(cls, []))
    return [{"display": "block"} if f in show else {"display": "none"} for f in PATH_ORDER]


@callback(
    Output('scan-cfg-toml', 'value', allow_duplicate=True),
    Input('path-class', 'value'),
    *[Input(f'path-kwarg-{f}', 'value') for f in PATH_ORDER],
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def rebuild_path(cls, center_x, center_y, radius, n_points, n_circles, x_0, y_0, x_1, y_1, pan, toml_text):
    """Rebuild the ``ScanPath`` section of the config from the path form."""
    cfg = _load_cfg(toml_text)
    vals = dict(zip(PATH_ORDER, (center_x, center_y, radius, n_points, n_circles, x_0, y_0, x_1, y_1, pan)))
    kwargs = {k: _num(vals[k]) for k in PATH_FIELDS.get(cls, [])}
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    cfg["ScanPath"] = {"class_name": cls, "kwargs": kwargs}
    return _dump(cfg)


# --- Camera configuration -----------------------------------------------------
@callback(
    Output('cam-active', 'data'),
    *[Output(f'camera-card-{i}', 'style') for i in range(MAX_CAMERAS)],
    *[Output(f'cam-{i}-{f}', 'value') for i in range(MAX_CAMERAS) for f in CAM_FIELDS],
    Input('cfg-populate', 'data'),
)
def populate_cameras(toml_text):
    """Fill the camera cards and active-slot list from the hidden config."""
    cfg = _load_cfg(toml_text)
    cameras = [(k, v) for k, v in cfg.items() if k not in NON_CAMERA_SECTIONS]
    active = list(range(len(cameras)))
    out = [active]
    for i in range(MAX_CAMERAS):
        out.append({"display": "block"} if i < len(cameras) else {"display": "none"})
    for i in range(MAX_CAMERAS):
        if i < len(cameras):
            name, cam = cameras[i]
            offset = cam.get("offset") or {}
            vals = {
                'name': name,
                'res-x': cam.get("res_x"), 'res-y': cam.get("res_y"),
                'encoding': cam.get("encoding"),
                **{f'offset-{a}': offset.get(a) for a in CAMERA_AXES},
                'config': _dump(cam.get("config") or {}),
            }
        else:
            vals = {f: "" for f in CAM_FIELDS}
        for f in CAM_FIELDS:
            v = vals[f]
            out.append("" if v is None else str(v))
    return out


@callback(
    Output('scan-cfg-toml', 'value', allow_duplicate=True),
    Output('cam-active', 'data', allow_duplicate=True),
    Output('cfg-populate', 'data', allow_duplicate=True),
    Input('add-cam-btn', 'n_clicks'),
    *[Input(f'cam-{i}-remove', 'n_clicks') for i in range(MAX_CAMERAS)],
    *[Input(f'cam-{i}-{f}', 'value') for i in range(MAX_CAMERAS) for f in CAM_FIELDS],
    State('cam-active', 'data'),
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def rebuild_cameras(*args):
    """Rebuild the camera sections of the config and manage add/remove of cards."""
    n_remove = MAX_CAMERAS
    field_vals = args[1 + n_remove:1 + n_remove + n_remove * len(CAM_FIELDS)]
    active = args[-2]
    toml_text = args[-1]
    cfg = _load_cfg(toml_text)
    active = list(active or [])

    def cam_vals(i):
        base = i * len(CAM_FIELDS)
        return {f: field_vals[base + j] for j, f in enumerate(CAM_FIELDS)}

    triggered = _trigger_props()

    added_slot = None
    if any(t.startswith("add-cam-btn") for t in triggered) and len(active) < MAX_CAMERAS:
        added_slot = max(active, default=-1) + 1
        active.append(added_slot)
    for i in range(MAX_CAMERAS):
        if any(t.startswith(f"cam-{i}-remove") for t in triggered) and i in active:
            active.remove(i)

    # Pick a default name for a newly added camera that does not collide with existing ones.
    used_names = set(cfg.keys()) - set(NON_CAMERA_SECTIONS)
    new_name = _free_camera_name(used_names)

    cameras = {}
    for s in active:
        d = cam_vals(s)
        if s == added_slot:
            name = new_name
            cam = {"res_x": 2000, "res_y": 1500, "encoding": "jpeg",
                   "offset": {a: 0 for a in CAMERA_AXES}, "config": {}}
        else:
            name = d['name'] or f"picamera{s}"
            offset = {a: _num(d[f'offset-{a}']) for a in CAMERA_AXES}
            offset = {k: v for k, v in offset.items() if v is not None}
            config = {}
            if d.get('config'):
                try:
                    config = tomllib.loads(d['config'])
                except tomllib.TOMLDecodeError:
                    config = {}
            cam = {"res_x": _num(d['res-x']), "res_y": _num(d['res-y']),
                   "encoding": d['encoding'] or "jpeg", "offset": offset, "config": config}
        cameras[name] = cam

    for k in [k for k in cfg if k not in NON_CAMERA_SECTIONS]:
        cfg.pop(k)
    cfg.update(cameras)
    dumped = _dump(cfg)
    # Add/remove buttons change the set of visible camera cards, which the
    # form-field values alone cannot express, so re-populate the cards from the
    # rebuilt config. Plain field edits must NOT re-populate, or they overwrite
    # what the user is mid-typing (the loop cfg-populate was introduced to break).
    repopulate = dumped if any(t.endswith(".n_clicks") for t in triggered) else no_update
    return dumped, active, repopulate


# --- Biological metadata configuration ----------------------------------------
@callback(
    *[Output(_bio_field_id(s['path']), 'value') for s in FIELD_SPECS],
    Input('cfg-populate', 'data'),
)
def populate_bio(toml_text):
    """Fill the MIAPPE biological form from ``Metadata.object``."""
    cfg = _load_cfg(toml_text)
    obj = (cfg.get("Metadata") or {}).get("object") or {}
    flat = flatten(obj)
    return ["" if flat.get(s['path']) is None else str(flat[s['path']]) for s in FIELD_SPECS]


@callback(
    Output('scan-cfg-toml', 'value', allow_duplicate=True),
    *[Input(_bio_field_id(s['path']), 'value') for s in FIELD_SPECS],
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def rebuild_bio(*args):
    """Rebuild ``Metadata.object`` (MIAPPE tree) from the biological form."""
    values = args[:-1]
    toml_text = args[-1]
    cfg = _load_cfg(toml_text)
    flat = {s['path']: values[i] for i, s in enumerate(FIELD_SPECS) if values[i] not in (None, "")}
    metadata = cfg.setdefault("Metadata", {})
    metadata["object"] = unflatten(flat)
    return _dump(cfg)


# --- Timelapse configuration --------------------------------------------------
@callback(
    Output('tl-enabled', 'value'),
    Output('tl-mode', 'value'),
    Output('tl-interval', 'value'),
    Output('tl-n-shots', 'value'),
    Output('tl-dates', 'value'),
    Output('tl-warmup', 'value'),
    Output('tl-grace', 'value'),
    Output('tl-standby', 'value'),
    Output('tl-policy', 'value'),
    Output('tl-retries', 'value'),
    Output('tl-form-body', 'style'),
    Input('scan-cfg-toml', 'value'),
    State('tl-enabled', 'value'),
)
def populate_timelapse(toml_text, enabled):
    """Fill the timelapse form from the hidden config.

    An absent ``[timelapse]`` section leaves the switch (and fields) untouched,
    so toggling the switch off stays off instead of bouncing back on.
    """
    tl = _load_cfg(toml_text).get("timelapse")
    if tl is None:
        on = bool(enabled) if enabled is not None else True
        return (on, *[no_update] * 9, _tl_body_style(on))
    dates = tl.get("dates") or []
    return (
        True,
        tl.get("mode", TIMELAPSE_DEFAULTS["mode"]),
        "" if tl.get("interval") is None else str(tl["interval"]),
        "" if tl.get("n_shots") is None else str(tl["n_shots"]),
        "\n".join(str(v) for v in dates),
        "" if tl.get("warmup_period") is None else str(tl["warmup_period"]),
        "" if tl.get("grace_period") is None else str(tl["grace_period"]),
        "" if tl.get("standby_threshold_sec") is None else str(tl["standby_threshold_sec"]),
        tl.get("on_scan_failed", TIMELAPSE_DEFAULTS["on_scan_failed"]),
        "" if tl.get("scan_retries") is None else str(tl["scan_retries"]),
        _tl_body_style(True),
    )


@callback(
    Output('scan-cfg-toml', 'value', allow_duplicate=True),
    Input('tl-enabled', 'value'),
    Input('tl-mode', 'value'),
    Input('tl-interval', 'value'),
    Input('tl-n-shots', 'value'),
    Input('tl-dates', 'value'),
    Input('tl-warmup', 'value'),
    Input('tl-grace', 'value'),
    Input('tl-standby', 'value'),
    Input('tl-policy', 'value'),
    Input('tl-retries', 'value'),
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def rebuild_timelapse(enabled, mode, interval, n_shots, dates,
                      warmup, grace, standby, policy, retries, toml_text):
    """Rebuild the ``[timelapse]`` section; switch off strips it (legacy scan)."""
    cfg = _load_cfg(toml_text)
    if not enabled:
        cfg.pop("timelapse", None)
        return _dump(cfg)
    tl = {"mode": mode or TIMELAPSE_DEFAULTS["mode"]}
    if tl["mode"] == "interval":
        if interval not in (None, ""):
            tl["interval"] = _num(interval)
        if n_shots not in (None, ""):
            tl["n_shots"] = _num(n_shots)
    elif tl["mode"] == "fixed_times":
        tl["dates"] = [v.strip() for v in (dates or "").splitlines() if v.strip()]
    for key, val in (("warmup_period", warmup), ("grace_period", grace),
                     ("standby_threshold_sec", standby), ("scan_retries", retries)):
        if val not in (None, ""):
            tl[key] = _num(val)
    if policy:
        tl["on_scan_failed"] = policy
    cfg["timelapse"] = tl
    return _dump(cfg)


@callback(
    Output('tl-interval-row', 'style'),
    Output('tl-n-shots-row', 'style'),
    Output('tl-dates-row', 'style'),
    Input('tl-mode', 'value'),
)
def _toggle_timelapse_rows(mode):
    """Show only the schedule inputs relevant to the selected mode."""
    show, hide = {"display": "block"}, {"display": "none"}
    if mode == "fixed_times":
        return hide, hide, show
    if mode == "one_shot":
        return hide, hide, hide
    return show, show, hide


@callback(
    Output('tl-form-body', 'style', allow_duplicate=True),
    Input('tl-enabled', 'value'),
    prevent_initial_call=True,
)
def _toggle_timelapse_body(enabled):
    """Grey out the timelapse body when the switch is off."""
    return _tl_body_style(bool(enabled))


def _local_preview_line(iso: str) -> str:
    """Render a UTC ISO schedule entry in controller-local short form."""
    try:
        local = datetime.datetime.fromisoformat(iso).astimezone()
        return local.strftime("%d/%m %H:%M")
    except (ValueError, TypeError):
        return iso


def _render_preview(result: dict) -> str:
    """Render a ``preview_timelapse`` result dict as markdown."""
    lines = [f"**{result.get('mode', '?')}** — {result.get('n_scans', 0)} scan(s)"]
    for i, iso in enumerate(result.get("schedule_times") or []):
        lines.append(f"- #{i} · {_local_preview_line(iso)}")
    return "\n".join(lines)


def _validate_timelapse(cfg: dict) -> list:
    """Check a config's ``[timelapse]`` section for hard errors.

    Only what the client can know for sure: presence per mode, whole
    positive counts, parseable dates. Durations and clamped bounds
    (warmup/standby/grace) are the server's truth — never rejected here.
    """
    tl = cfg.get("timelapse") or {}
    mode = tl.get("mode", "interval")
    if mode not in TIMELAPSE_MODES:
        return [f"Unknown mode {mode!r}, expected one of {', '.join(TIMELAPSE_MODES)}."]
    issues = []
    if mode == "interval":
        if tl.get("interval") in (None, ""):
            issues.append("Interval mode needs an interval.")
        if tl.get("n_shots") in (None, ""):
            issues.append("Interval mode needs N (number of scans).")
        else:
            try:
                n = float(tl["n_shots"])
            except (TypeError, ValueError):
                issues.append(f"N must be a number, got {tl['n_shots']!r}.")
            else:
                if n < 1:
                    issues.append("N must be at least 1.")
                elif not n.is_integer():
                    issues.append("N must be a whole number.")
    if mode == "fixed_times":
        dates = tl.get("dates") or []
        if not dates:
            issues.append("Fixed-times mode needs at least one date.")
        for i, v in enumerate(dates):
            try:
                datetime.datetime.fromisoformat(str(v))
            except (ValueError, TypeError):
                issues.append(f"Date line {i + 1} is not an ISO datetime: {v!r}.")
    retries = tl.get("scan_retries", 0)
    try:
        if float(retries) < 0:
            issues.append("Retries must be 0 or more.")
    except (TypeError, ValueError):
        issues.append(f"Retries must be a number, got {retries!r}.")
    return issues


@callback(
    Output('tl-preview-output', 'children'),
    Input('tl-preview-btn', 'n_clicks'),
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def preview_timelapse_schedule(_, toml_text):
    """Show the computed schedule without starting anything (stateless)."""
    try:
        cfg = tomllib.loads(toml_text) if toml_text else {}
    except tomllib.TOMLDecodeError:
        return "**Invalid TOML configuration** — fix the form first."
    if "timelapse" not in cfg:
        return "_Timelapse is disabled — enable it to preview._"
    issues = _validate_timelapse(cfg)
    if issues:
        return "**Fix the form first:**\n" + "\n".join(f"- {v}" for v in issues)
    try:
        controller = RPCController.instance()
    except RuntimeError as e:
        return f"**Controller not connected**: {e}"
    res = controller.preview_timelapse(cfg)
    if isinstance(res, NoResult):
        return f"**Preview failed**:\n```\n{res.traceback}\n```"
    return _render_preview(res)


@callback(
    Output('start-scan-button', 'children'),
    Output('cancel-scan-button', 'children'),
    Output('dataset-name-label', 'children'),
    Output('config-scan-button', 'children'),
    Input('tl-enabled', 'value'),
)
def _toggle_scan_buttons(enabled):
    """Single Start/Cancel/Configure set whose labels follow the timelapse switch."""
    gear = [html.I(className="bi bi-gear-fill me-2")]
    if enabled:
        return ([html.I(className="bi bi-play-fill me-2"), "Start Timelapse"],
                [html.I(className="bi bi-x-circle-fill me-2"), "Cancel Timelapse"],
                "Name of the timelapse to create:",
                gear + ["Configure Timelapse"])
    return ([html.I(className="bi bi-play-fill me-2"), "Start Scanning"],
            [html.I(className="bi bi-x-circle-fill me-2"), "Cancel Scan"],
            "Name of the dataset to create:",
            gear + ["Configure Scanner"])


available_cameras = []


def update_available_cameras(val):
    global available_cameras
    available_cameras = val


@callback(
    Output('available-cameras', 'children'),
    *[Output(f'cam-{i}-name', 'value', allow_duplicate=True) for i in range(MAX_CAMERAS)],
    Input('main-interval', 'n_intervals'),
    *[State(f'cam-{i}-name', 'value') for i in range(MAX_CAMERAS)],
    prevent_initial_call=True)
def update_interval(n_intervals, *current):
    """Updates various components on a timer.

    Returns
    -------
    str
        Markdown message which is printed at 'available-cameras'.
    """
    try:
        controller = RPCController.instance()
    except RuntimeError as e:
        return f"**Controller not connected**: {e}", *([no_update] * MAX_CAMERAS)
    if update_available_cameras not in controller.cameraNamesChanged.connections:
        controller.cameraNamesChanged.connect(update_available_cameras)
        update_available_cameras(controller.camera_names)

    markdown = "".join(f"- {camera}\n" for camera in sorted(available_cameras)) if available_cameras \
        else "No camera connected"
    names = []
    for i in range(MAX_CAMERAS):
        # Only fill truly empty slots. Never overwrite a present name:
        # every default rig name matches AUTO_NAME, so positional
        # overwrite renames real sections and rebuild_cameras then
        # deletes the orphaned config.
        if i < len(available_cameras) and not current[i]:
            names.append(available_cameras[i])
        else:
            names.append(no_update)
    return markdown, *names


#: Badge colors mirroring the controller QML status mapping.
_TL_BADGE = {"CONFIGURED": "success", "SCHEDULED": "warning", "RUNNING": "warning",
             "COMPLETED": "success", "FAILED": "danger", "CANCELLED": "secondary"}

#: Latest timelapse snapshot pushed via ``timelapseChanged`` (see ``update_timelapse_status``).
latest_timelapse = None

#: Sentinel for a failed snapshot read (distinct from ``None`` = IDLE).
_TIMELAPSE_READ_FAILED = object()


def update_timelapse_snapshot(val=None):
    """Cache a pushed timelapse snapshot for the status sampler.

    The ``timelapseChanged`` notifier carries no payload (unit signal), so a
    bare emit re-reads the property instead of caching ``None``.
    """
    global latest_timelapse
    if val is None:
        val = _read_timelapse_property()
        if val is _TIMELAPSE_READ_FAILED:
            return
    latest_timelapse = val


def _read_timelapse_property():
    """Best-effort ``active_timelapse`` property read (``_TIMELAPSE_READ_FAILED`` on error)."""
    try:
        controller = RPCController.instance()
    except RuntimeError:
        return _TIMELAPSE_READ_FAILED
    if update_timelapse_snapshot not in controller.timelapseChanged.connections:
        controller.timelapseChanged.connect(update_timelapse_snapshot)
    snap = controller.active_timelapse
    if isinstance(snap, NoResult):
        return _TIMELAPSE_READ_FAILED
    return snap


def _current_snapshot():
    """Return the freshest timelapse snapshot: property poll, mirror fallback."""
    global latest_timelapse
    snap = _read_timelapse_property()
    if snap is _TIMELAPSE_READ_FAILED:
        return latest_timelapse
    latest_timelapse = snap
    return snap


def _render_timelapse_status(snap: dict | None) -> tuple[str, str, str]:
    """Render an ``active_timelapse`` snapshot as (badge text, badge color, detail)."""
    if snap is None:
        return "No timelapse", "secondary", "Configure or start a timelapse."
    state = str(snap.get("state") or "").upper()
    color = _TL_BADGE.get(state, "secondary")
    times = snap.get("schedule_times") or []
    total = len(times)
    next_idx = snap.get("next_idx", 0) or 0
    local = _local_preview_line(times[next_idx]) if next_idx < total else "—"
    if total <= 1:
        return state or "Timelapse", color, f"Single scan · {local}"
    tid = snap.get("timelapse_id", "")
    mode = snap.get("mode", "")
    return (state or "Timelapse", color,
            f"{tid} · {mode} · {next_idx}/{total} · next {local}")


@callback(
    Output('tl-status-badge', 'children'),
    Output('tl-status-badge', 'color'),
    Output('tl-status-text', 'children'),
    Output('tl-view-schedule-btn', 'disabled'),
    Output('cancel-scan-button', 'disabled', allow_duplicate=True),
    Input('main-interval', 'n_intervals'),
    prevent_initial_call=True)
def update_timelapse_status(_):
    """Poll the ``active_timelapse`` property and render the status card."""
    try:
        RPCController.instance()
    except RuntimeError:
        return "No controller", "secondary", "", True, True
    snap = _current_snapshot()
    state = str((snap or {}).get("state") or "").upper()
    return (*_render_timelapse_status(snap), False,
            state not in ("CONFIGURED", "SCHEDULED", "RUNNING"))


#: Row colors for the schedule table (mirrors the QML rowColor mapping).
_TL_ROW_COLOR = {"done": "success", "failed": "danger", "next": "warning",
                "running": "warning", "skipped": "warning", "pending": "secondary"}


def _tl_row_status(idx: int, snap: dict) -> str:
    """Per-slot status for the schedule table (ports QML ``rowStatus``)."""
    for rec in snap.get("scans") or []:
        sid = rec.get("scan_id", "")
        if sid.endswith(f"_{idx}") or (idx == 0 and sid == snap.get("timelapse_id")):
            st = rec.get("status", "")
            if st in ("succeeded", "completed", "COMPLETED"):
                return "done"
            if st in ("failed", "FAILED"):
                return "failed"
            if st == "skipped":
                return "skipped"
            return st
    next_idx = snap.get("next_idx", 0) or 0
    state = str(snap.get("state") or "").upper()
    if idx < next_idx:
        return "skipped"
    if idx == next_idx and state == "RUNNING":
        return "running"
    if idx == next_idx and state == "SCHEDULED":
        return "next"
    return "pending"


def _schedule_table(snap: dict | None):
    """Render a snapshot's schedule as a table (shared by modal and preview)."""
    if snap is None:
        return html.Div("No timelapse", className="text-center text-muted")
    rows = []
    for i, iso in enumerate(snap.get("schedule_times") or []):
        st = _tl_row_status(i, snap)
        rows.append(html.Tr([
            html.Td(f"#{i}"),
            html.Td(_local_preview_line(iso)),
            html.Td(dbc.Badge(st, color=_TL_ROW_COLOR.get(st, "secondary"))),
        ]))
    if not rows:
        return html.Div("Empty schedule", className="text-center text-muted")
    return dbc.Table([
        html.Thead(html.Tr([html.Th("#"), html.Th("Local time"), html.Th("Status")])),
        html.Tbody(rows),
    ], bordered=True, size="sm", responsive=True)


@callback(
    Output('view-schedule-modal', 'is_open'),
    Output('tl-schedule-body', 'children'),
    Input('tl-view-schedule-btn', 'n_clicks'),
    Input('view-schedule-close', 'n_clicks'),
    Input('main-interval', 'n_intervals'),
    State('view-schedule-modal', 'is_open'),
    prevent_initial_call=True,
)
def toggle_schedule_modal(_open, _close, _tick, is_open):
    """Open/close the schedule modal; refresh its table while open."""
    if ctx.triggered_id == "view-schedule-close":
        return False, no_update
    if ctx.triggered_id == "main-interval" and not is_open:
        raise PreventUpdate
    try:
        RPCController.instance()
    except RuntimeError:
        table = html.Div("No controller", className="text-center text-muted")
    else:
        table = _schedule_table(_current_snapshot())
    return True, table


@callback(
    Output('scan-cfg-toml', 'valid'),
    Output('scan-cfg-toml', 'invalid'),
    Input('scan-cfg-toml', 'value'),
)
def validate_toml_textarea(toml_text: str) -> tuple[bool, bool]:
    """Validate the TOML configuration entered by the user."""
    # Empty textarea should not be flagged
    if not toml_text:
        return False, False

    try:
        # Attempt to parse the TOML; we only care about success/failure
        tomllib.loads(toml_text)
        # Valid TOML → keep normal appearance
        return True, False
    except Exception:
        # Invalid TOML → add a red border for visual feedback
        return False, True


@callback(
    Output('uploaded-cfg', 'data'),
    Output('cfg-upload-alert', 'is_open'),
    Output('cfg-upload-alert', 'children'),
    Output('override-cfg-content', 'value'),
    Output('override-modal', 'is_open'),
    Input('cfg-upload', 'contents'),
    prevent_initial_call=True,
)
def handle_config_upload(contents: str | None):
    """Validate an uploaded TOML file and, if valid, open the override confirmation modal."""
    if not contents:
        return None, False, "", "", False
    try:
        text = b64decode(contents.split(',', 1)[1]).decode()
        cfg = tomllib.loads(text)
    except Exception:
        return (None, True, "Invalid TOML configuration file: could not be parsed.",
                "", False)
    if cfg.get("ScanPath", {}).get("class_name") == "Cylinder":
        return (None, True, "Cylinder path not supported in PIv3 \u2014 use Circle (z via camera offset).",
                "", False)
    return text, False, "", text, True


@callback(
    Output('scan-cfg-toml', 'value', allow_duplicate=True),
    Output('cfg-populate', 'data', allow_duplicate=True),
    Output('override-modal', 'is_open', allow_duplicate=True),
    Output('uploaded-cfg', 'data', allow_duplicate=True),
    Input('override-confirm', 'n_clicks'),
    Input('override-abort', 'n_clicks'),
    State('uploaded-cfg', 'data'),
    prevent_initial_call=True,
)
def apply_config_override(confirm_clicks, abort_clicks, uploaded: str | None):
    """On 'Override', replace the config with the uploaded TOML; on 'Abort', discard it."""
    if ctx.triggered_id == 'override-confirm' and uploaded:
        return uploaded, uploaded, False, None
    return no_update, no_update, False, None


@callback(
    Output('view-cfg-modal', 'is_open'),
    Output('view-cfg-content', 'children'),
    Input('view-cfg-button', 'n_clicks'),
    Input('view-cfg-close', 'n_clicks'),
    State('view-cfg-modal', 'is_open'),
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def toggle_view_cfg_modal(open_clicks, close_clicks, is_open: bool, cfg: str | None):
    """Open the view-config modal (showing the current TOML) or close it."""
    if ctx.triggered_id == 'view-cfg-button':
        if cfg:
            md_cfg = "```toml\n" + cfg + "\n```"
        else:
            md_cfg = ""
        return True, md_cfg
    return False, no_update


# Toggle visibility of each camera's "Advanced configuration" textarea via its "Advanced" checkbox.
for _i in range(MAX_CAMERAS):
    clientside_callback(
        """function(checked) {
            const style = {display: checked ? 'block' : 'none'};
            return [style, style];
        }""",
        Output(f'cam-{_i}-config', 'style'),
        Output(f'cam-{_i}-config-label', 'style'),
        Input(f'cam-{_i}-advanced', 'value'),
    )


# Highlight the TOML code block rendered by `view-cfg-content`.
# Theme + engine live in `assets/` (highlight.min.js, highlight-*.min.css).
# See docs/developer/webui_syntax_highlighting.md for how to change the theme.
clientside_callback(
    """function(_) {
        document.querySelectorAll('#view-cfg-content pre code').forEach((el) => hljs.highlightElement(el));
        return '';
    }""",
    Output('cfg-hljs-trigger', 'children'),
    Input('view-cfg-content', 'children'),
)


def all_valid_characters(dataset_name: str) -> bool:
    """Validates if all characters in a given dataset name are permissible.

    Parameters
    ----------
    dataset_name : str
        The name of the dataset to be validated.

    Returns
    -------
    bool
        ``True`` if all characters in the dataset name are valid otherwise, ``False``.
    """
    return sum([letter in FORBIDDEN_CHAR for letter in dataset_name]) == 0


def is_valid_dataset_name(dataset_name: str, existing_datasets: list[str]) -> bool:
    """Check if a dataset name is valid and does not already exist.

    Parameters
    ----------
    dataset_name : str
        The name of the dataset to be validated.
    existing_datasets : list of str
        A list of dataset names that already exist.

    Returns
    -------
    bool
        ``True`` if the dataset name is valid and does not exist in the list of
        existing datasets, ``False`` otherwise.
    """
    if dataset_name not in existing_datasets and all_valid_characters(dataset_name):
        return True
    else:
        return False


# Callback to validate the selected dataset name:
@callback(
    Output('dataset-input-name', 'invalid'),
    Output('dataset-input-name', 'valid'),
    Output('dataset-id', 'data'),
    Input('dataset-input-name', 'value'),
    State('dataset-list', 'data')
)
def validate_dataset_name(dataset_name: str, existing_datasets: list[str]) -> tuple[bool, bool, str]:
    """Callback to validate the selected dataset name.

    It should follow two rules:
        1. unicity: it should not exist in the database
        2. decency: no fancy/weird/impossible characters are allowed!

    Parameters
    ----------
    dataset_name : str
        The dataset name to validate.
    existing_datasets : list
        The dataset indexed dictionary that exists in the database.

    Returns
    -------
    bool
        The `invalid` state of the 'dataset-input-name' `Input` component.
    bool
        The `valid` state of the 'dataset-input-name' `Input` component.
    str
        The name of the dataset.
    """
    if dataset_name is not None and is_valid_dataset_name(dataset_name, existing_datasets):
        return False, True, dataset_name
    else:
        return True, False, dataset_name


@callback(
    Output('dataset-exists-message', 'style'),
    Input('dataset-input-name', 'value'),
    State('dataset-list', 'data')
)
def check_dataset_name_uniqueness(dataset_name: str, existing_datasets: list[str]) -> dict[str, str]:
    """Check if the specified dataset name already exists.

    Parameters
    ----------
    dataset_name : str
        The name of the dataset input by the user, which needs to be checked
        for uniqueness.
    existing_datasets : list of str
        A list containing the names of datasets that already exist.

    Returns
    -------
    Dict[str, str]
        A style dictionary for controlling the visibility of a message. If the
        dataset name already exists, the dictionary will display the message.
        Otherwise, it will hide the message.
    """
    if dataset_name in existing_datasets:
        return {'display': 'block', 'margin-top': '10px'}
    else:
        return {'display': 'none'}


@callback(
    Output('start-scan-button', 'disabled', allow_duplicate=True),
    Output('config-scan-button', 'disabled', allow_duplicate=True),
    Input('dataset-input-name', 'valid'),
    Input('main-interval', 'n_intervals'),
    State('start-scan-button', 'disabled'),
    prevent_initial_call=True,
)
def disable_scan_button(valid: bool, n_intervals: int, previous_state: bool) -> tuple[bool, bool]:
    """Disables the 'Start scanning' button based on dataset validation status and if scanner is connected.

    This callback function determines whether the 'start-scan-button' element
    should be disabled or enabled based on the validity of input provided
    to the 'dataset-input-name' element. If the input is not valid, the
    'start-scan-button' is disabled.

    Parameters
    ----------
    valid : bool
        Indicates whether the dataset input is valid.
        ``True`` if valid, ``False`` otherwise.
    n_intervals : int
        Number of times interval is raised

    Returns
    -------
    bool
        Returns ``True`` if the scan button should be disabled, and ``False``
        if it should be enabled.
    """
    try:
        RPCController.instance()
    except RuntimeError:
        if previous_state:
            raise PreventUpdate
        return True, True
    if previous_state == (not valid):
        raise PreventUpdate
    return not valid, not valid


@callback(
    Output('access-token', 'data', allow_duplicate=True),
    Output('refresh-token', 'data', allow_duplicate=True),
    Output('scan-api-token', 'data'),
    Output('scan-job-id', 'data'),
    Output('scan-armed', 'data', allow_duplicate=True),
    Output('scan-response', 'children', allow_duplicate=True),
    Output('scan-output', 'children', allow_duplicate=True),
    Input('start-scan-button', 'n_clicks'),
    State('plantdb-host', 'data'),
    State('plantdb-port', 'data'),
    State('plantdb-prefix', 'data'),
    State('plantdb-ssl', 'data'),
    State('access-token', 'data'),
    State('refresh-token', 'data'),
    State('logged-username', 'data'),
    State('dataset-input-name', 'value'),
    State('scan-job-id', 'data'),
    State('tl-enabled', 'value'),
    State('scan-cfg-toml', 'value'),
    prevent_initial_call=True,
)
def prepare_scan(_, url: str, port: str, prefix: str, ssl: bool, access_token: str, refresh_token: str,
                 username: str, dataset_name: str, scan_job_id: int,
                 tl_enabled: bool, cfg: str):
    """Authenticate and create a scoped per-scan API token.
    This runs in the main web UI process only. It makes the user token
    refresh deliberate (persisting any rotated pair back to the Dash Stores)
    and creates the short-lived API token that the scanner will use, so the
    background scan process never receives the user credentials.

    Parameters
    ----------
    _ : Any
        Unused parameter (n_clicks from the button).
    url : str
        The hostname or IP address of the PlantDB REST API server.
    port : str
        The port number of the PlantDB REST API server.
    prefix : str
        The prefix of the PlantDB REST API server.
    ssl : bool
        Whether the PlantDB REST API server is using SSL.
    access_token : str
        The PlantDB REST API access token of the user.
    refresh_token : str
        The PlantDB REST API refresh token of the user.
    username : str
        The logged-in username.
    dataset_name : str
        The name of the dataset to create the scoped API token for.
    scan_job_id : int
        The current scan job identifier, used to trigger the background scan.

    Returns
    -------
    tuple
        ``(access_token, refresh_token, api_token, scan_job_id, armed, response_msg, output_msg)``.
        On success the first two are the fresh token pair, the API token is the
        scoped token for the scan, the job id is incremented and ``armed`` is
        set to its string form to trigger the background scan, followed by a
        success status message. On failure the tokens are unmodified, the API
        token ``None``, the job id unchanged, ``armed`` cleared and the status
        messages describe what went wrong.
    """
    logger.debug(f"prepare_scan entry: trigger={_trigger_props()} job_id={scan_job_id} "
                 f"username={bool(username)} dataset={dataset_name!r} "
                 f"tokens(access={bool(access_token)},refresh={bool(refresh_token)})")

    # Navigating to the scan page remounts the button and Dash dispatches its
    # n_clicks (None or 0) as a change, bypassing prevent_initial_call; a
    # genuine click always carries n_clicks >= 1.
    if not _:
        raise PreventUpdate

    if not username:
        return (access_token, refresh_token, None, scan_job_id, "",
                "Not authenticated with plantdb.",
                "Please log in before starting a scan.")

    tokens = ensure_valid_token(url, port, prefix, ssl,
                                access_token, refresh_token, username)
    if tokens[0] is None or tokens[1] is None:
        return (access_token, refresh_token, None, scan_job_id, "",
                "Failed to authenticate with plantdb.",
                "The session tokens are invalid or expired. Please log out and log in again.")
    access_token, refresh_token = tokens

    if not dataset_name:
        return (access_token, refresh_token, None, scan_job_id, "",
                "No dataset name provided.",
                "Please enter and validate a dataset name before starting a scan.")

    try:
        datasets = {
            f"{dataset_name}*": (
                Permission.WRITE.value,
                Permission.CREATE.value,
                Permission.READ.value,
            )
        }
        api_data = request_api_token(url, 1800, datasets, port=port, prefix=prefix, ssl=ssl,
                                     session_token=access_token)
        api_token = api_data.get("api_token") if isinstance(api_data, dict) else None
    except requests.exceptions.RequestException:
        api_token = None
    if not api_token:
        return (access_token, refresh_token, None, scan_job_id, "",
                "Failed to create the API token for plantdb.",
                "Unable to create the scoped API token used by the scanner.")

    if tl_enabled:
        return _start_timelapse_now(url, port, prefix, ssl, access_token, refresh_token,
                                    api_token, cfg, dataset_name, scan_job_id)

    job_id = (scan_job_id or 0) + 1
    return (access_token, refresh_token, api_token, job_id, str(job_id),
            "Scan ready to start", "API token created, starting scanner...")


def _start_timelapse_now(url: str, port: str, prefix: str, ssl: bool,
                         access_token: str, refresh_token: str, api_token: str,
                         cfg: str, dataset_name: str, scan_job_id: int):
    """Arm a timelapse directly (single ``start_timelapse(config)`` call).

    Unlike the legacy scan this needs no background job: arming only computes
    the schedule and persists it, so it runs in the main web UI process and
    the job id is left unchanged.
    """
    try:
        controller = RPCController.instance()
    except RuntimeError as e:
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                "Error: Raspberry Pi Controller not initialized!", str(e))

    res: None | NoResult = controller.set_db_url(plantdb_url(url, port=port, prefix=prefix, ssl=ssl))
    if isinstance(res, NoResult):
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                f"Failed to connect to {'https' if ssl else 'http'}://{url}:{port}{prefix}",
                res.traceback)
    res: None | NoResult = controller.set_api_token(api_token)
    if isinstance(res, NoResult):
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                "Failed to set access token.", res.traceback)
    res: None | NoResult = controller.set_base_name(dataset_name)
    if isinstance(res, NoResult):
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                f"Failed to set dataset {dataset_name}", res.traceback)
    try:
        config_dict = tomllib.loads(cfg) if cfg else {}
    except tomllib.TOMLDecodeError:
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                "Failed to parse config file", traceback.format_exc(limit=1))
    res: None | NoResult = controller.set_config(config_dict)
    if isinstance(res, NoResult):
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                "Failed to configure scan", res.traceback)
    res = controller.start_timelapse(config_dict)
    if isinstance(res, NoResult):
        return (access_token, refresh_token, api_token, scan_job_id, no_update,
                "Failed to start timelapse", res.traceback)
    return (access_token, refresh_token, api_token, scan_job_id, no_update,
            "Timelapse started", f"Timelapse '{res}' scheduled.")


@callback(
    Output('scan-response', 'children'),
    Output('scan-output', 'children', allow_duplicate=True),
    Output('scan-armed', 'data', allow_duplicate=True),
    Input('scan-job-id', 'data'),
    State('scan-armed', 'data'),
    State('plantdb-host', 'data'),
    State('plantdb-port', 'data'),
    State('plantdb-prefix', 'data'),
    State('plantdb-ssl', 'data'),
    State('scan-api-token', 'data'),
    State('scan-cfg-toml', 'value'),
    State('dataset-input-name', 'value'),
    background=True,
    manager=background_callback_manager,
    prevent_initial_call=True,
    running=[
        (Output('start-scan-button', 'disabled', allow_duplicate=True), True, False),
        (Output('config-scan-button', 'disabled', allow_duplicate=True), True, False),
        (Output('scan-response', 'children', allow_duplicate=True), 'Scan in progress', ""),
        (Output('scan-output', 'children', allow_duplicate=True), 'Scan in progress', ""),
        (Output('cancel-scan-button', 'disabled', allow_duplicate=True), False, True),
    ],
    progress=[
        Output('scan-progress', 'value'),
        Output('scan-progress', 'max'),
        Output('scan-progress', 'label'),
    ]
)
def run_scan(set_progress, scan_job_id: int, armed: str, url: str, port: str, prefix: str, ssl: bool,
             api_token: str, cfg: str, dataset_name: str):
    """Execute a plant scan with the specified configuration.

    This runs in a separate background process and therefore never touches the
    user's access/refresh tokens: it only uses the scoped API token prepared by
    :func:`prepare_scan`.

    The ``armed`` token must match the triggering job id, otherwise the call
    is a duplicate or stale trigger and is refused without touching hardware.
    Both ``armed`` and the job id live in memory-only stores cleared on page
    reload, so a reload re-arms nothing; the guard remains as defense in
    depth against duplicate triggers (e.g. a double-clicked arm). A refused
    trigger leaves ``armed`` untouched (a superseded job must not disarm its
    successor); any real attempt disarms on return.

    Parameters
    ----------
    set_progress : Callable
        The progress callback provided by Dash.
    scan_job_id : int
        The scan job identifier that triggered this callback (unused).
    url : str
        The hostname or IP address of the PlantDB REST API server.
    port : str
        The port number of the PlantDB REST API server.
    prefix : str
        The prefix of the PlantDB REST API server.
    ssl : bool
        Whether the PlantDB REST API server is using SSL.
    api_token : str
        The scoped API token granting access to the scan dataset.
    cfg : str
        The TOML configuration string for the scan.
    dataset_name : str
        The name to use for the dataset that will be created.

    Returns
    -------
    Tuple[str, str, str]
        ``(response, output, armed)``: short status, detailed status, and the
        disarmed token (``""`` after any real attempt, ``no_update`` on a
        refused stale trigger).
    """
    logger.debug(f"run_scan entry: trigger={_trigger_props()} job_id={scan_job_id} "
                 f"armed={armed!r} cfg={bool(cfg)} dataset={dataset_name!r} api_token={bool(api_token)}")

    if not _should_run_scan(armed, scan_job_id):
        return (no_update, no_update, no_update)

    if not api_token:
        return ("Failed to authenticate with plantdb.",
                "No API token available, please log in and retry.", "")

    # Background callbacks run in a new process. We must re-init the ZMQ context and Controller proxy.
    ctx = zmq.Context()
    # Using the same URL as app.py
    controller = RPCController(ctx, "tcp://localhost:14567")

    res: None | NoResult = controller.set_db_url(plantdb_url(url, port=port, prefix=prefix, ssl=ssl))
    if isinstance(res, NoResult):
        return (f"Failed to connect to {'https' if ssl else 'http'}://{url}:{port}{prefix}",
                res.traceback, "")

    res: None | NoResult = controller.set_api_token(api_token)
    if isinstance(res, NoResult):
        return "Failed to connect to set access token.", res.traceback, ""
    res: None | NoResult = controller.set_base_name(dataset_name)
    if isinstance(res, NoResult):
        return f"Failed to set dataset {dataset_name}", res.traceback, ""
    res: None | NoResult = controller.set_config(tomllib.loads(cfg))
    if isinstance(res, NoResult):
        return "Failed to configure scann", res.traceback, ""

    m_prog = controller.max_progress

    def _update_progress(prog):
        set_progress((str(prog), str(m_prog), f"{prog}/{m_prog}"))

    controller.progressChanged.connect(_update_progress)

    res: None | NoResult = controller.run_scan()
    if isinstance(res, NoResult):
        return "Scan Failed", res.traceback, ""

    return "Scan finished", "Scan complete", ""


@callback(
    Output('scan-response', 'children', allow_duplicate=True),
    Input('cancel-scan-button', 'n_clicks'),
    State('tl-enabled', 'value'),
    prevent_initial_call=True,
)
def cancel_scan(_, tl_enabled):
    """Cancel the running job: timelapse via RPC, legacy scan is a placeholder."""
    if not tl_enabled:
        return "Cancelling scan..."
    try:
        controller = RPCController.instance()
    except RuntimeError as e:
        return f"Error: Raspberry Pi Controller not initialized! {e}"
    res = controller.cancel_timelapse()
    if isinstance(res, NoResult):
        return f"Cancelling timelapse failed: {res.traceback}"
    return "Timelapse cancelled."


@callback(
    Output('scan-response', 'children', allow_duplicate=True),
    Output('scan-output', 'children', allow_duplicate=True),
    Input('config-scan-button', 'n_clicks'),
    State('plantdb-host', 'data'),
    State('plantdb-port', 'data'),
    State('plantdb-prefix', 'data'),
    State('plantdb-ssl', 'data'),
    State('scan-cfg-toml', 'value'),
    State('dataset-input-name', 'value'),
    State('tl-enabled', 'value'),
    prevent_initial_call=True,
)
def config_scan(_, url: str, port: str, prefix: str, ssl: bool, cfg: str, dataset_name: str,
                tl_enabled: bool):
    """Configure a plant scan with the specified configuration.

    Parameters
    ----------
    _ : Any
        Unused parameter (n_clicks from the button).
    url : str
        The hostname or IP address of the PlantDB REST API server.
    port : str
        The port number of the PlantDB REST API server.
    prefix : str
        The prefix of the PlantDB REST API server.
    ssl : bool
        Whether the PlantDB REST API server is using SSL.
    cfg : str
        The TOML configuration string for the scan.
    dataset_name : str
        The name to use for the dataset that will be created.

    Returns
    -------
    Tuple[str, str]
        A tuple containing two status messages:
        - First message: Short status for the alert component
        - Second message: Detailed status for the output component

    Raises
    ------
    RuntimeError
        If the Raspberry Pi Controller is not initialized.
    """
    try:
        controller = RPCController.instance()
    except RuntimeError as e:
        return "Error: Raspberry Pi Controller not initialized!", str(e)

    res: None | NoResult = controller.set_db_url(plantdb_url(url, port=port, prefix=prefix, ssl=ssl))
    if isinstance(res, NoResult):
        return f"Failed to connect to {'https' if ssl else 'http'}://{url}:{port}{prefix}", res.traceback
    res: None | NoResult = controller.set_base_name(dataset_name)
    if isinstance(res, NoResult):
        return f"Failed to set dataset {dataset_name}", res.traceback
    try:
        config_dict = tomllib.loads(cfg)
    except tomllib.TOMLDecodeError:
        return "Failed to parse config file", traceback.format_exc(limit=1)
    res: None | NoResult = controller.set_config(config_dict)
    if isinstance(res, NoResult):
        return "Failed to configure scan", res.traceback

    if tl_enabled:
        res = controller.config_timelapse(config_dict)
        if isinstance(res, NoResult):
            return "Failed to configure timelapse", res.traceback
        n = len((res or {}).get("schedule_times") or [])
        state = str((res or {}).get("state") or "")
        return ("Timelapse configured (draft)",
                f"Draft '{(res or {}).get('timelapse_id', dataset_name)}' {state} — {n} scan(s) scheduled.")

    return "Scan configured", "Scan configured, ready to start"
