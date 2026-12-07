# Porting docs: using the autofocus plans in the optics-alignment workflow

This folder holds two Bluesky plans for the autofocus program (KB-mirror optics alignment).
They replace the raw-EPICS measurement steps of its existing code (`AI-Beamline-3ID`, built
on `Common-Libraries`; both are read-only references here and were not modified):

| Plan | Module | Replaces in the existing autofocus code |
|---|---|---|
| `diode_fly` / `run_diode_flyscan` | `flyscan_diode.py` | the bare-PV scaler scan loop of `Beamline3IDBeamManagerScan` (motor H/V + scaler counts) |
| `microscope_acquire` / `run_microscope_acquire` | `microscope_acquire.py` | the single-shot image acquisition of `GenericCamera.collect_single_shot_image` (used by `Beamline3IDBeamManagerCamera`) |

**Status:** both are tested offline (33 microscope regressions in this repo, plus
20 scaler tests in `BL_instrumentation/opt/tests`). Nothing has run on the real scaler, motors,
microscope or EPICS. The PVA image read (`_read_pva_frame`) is also checked against a real
`pvapy` stack (loopback server, `opt/tests/pva_reader_check.py`). See "Checklist for the first beamline run" at the end.

## 1. Setup

The modules are not imported by `id3c.startup`, so import them after the startup has run
(the autofocus environment already imports it, which connects the devices on the beamline network;
`id3c` must be installed there, not just `apsbits`):

```python
from id3c.startup import RE
from id3c.user.autofocus.flyscan_diode import FlyAxis, diode_fly, run_diode_flyscan
from id3c.user.autofocus.microscope_acquire import (
    microscope_acquire,
    run_microscope_acquire,
)
```

- Devices are looked up **by name in the instrument registry** (like the other `id3c.user`
  plans) or passed as objects. A name used before the startup has run raises a clear error.
- Defaults: diode on scaler `"scaler_c"` (`3ids:scaler1.S3`), ion chamber
  `"scaler_b.channels.chan02.s"` (`3ida:scaler1.S2`), the same PVs as the EPICS scan code;
  microscope `"pg3_camera"` (`3IDPG3:`, from
  `devices_camera.yml`; the registry name keeps "camera").
- Neither plan opens a Bluesky run: no documents, nothing to Tiled/databroker, no `scan_id`.
  Hardware is still driven through the RunEngine.

### Getting results out of a plan

`RE(plan)` returns only run uids, and with no run that means nothing useful. The plans
*return* their results, so:

- from blocking code (the autofocus scripts), use the helpers `run_diode_flyscan(RE, ...)` and
  `run_microscope_acquire(RE, ...)`; they run the plan and hand back its return value;
- inside your own plan, write `result = yield from diode_fly(...)`;
- `RE(diode_fly(...))` / `RE(microscope_acquire(...))` run fine but discard the results.
  `RE(...)` cannot be made to return them: `call_returns_result` is fixed when the RunEngine
  is created.

### Pause and abort

Ctrl-C pauses the RunEngine with hardware possibly still moving or acquiring. Call
`RE.abort()`, which stops the motors/microscope and restores every setting the plan changed.
Do not `RE.resume()`: a half-flown scan or half-taken image is not resumable.

## 2. Where the plans fit in the alignment workflow

The autofocus loop is: measure the beam, estimate the shift needed, move the KB mirror axes, measure
again, normalizing against the ion-chamber flux. The plans cover the two *measure* steps.

| Alignment step | Existing code today | With these plans |
|---|---|---|
| Image of the beam | `GenericCamera.collect_single_shot_image` (raw `epics.PV`, `time.sleep`) | `run_microscope_acquire(RE, exposure_time=...).image` reads the frame from the PVA stream the way he does (float32, nothing saved); add `save_files=True` and a `file_path` to also get a TIFF |
| Edge / line scan across the beam | scaler `3ids:scaler1` + motors `3idxps1:m4` (H) and `3idc:m42` (V) via PVs | `run_diode_flyscan(RE, [FlyAxis("sample_stage.xprime", a, b)], ...)` for H, `"sample_stage.base_y"` for V |
| Flux normalization | initial/current `3ida:scaler1.S2` reads | the same PV, read once per point into the `ion_chamber` list (not triggered; see below); divide per point |
| Move KB mirror axes | KB motor PVs | not covered: the KB motors are not Bluesky devices yet (`kb_mirrors` is a separate device file) |

The autofocus H/V motors are already Bluesky devices here: `3idxps1:m4` is `sample_stage.xprime`
and `3idc:m42` is `sample_stage.base_y`. Reuse them rather than declaring new motors.

A typical use, one alignment iteration:

```python
# 1. image of the beam on the microscope
image = run_microscope_acquire(RE, exposure_time=0.1).image   # float32 (ny, nx); nothing saved

# 2. horizontal edge scan with the diode; ion chamber normalizes it
diode, ic, pos = run_diode_flyscan(
    RE,
    [FlyAxis("sample_stage.xprime", -0.2, 0.2)],
    n_points=80,
    t_count=0.05,
    taxi_allowance=0.02,
)
profile = [d / i for d, i in zip(diode, ic)]  # guard against ic == 0 in real code

# 3. feed `image` / (pos, profile) to the autofocus analysis, move the mirrors as it
#    directs, and repeat
```

Or compose them in one plan so interlocks and moves happen first:

```python
def alignment_measure():
    # yield from <plan that moves laser_optics OUT>   # placeholder; only if omega is flown
    shot = yield from microscope_acquire(exposure_time=0.1)   # shot.image
    diode, ic, pos = yield from diode_fly(
        [FlyAxis("sample_stage.xprime", -0.2, 0.2)], n_points=80, t_count=0.05
    )
    return shot.image, diode, ic, pos
```

**Things to settle with the autofocus code owners before wiring this in:**

- **Which scaler (settled 2026-12-07).** The defaults now match the autofocus EPICS scan code
  (`kb/driver/beam_manager.py` INI fallbacks): diode `3ids:scaler1.S3` (`PV-Counts`,
  `scaler_c`, triggered per point) and flux `3ida:scaler1.S2` (`Flux-PV-Name`, `scaler_b`,
  only read). The earlier defaults (`3ida:scaler1.S3`, from a meeting) are the likely reason
  the first beamline run read only background. The autofocus INI file
  (`.beamline-controller.json`) can override those fallbacks; check it on the beamline.
- **Image reading.** `microscope_acquire` returns the array his `_get_image_stream_data` has
  right after `_, image, ... = adu.reshapeNtNdArray(PV_stream.get(''))` and
  `copy.deepcopy(image).astype(np.float32)` (the same two lines): float32, shape `(ny, nx)`.
  Everything after that line stays his: the `h_coord`/`v_coord` axes from the pixel size,
  `apply_transformations(... image_ops)`, and the HDF5 save. TIFFs are written only with
  `save_files=True`.
- **Return shape.** `motor_values` is a list of floats for one axis and a list of tuples for
  several; confirm his code is fine with that.
- **Python entry point.** `RE` must be the startup's RunEngine, in one process at a time.

## 3. `diode_fly`: scaler fly scan

### What it measures

`diode_fly(axes, *, n_points, t_count, ...)` flies one or more axes while the scaler counts,
and returns three equal-length lists (entry `i` is the same point):

- `diode_values`: scaler channel for the diode (default `3ids:scaler1.S3`, `scaler_c` `chan03`)
- `ic_values`: ion-chamber channel (default `3ida:scaler1.S2`, `scaler_b` `chan02`, read
  only), which normalizes the diode
- `motor_values`: position of the point: floats for one axis, tuples for several

How it works:

1. Before anything is touched it reads each axis' acceleration time and rejects ranges that
   are outside the soft limits whatever the speed. It saves the motor velocity and the
   scaler's preset time and count mode.
2. The scaler goes to `OneShot` with `preset_time = t_count`. Unless `overhead=` is given, it
   **measures the per-point overhead**: one untimed warm-up point, then `overhead_trials`
   (default 3) timed point cycles with the axes parked (same reads and trigger as the fly);
   `overhead = mean cycle - t_count`, logged at DEBUG as `diode_fly: measured overhead ...`.
3. It computes the scan velocity, `step / ((t_count + overhead) * (1 + gate_margin))` with
   `step = |end - start| / n_points` (gated, the default; free mode drops the margin), and the
   run-up/run-out positions (gated mode adds two cycles of run-out for late points), and checks soft limits, the velocity ceiling (where the PV
   exposes one) and the floor: the motor record raises any `VELO` below `VBAS` to `VBAS`,
   so a scan slower than the base speed is refused before anything moves (`VBAS` is read
   read-only from the record; skipped if it cannot be read). The axes taxi to the run-up position, the scan velocity is set, and the
   axes start toward the run-out position.
4. **Gated (default):** the span is cut into `n_points` cells; for point `k` the plan polls
   the first axis' readback until it crosses the gate that centres the count in cell `k`,
   then takes the point. If a cycle ran long and the axis is already past the gate, the
   point is taken at once and named in the scan's summary WARNING; the 20% margin lets the
   next points catch up. Exactly `n_points` points come back, or RuntimeError if the axes
   reach the end of their travel first. **Free (`mode="free"`):** back-to-back counts.
   Taking a point: read position, trigger the scaler (the
   call returns when the count ends, `t_count` s later), read position, then read the diode
   and ion-chamber channels (the ion chamber on another scaler is read as-is, never
   triggered). The point's position is the mean of the two readbacks.
   **Backlash:** a motor record with `BDST != 0` stops `|BDST|` short of a target and
   covers the rest in a separate fast move at `BVEL`. On the first two beamline runs
   (`3idxps1:m4`, `BDST` ~0.1) that leg landed inside the span: the motor jumped over the
   last third, giving 11-13 of 21 points. The plan reads `BDST` (read-only, `<record>.BDST`)
   and `DIR`: the sign of `BDST` is in dial coordinates, so with `DIR = Neg` it is flipped
   (3idxps1:m4 has `BDST = -0.1`, yet stops short on user-positive moves). It then extends
   the run-out by `|BDST|` when scanning in the backlash direction; scanning
   against it, the motor overshoots the run-out at scan speed and comes back, so only the
   limit check includes it. Override per axis with `FlyAxis(..., backlash=...)` (user
   coordinates). Cost: the motor travels `|BDST|` more at scan speed (~7 s at 0.014/s).
5. Free mode drops points outside `[start, end]` (run-up/run-out). Settings are restored at
   the end, also after an abort.

**Ion chamber on another scaler.** By default the ion chamber (`3ida:scaler1.S2`) is not on
the triggered scaler, so `diode_fly` doesn't touch that scaler (others use it): each point
gets its latest value, from whatever counting `3ida:scaler1` is doing (normally auto-count).
That matches the EPICS code, which also just reads it. The diode/IC ratio is then not from
one count window, and a stale value (scaler not counting) normalizes nothing. If an IC
channel exists on `3ids:scaler1`, pass it (`ion_chamber=oregistry["scaler_c"].channels.chanNN.s`)
to get both from the same count.

**Limitation: each point integrates only its own `t_count` window, not the whole cell.**
The scaler integrates the diode over the count (counts, i.e. charge, not an instantaneous
value), while the axis moves `velocity * t_count`. Between counts nothing is counted: the
trigger round trip, the reads and, in gated mode, the wait for the next gate. With the
default margin each count covers about `1 / 1.2` = 83% of its cell (1% dead time measured
on the beamline, so ~82%); free mode covers ~99% but cannot fix the number of points.
Keep `velocity * t_count` small compared
with the feature you want to resolve. A gap-free scan would need the scaler to count
continuously and take step values as differences of cumulative counts; that is not
implemented.

### Arguments

```python
diode, ic, pos = run_diode_flyscan(
    RE,
    [FlyAxis("sample_stage.xprime", -0.5, 0.5)],
    n_points=50,
    t_count=0.1,
    taxi_allowance=0.05,
    # scaler="scaler_c",                          # default: 3ids:scaler1 (triggered)
    # diode=scaler.channels.chan03.s,             # default: 3ids:scaler1.S3
    # ion_chamber="scaler_b.channels.chan02.s",   # default: 3ida:scaler1.S2 (read only)
)
```

| Argument | Meaning |
|---|---|
| `RE` | The RunEngine that executes the plan (the startup's). |
| `axes` | List of `FlyAxis(motor, start, end)`. `motor` is a registry name (e.g. `"sample_stage.xprime"`) or an `EpicsMotor`. `end < start` flies backwards. Several axes fly together on a straight diagonal, each crossing its span in the same time. |
| `n_points` | Number of points. Gated mode (default) returns exactly this many, centred on equal cells of the span, or raises. With `t_count`, the overhead and the margin it sets the speed: the span is crossed in `n_points * (t_count + overhead) * 1.2` (here, with 0.03 s overhead, 7.8 s, so 1.0 / 7.8 s = 0.13 units/s). |
| `mode=` | `"gated"` (default, exact count) or `"free"` (back-to-back counts, about `n_points`). |
| `gate_margin=` | Gated mode: spare fraction per cycle, default 0.2. Smaller covers more of each cell but makes late points likelier. |
| `t_count` | Counting time of each point in seconds (the scaler preset time). |
| `taxi_allowance` | Extra run-up/run-out distance (motor units) beyond the distance needed to reach full speed, so the motor is at constant speed on entering the span. Default 0. |
| `scaler=` | Scaler triggered for every point, registry name or object; default `"scaler_c"` (`3ids:scaler1`). |
| `diode=` | Diode channel, signal or registry name, e.g. `scaler.channels.chan04.s`; must be a channel of the triggered scaler (checked before anything moves). Default `chan03` (`.S3`). |
| `ion_chamber=` | Flux channel, signal or registry name; default `"scaler_b.channels.chan02.s"` (`3ida:scaler1.S2`). On the triggered scaler it comes from the same count; anywhere else it is read per point, not triggered. |
| `overhead=` | Seconds per point outside the count (trigger round trip, reads). Default `None`: measured just before each fly, costing `(overhead_trials + 1) * (t_count + overhead)` s. Give a number (e.g. from an earlier log line) to skip it; `0` = old uncompensated speed (fewer points). |
| `overhead_trials=` | Timed cycles for the measurement; default 3. |
| `return_to_start=` | Default `False`: axes stay at their run-out position. If `True`, each flown axis returns to where it was before the fly, also after an abort. |

Any motor with `user_readback`, `velocity` and `acceleration` signals works. Motor velocity,
scaler preset time and count mode are always restored, also after an error or abort.

### Things to know

- The scaler must be free (nothing else counting); it is put in `OneShot` mode during the run.
- Channels are named `chan02`, `chan03`, ... (zero-padded) on `ScalerCH`.
- `sample_stage.omega` is an `InterlockedEpicsMotor`: if `laser_optics` is not OUT the move is
  refused (`MotionInterlock`) and settings are restored. Run the interlock plan first.
- Don't move the same motor from raw-PV code while the scan runs.
- KB mirror motors are not Bluesky devices yet, so only `sample_stage`-type axes fly today.

## 4. `microscope_acquire`: one verified PVA image

```python
image = run_microscope_acquire(RE, exposure_time=0.1).image
shot = run_microscope_acquire(
    RE, "/home/sector3/s3ida/pg3/", "align", exposure_time=0.1,
    save_files=True, file_number=1,
)
```

Returns `MicroscopeShot(image, file)`: a private float32 mono `(ny, nx)` array and
an IOC TIFF path (`None` by default). No Bluesky run is opened. The signature is:

```python
microscope_acquire(file_path=None, file_name=None, *, microscope="pg3_camera",
                   exposure_time=None, save_files=False, file_number=1,
                   pixel_format=None, pva_pv=None)
```

`file_path` is an existing IOC directory and is required only when saving.
`file_name` defaults to `sample_<exposure in ms>ms`. The plugin's existing TIFF
filename template is used; an existing file can be overwritten. `exposure_time`
and `pixel_format` default to keeping their current values. `pva_pv` defaults to
the plugin's `PvName_RBV`, rather than assuming its name from the CA prefix.

### Why the acquisition waits and checks identity

The camera stops, then every declared ancestor of PVA/TIFF is drained upstream
first using `NumQueuedArrays`, which includes executing callbacks. A quiet PVA
counter or an empty input queue alone can miss an old frame still processing in
a transform. Undeclared/cyclic upstreams and enabled plugin sorting are rejected;
sorting buffers are not covered by callback queue counts.

TIFF autosave stays off during the shot. The plan requires exactly one new camera
frame and one new PVA frame, waits for acquisition and plugin completion, and
compares the returned NTNDArray's unique ID and EPICS timestamp with the PVA plugin.
Pixels and metadata come from the same PVA object. Camera IDs are not assumed to
be equal to the camera's array counter.

When saving, TIFF must hold that same frame. Its callbacks are disabled to freeze
the verified buffer; an explicit `WriteFile` command waits for EPICS put completion
and writer idle, then checks `WriteStatus`/`WriteMessage`. This catches delayed write
errors that a file-number increment or a fixed sleep cannot. The returned path is
`FullFileName_RBV` from the IOC.

### Restoration and failure behavior

Before any change, the plan snapshots image/trigger mode, any requested exposure
or pixel-format change, and the TIFF settings it changes. It temporarily selects
Internal trigger mode (0). Memory-only shots disable TIFF callbacks and autosave;
save requests buffer with autosave off and write only after frame verification.
Active TIFF capture/writing and active Single/Multiple camera acquisitions are rejected
before mutation: open file buffers and partly completed sequences cannot be reconstructed
by restoring settings.

Cleanup first confirms camera idle, drained plugins, and writer idle. Independent
settings are restored individually; one failed PV does not skip the others.
Autosave/callback enable are restored last and live view resumes only after those
restorations succeed. If stopping/draining fails, dependent settings are left alone
to avoid changing camera mode or filenames during an exposure/write. Failures raise;
if acquisition and restoration both fail, an `ExceptionGroup` preserves both errors.

Requires the existing `pvapy` installation and the configured ADCore 3.4 queue,
identity and TIFF command/status PVs. Regression tests are in
`src/id3c/tests/test_microscope_acquire.py` (also collected from `opt/tests`).
**Output while running:** one log line per scan, INFO `diode_fly: 21 of 21 point(s) in
23.4 s (gated, overhead 0.006 s)`, or one WARNING naming the late points. An unreadable
BDST is also a warning. Everything else (measured overhead, backlash, each late point,
velocity) is DEBUG: `logging.getLogger("id3c.user.autofocus.flyscan_diode").setLevel("DEBUG")`.

Beamline verification is still required; tests never connect to beamline PVs.

## 5. Checklist for the first beamline run

Both plans are unverified on hardware. Things to confirm:

- `ScalerCH` one-shot `trigger()` (ophyd puts `.CNT=1`, done when the count ends; needs
  `count_mode = OneShot`, which the plan sets), and the measured per-point overhead (DEBUG log line;
  first real run, 2026-12-07, implied ~0.3 s at `t_count=0.5`: 13 of 21 points kept, before
  compensation) is stable from scan to scan.
- The diode is on `3ids:scaler1.S3` and the flux on `3ida:scaler1.S2` (check `.NM3` / `.NM2`
  and the autofocus `.beamline-controller.json`), and `3ida:scaler1` is auto-counting so `.S2` is fresh.
- `channels.chan<N>.s` reads are fresh (not monitored).
- Motor backlash: the plan logs `BDST` per axis (`caget <motor>.BDST .BVEL` to compare).
- Microscope enum strings the plan sets (`"Single"`/`"Multiple"`, `"Enable"`, `"Yes"`) and the
  `pixel_format` values; that explicit TIFF `WriteFile` put completion waits for
  writing/closing; that restored settings reproduce the saved readbacks (paths may
  carry a trailing `/`); that every declared camera/plugin `NumQueuedArrays` drains;
  that PVA/TIFF IDs and EPICS timestamps match the NTNDArray. Check image orientation
  against live view. Use the existing environment with `pvapy` available.

Suggested order:

1. **Diode fly:** one slow axis, small range, few points. Check the three lists have equal
   length, positions increase steadily, diode/ion chamber look sensible. Then a longer
   range, two axes, and finally omega (interlock out).
2. **Microscope:** read the current settings; take one image (default, nothing saved) and
   check the array shape/dtype/content against the live view and that it is the *new* frame;
   read the settings again and confirm they match; call it 3 times in a row (each image new?);
   then `save_files=True` with a known-good `file_path`: check the file and the returned
   path; with live view running, confirm it stops for the shot and comes back; start a long acquisition, `RE.abort()` it,
   and confirm the microscope stops and the settings return.
