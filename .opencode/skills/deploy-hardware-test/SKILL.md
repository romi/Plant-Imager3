---
name: deploy-hardware-test
description: Use when testing Plant-Imager3 on the real deploy hardware over SSH — update with system_updater.py, drive the WebUI with Playwright, tunnel a local fsdb_rest_api to the controller, read journalctl, check/restart systemd user services, and triage logs via a subagent. Triggers on deploy hardware, real rig test, plant-imager.biologie, mellitus webui, picamera1, remote webui, systemctl --user on hardware, hardware smoke test.
---

# Deploy Hardware Test (Plant-Imager3)

On-hardware verification loop. Companion to `e2e-webui-timelapse` (dummy stack)
— same assertion discipline, but the oracle is `journalctl` + `systemctl` on
the real machines. Raw logs are triaged by a subagent; the main agent keeps only
findings (section 6).

Run the `remote_services.py` / `system_updater.py` commands from the
`plant-imager` conda env — base Python lacks `fabric`.

## 1. Topology

| Host | Role | Services |
|------|------|----------|
| `romi@plant-imager.biologie.ens-lyon.fr` | Controller + WebUI | `plant-imager-app.service`, `plant-imager-webui.service` (`systemctl --user`) |
| `romi@picamera1.biologie.ens-lyon.fr` | Camera Pi | `picamera-server.service`, `picamera-mqtt-agent.service` (`sudo systemctl`) |
| `romi@picamera2.biologie.ens-lyon.fr` | Camera Pi | `picamera-server.service`, `picamera-mqtt-agent.service` (`sudo systemctl`) |

- Unit/host map and each unit's user-vs-system scope are derived from
  `scripts/update_config_dev.csv` (`post:` section) — never hardcode a second
  inventory. Controller units are user services; Pi units are system services
  reached with passwordless `sudo`.
- Controller RPC binds `tcp://localhost:14567` on the controller only — reach
  it through the WebUI, never open the port.

### WebUI access (pick one)

- **A — public HTTPS (production-like):** `https://mellitus.biologie.ens-lyon.fr/webui/`
  (mellitus reverse-proxies the controller). If Playwright reports a TLS error,
  it's the seuil cert — enable ignoreHTTPSErrors for this run only. If `curl`
  from the dev machine gets `Connection refused` on 443, the proxy is unreachable
  from here — use B.
- **B — SSH tunnel (test-data runs):**
  ```bash
  ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
      -L 18080:localhost:8080 romi@plant-imager.biologie.ens-lyon.fr &
  echo $! > /tmp/pi3-tunnel.pid
  ```
  then `http://localhost:18080/webui/` (trailing slash; plain HTTP, no cert).
  Kill with `kill $(cat /tmp/pi3-tunnel.pid)` — never `pkill -f ssh`.

### PlantDB during tests

Production webui points at `mellitus.../plantdb`. For test runs the FSDB lives
**on the dev machine** and is reverse-tunneled to the controller so the
controller's app + webui both see it as `localhost`:

```bash
# 1. local FSDB (pick LOCAL_PORT to match the dataset workflow)
fsdb_rest_api --host localhost --port <LOCAL_PORT> --test ...
# 2. reverse tunnel: controller:<REMOTE_PORT> -> dev:<LOCAL_PORT>
ssh -N -T -R <REMOTE_PORT>:localhost:<LOCAL_PORT> romi@plant-imager.biologie.ens-lyon.fr &
```

**Point the WebUI at the tunnel:** open the PlantDB modal from the navbar
(`#plantdb-cfg-button`), set hostname `localhost`, port `<REMOTE_PORT>`, empty
prefix and SSL off, then **Test connexion** (the modal auto-closes on success)
and **Load datasets**. The navbar badge shows the scan count. This config is
persisted server-side and survives a webui restart — no need to stop the unit or
run it manually. The modal defaults to HTTP even when the unit's `ExecStart`
has `--plantdb-ssl True`, so set SSL explicitly to match your tunnel.

## 2. Safety rails (real hardware, non-negotiable)

- **Motion is real.** CNC, rail, lights and cameras move when a timelapse runs.
  T0/T1 are motion-free; T2 needs explicit user consent for this session.
- Read before acting: capture a `snapshot` *before* any restart/state change,
  and again after.
- Never reboot a host, never edit device files, never write/delete PlantDB
  datasets. `systemctl`/`sudo systemctl restart <unit>` (and stopping/starting
  the webui unit for the PlantDB override) is the only mutation besides the
  updater.
- Restart one unit at a time and confirm `is-active` before the next.
- Cameras never re-register after a failed start — restart cameras **after**
  the controller is healthy, never before.
- Single browser tab, no reloads mid-flow. End every session **IDLE** (cancel
  any timelapse; verify on UI + app journal) and close tunnels.

## 3. Preflight

1. `python scripts/remote_services.py targets` — expected map: webui+app on the
   controller, one picamera-server per Pi. Empty/partial ⇒ CSV changed.
2. Start the FSDB + reverse tunnel (section 1) if testing with local data.
3. `python scripts/remote_services.py health` — every unit `active`, webui
   HTTP `< 500`. Triage (section 7) before opening a browser.
4. `python scripts/remote_services.py snapshot -o test-artifacts/<date>-before`.

## 4. Test tiers

- **T0 — read-only:** `health`/`status`, WebUI loads, PlantDB Test connexion,
  camera card lists the expected cameras. No action clicks.
- **T1 — non-motion (default):** login, PlantDB connect + *Load datasets*,
  dataset name, timelapse form fill + **Preview** (5 local-time rows), schedule
  in draft. Preview must not change server state — assert via journal.
- **T2 — motion (explicit consent only):** Configure + Start a *short* interval
  with advanced `on_scan_failed = fail_timelapse`, observe the first scan, then
  Cancel. Distinctive dataset base per run (`deploy_<YYYYMMDD>`). The app names
  the resulting scans `<base>_<idx>` — a base already ending in `_1` does not
  increment to `_2`.

## 5. The loop (act → observe → record)

1. Note the action time (`date -u +%H:%M:%S`).
2. Act in the WebUI (Playwright: `getByRole`; re-snapshot before each click
   batch — refs expire on re-render; real `browser_click` for state-changing
   clicks, `evaluate` only for reads).
3. Snapshot again and hand the diff to the log-triage subagent (section 6).
4. Record UI text + the subagent's findings under `test-artifacts/<date>/`.

A UI assertion with no matching journal signal is not a pass — the two
surfaces must agree.

Start requires an active PlanDB login (navbar avatar), otherwise the Start
callback returns without arming the timelapse. A Cancel issued during an
in-flight scan takes effect once that scan ends; the WebUI status can stay
stale (ZMQError in status polling) — reload the page and confirm IDLE on both
surfaces.

## 6. Log triage subagent (context discipline)

Do **not** read journal files in the main context. After a `snapshot`, delegate:

> **task(`general`)** — Log triage for Plant-Imager3 deploy test.
> Files: `test-artifacts/<date>-after/` (per-unit `*.log` + `status.txt`);
> optional "before" dir for comparison.
> My action timeline: `<TS> clicked Start`, `<TS> cancelled`, ...
> Watch-list: tracebacks, `ERROR`, `WARNING`, `CRITICAL`, `ZMQError`,
> `RPC timeout`, `Watchdog`, `stash pop failed`, `Scan in progress`,
> unhandled exception, non-active unit.
> Return ≤15 lines: one per finding `[severity] unit iso-ts — message
> (file:line)`; one verdict line per watch-list item (found/clean); and call
> out anything that correlates with my timeline or is unusual. No raw dumps.
> If a finding needs the raw lines, quote ≤3.

Store only the returned summary. Re-read a specific file yourself only for a
finding you must quote exactly.

## 7. Triage matrix

| Symptom | Check first | Action |
|---------|-------------|--------|
| webui unreachable | `health` webui unit | `logs -u plant-imager-webui.service`; restart webui |
| WebUI 500 / callback error | webui journal | if controller-related, `status` app unit |
| Cameras missing | `picamera-server` on both Pis | restart each camera unit **after** app is active |
| RPC timeout / wedged callbacks | app journal, `Type=notify` states | restart `plant-imager-app` (restarts webui via ExecStopPost) |
| Timelapse won't start | stale `SCHEDULED` on boot | cancel, verify IDLE, retry |
| Dataset/upload errors | webui `ExecStart` PlantDB target + tunnel | confirm reverse tunnel + FSDB are up |

## 8. Update flow

```bash
python scripts/system_updater.py --config scripts/update_config_dev.csv --workers 5
```

- `post:` restarts app + webui + both camera services. Stash-pop conflicts come
  back as WARNING — surface them, don't hide them.
- Any `[FAILURE]` / `[CONNECTION ERROR]` ⇒ stop; do not test a half-updated rig.
- Then `health` → `snapshot` → T0 → T1.

## 9. Report template

```
Date: <date> | commit: <short SHA on controller> | PlantDB: local FSDB via tunnel
Access: mellitus proxy | ssh -L
Health: <unit -> state, webui http code>
Tier reached: T0/T1/T2
Passed: <assertion + journal signal>
Findings: <subagent summary>
Rig left: IDLE (verified) | tunnels closed | webui unit restored
```

## 10. Playwright notes

- Refs expire on Dash re-render — re-snapshot before each click batch.
- Startup modals (PlantDB config) intercept pointer events; dismiss via Close.
- PlantDB modal auto-closes on successful Test — reopen via the navbar button
  to Load datasets.
- Credentials: the rig's WebUI account (test rig historically `admin`/`admin`)
  — confirm with the user, never assume.
