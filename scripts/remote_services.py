#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Inspect and restart Plant-Imager deploy services over SSH.

The host <-> unit map and each unit's systemctl scope are derived from the
`post:` section of a `system_updater.py` config, so the updater stays the
single source of truth.

Examples:
    python scripts/remote_services.py targets
    python scripts/remote_services.py status
    python scripts/remote_services.py health
    python scripts/remote_services.py snapshot -o test-artifacts/2026-12-11-before
    python scripts/remote_services.py logs -u plant-imager-webui.service --since "10 min ago"
    python scripts/remote_services.py restart -u picamera-server.service -H picamera1
"""
import os
import re
import sys
import time

import click
from fabric import Connection

from system_updater import group_tasks_by_host

UNIT_RE = re.compile(
    r"(?P<sudo>sudo\s+)?systemctl(?P<user>\s+--user)?\s+\w+\s+"
    r"(?P<unit>[\w@.\-]+\.service)")
WEBUI_UNIT = "plant-imager-webui.service"
WEBUI_PORT = 8080
WEBUI_PATH = "/webui"
SHOW_PROPS = ("Id,ActiveState,SubState,Result,ExecMainStatus,"
              "ActiveEnterTimestamp,ExecStart")


def build_service_map(config):
    """host -> [(unit, systemctl prefix, journalctl prefix)] from the post section."""
    _, post_by_host = group_tasks_by_host(config)
    mapping = {}
    for host, posts in post_by_host.items():
        entries = []
        for post in posts:
            match = UNIT_RE.search(post.command)
            if not match:
                continue
            sudo = "sudo " if match.group("sudo") else ""
            user = match.group("user") or ""
            entry = (match.group("unit"), f"{sudo}systemctl{user}",
                     f"{sudo}journalctl{user}")
            if entry not in entries:
                entries.append(entry)
        if entries:
            mapping[host] = entries
    return mapping


def select(mapping, host_filter, unit_filter):
    hosts = {h: es for h, es in mapping.items() if not host_filter or host_filter in h}
    if unit_filter:
        hosts = {h: [e for e in es if unit_filter in e[0]] for h, es in hosts.items()}
        hosts = {h: es for h, es in hosts.items() if es}
    if not hosts:
        raise click.ClickException("No host/unit matches the filters.")
    return hosts


def webui_http_code(conn):
    return conn.run(
        f"curl -s -o /dev/null -w '%{{http_code}}' "
        f"http://localhost:{WEBUI_PORT}{WEBUI_PATH}/",
        hide=True, warn=True).stdout.strip()


@click.group()
@click.option("--config", "-c", default="scripts/update_config_dev.csv",
              show_default=True, type=click.Path(exists=True))
@click.pass_context
def cli(ctx, config):
    ctx.ensure_object(dict)
    ctx.obj["map"] = build_service_map(config)


@cli.command("targets")
@click.pass_context
def targets(ctx):
    """Print the derived host -> unit map (parsing self-check)."""
    for host, entries in ctx.obj["map"].items():
        click.echo(f"{host}: " + ", ".join(
            f"{unit} [{'user' if '--user' in ctl else 'system'}]"
            for unit, ctl, _ in entries))


@cli.command()
@click.option("--host", "-H", default=None, help="Substring of the hostname.")
@click.option("--unit", "-u", default=None, help="Substring of the unit name.")
@click.pass_context
def status(ctx, host, unit):
    """ActiveState / SubState / Result / ExecStart per unit."""
    for h, entries in select(ctx.obj["map"], host, unit).items():
        click.secho(f"\n== {h}", bold=True)
        conn = Connection(h)
        for u, ctl, _ in entries:
            click.secho(f"-- {u}", dim=True)
            out = conn.run(
                f"{ctl} show --no-pager -p {SHOW_PROPS} {u}",
                hide=True, warn=True)
            click.echo(out.stdout.strip())


@cli.command()
@click.pass_context
def health(ctx):
    """is-active per unit, plus the WebUI HTTP probe. Exit 1 on any failure."""
    ok = True
    for h, entries in ctx.obj["map"].items():
        conn = Connection(h)
        for u, ctl, _ in entries:
            state = conn.run(f"{ctl} is-active {u}",
                             hide=True, warn=True).stdout.strip()
            ok = ok and state == "active"
            click.echo(f"{h} {u}: {state}")
        if any(u == WEBUI_UNIT for u, _, _ in entries):
            code = webui_http_code(conn)
            web_ok = code.isdigit() and int(code) < 500
            ok = ok and web_ok
            click.echo(f"{h} webui http: {code}")
    sys.exit(0 if ok else 1)


@cli.command()
@click.option("--out", "-o", required=True, type=click.Path(file_okay=False),
              help="Session directory to write logs into.")
@click.option("--lines", "-n", default=300, show_default=True)
@click.pass_context
def snapshot(ctx, out, lines):
    """Write status + per-unit journal tails to a dir for subagent triage."""
    os.makedirs(out, exist_ok=True)
    report = []
    for h, entries in ctx.obj["map"].items():
        conn = Connection(h)
        for u, ctl, journal in entries:
            show = conn.run(
                f"{ctl} show --no-pager -p {SHOW_PROPS} {u}",
                hide=True, warn=True).stdout
            report.append(f"### {h} :: {u}\n{show.strip()}")
            state = conn.run(f"{ctl} is-active {u}",
                             hide=True, warn=True).stdout.strip()
            report.append(f"{h} {u}: {state}")
            jrn = conn.run(
                f"{journal} -u {u} -n {lines} --no-pager -o short-iso",
                hide=True, warn=True).stdout
            safe = f"{h}__{u}".replace("@", "_").replace(":", "_")
            with open(os.path.join(out, f"{safe}.log"), "w") as f:
                f.write(jrn)
        if any(u == WEBUI_UNIT for u, _, _ in entries):
            report.append(f"{h} webui http: {webui_http_code(conn)}")
    with open(os.path.join(out, "status.txt"), "w") as f:
        f.write("\n".join(report))
    click.echo(f"wrote snapshot to {out}")


@cli.command()
@click.option("--host", "-H", default=None)
@click.option("--unit", "-u", default=None)
@click.option("--lines", "-n", default=100, show_default=True)
@click.option("--since", default=None, help="journalctl --since value, e.g. '10 min ago'.")
@click.pass_context
def logs(ctx, host, unit, lines, since):
    """Tail the journal for the selected units."""
    for h, entries in select(ctx.obj["map"], host, unit).items():
        conn = Connection(h)
        for u, _, journal in entries:
            cmd = f"{journal} -u {u} -n {lines} --no-pager -o short-iso"
            if since:
                cmd += f" --since '{since}'"
            click.secho(f"\n== {h} :: {u}", bold=True)
            click.echo(conn.run(cmd, hide=True, warn=True).stdout.strip())


@cli.command()
@click.option("--host", "-H", default=None)
@click.option("--unit", "-u", default=None)
@click.option("--yes", is_flag=True, help="Skip confirmation.")
@click.pass_context
def restart(ctx, host, unit, yes):
    """Restart the selected units, then poll until is-active confirms."""
    selected = select(ctx.obj["map"], host, unit)
    if not yes:
        click.confirm(
            f"Restart {sum(map(len, selected.values()))} unit(s) on "
            f"{len(selected)} host(s)?", abort=True)
    for h, entries in selected.items():
        conn = Connection(h)
        for u, ctl, _ in entries:
            conn.run(f"{ctl} restart {u}", hide=True, warn=True)
            state = "unknown"
            for _ in range(20):
                state = conn.run(f"{ctl} is-active {u}",
                                 hide=True, warn=True).stdout.strip()
                if state == "active":
                    break
                time.sleep(1)
            click.echo(f"{h} {u}: {state}")


if __name__ == "__main__":
    cli()
