"""``diode_fly``: fly axes while counting a diode on a scaler, normalized by an IC.

``diode_fly`` is an ordinary Bluesky plan.  Its return value (what ``yield from``
gives you) is ``(diode_values, ic_values, motor_values)``, three lists of equal
length where entry ``i`` belongs to the same point:

* ``diode_values`` -- diode, counted on the triggered scaler (default
  ``3ids:scaler1.S3``, ``scaler_c`` channel 3)
* ``ic_values``    -- ion chamber, which normalizes the diode (default
  ``3ida:scaler1.S2``, ``scaler_b`` channel 2, read but not triggered)
* ``motor_values`` -- axis position of the point: a float for one axis, a tuple of
  floats (one per axis, in ``axes`` order) for several

A point is one scaler count of ``t_count`` seconds.  The PVs match the autofocus
program's EPICS scan code (``PV-Counts`` / ``Flux-PV-Name``).  The ion chamber sits on
another scaler, so it is read as-is at each point, never triggered (other users of the
3-ID-A scaler are left alone); pass an ``ion_chamber`` channel of the triggered scaler
to get both from the same count instead.  The point's position is the mean of the
axis readback just before and just after the count, i.e. the middle of the count.

Two modes.  ``mode="gated"`` (default) returns exactly ``n_points`` points: the span is
cut into ``n_points`` equal cells and count ``k`` starts when the first axis crosses
the gate that centres it in cell ``k``; a point that cannot start on time (a slow
cycle) is taken late and logged.  ``mode="free"`` counts back-to-back and keeps the
points that land inside every axis' ``[start, end]``, so their number varies.

No Bluesky *run* is opened (no ``open_run``), so the RunEngine emits no documents:
nothing reaches Tiled/databroker, the NeXus writer or any other subscriber, and no
``scan_id`` is used.  Motors and scaler are still driven through the RunEngine, and
all hardware reads and writes are messages (``bps.rd``/``mv``/``trigger``), never a
direct
``.get()``/``.put()`` (only cached metadata such as ``limits`` is read directly).

Devices are looked up by name in the instrument registry (``oregistry``, as in the other
``id3c.user`` plans), or passed as objects.  Defaults: scaler ``"scaler_c"``
(``3ids:scaler1``), ion chamber ``"scaler_b.channels.chan02.s"``, motors by
registry name such as ``"sample_stage.xprime"``.

Run it through the RunEngine like any other plan -- ``RE(diode_fly(...))`` -- but note
that ``RE(...)`` returns only run uids (there is no run here), so to *get the lists* use
:func:`run_diode_flyscan`, or ``yield from diode_fly(...)`` inside your own plan (so
interlock moves etc. simply come before it)::

    from id3c.startup import RE
    from id3c.user.autofocus.flyscan_diode import FlyAxis, run_diode_flyscan

    diode, ic, pos = run_diode_flyscan(
        RE, [FlyAxis("sample_stage.xprime", -0.5, 0.5)],
        n_points=50, t_count=0.1, taxi_allowance=0.05)
"""

import logging
import time
from dataclasses import dataclass
from typing import Any
from typing import Optional

from bluesky import plan_stubs as bps
from bluesky import preprocessors as bpp
from bluesky.utils import plan

from ._registry import find_device

logger = logging.getLogger(__name__)

__all__ = ["FlyAxis", "diode_fly", "run_diode_flyscan"]

# --- Axes: what moves, and how fast ---------------------------------------------------
# An axis is an EpicsMotor or anything shaped like one: settable, with
# ``user_readback``, ``velocity`` and ``acceleration`` (seconds to reach ``velocity``)
# signals, and optionally ``limits``.  All axes of one fly cross their own start -> end
# span in the same time, ``n_points * (t_count + overhead)`` (times ``1 + gate_margin``
# in gated mode), so a 2-axis fly is a straight diagonal.  ``overhead`` is the
# per-point time spent outside the count (trigger round trip, readbacks); the plan
# measures it unless it is given.
# The helpers below are pure arithmetic on values the plan has already read; they never
# touch hardware.


@dataclass
class FlyAxis:
    """One axis to fly: move ``device`` from ``start`` to ``end``.

    ``device`` is an ``EpicsMotor`` or its registry name (e.g.
    ``"sample_stage.xprime"``).  ``end < start`` flies in the negative direction.
    ``name`` defaults to ``device.name`` and must be unique among the axes of one fly.
    ``backlash`` is the backlash distance in *user* coordinates: its sign is the
    direction of the motor's final approach in user units.  Default None reads it
    from the motor record (``BDST``, whose sign is in dial coordinates, flipped when
    ``DIR`` is ``Neg``), so set it only to override.
    """

    device: Any
    start: float
    end: float
    name: Optional[str] = None
    backlash: Optional[float] = None

    def __post_init__(self):
        """Resolve a registry name and check the device looks like a motor."""
        self.device = find_device(self.device)
        for attr in ("user_readback", "velocity", "acceleration"):
            if not hasattr(self.device, attr):
                raise TypeError(
                    f"{self.device!r} is not a motor (no .{attr}); cannot fly it"
                )
        if self.name is None:
            self.name = self.device.name
        if self.start == self.end:
            raise ValueError(f"axis {self.name!r}: start == end ({self.start:g})")


@dataclass(frozen=True)
class AxisGeometry:
    """Motion of one axis (engineering units, seconds)."""

    start: float
    end: float
    direction: int  # +1 or -1
    velocity: float  # always positive
    accl: float  # seconds to reach velocity
    p_initial: float  # run-up position, before ``start``
    p_final: float  # run-out position, after ``end`` (the fly move's target)
    backlash: float = 0.0  # signed, user coordinates (BDST with DIR applied)

    @property
    def extremes(self):
        """Farthest points the axis may reach before / after the span.

        A motor record with ``BDST != 0`` overshoots a target by ``|BDST|`` when it
        approaches against the backlash direction, then comes back slowly.  The taxi
        to ``p_initial`` may approach either way, so allow it there; past ``p_final``
        it happens only when the scan runs against the backlash direction.
        """
        b = abs(self.backlash)
        over = b if self.direction * self.backlash < 0 else 0.0
        return (
            self.p_initial - self.direction * b,
            self.p_final + self.direction * over,
        )

    @property
    def window(self):
        """``(low, high)`` of the span whose points are kept."""
        return (min(self.start, self.end), max(self.start, self.end))

    @property
    def travel_time(self):
        """Time to go ``p_initial -> p_final`` (used for a generous timeout).

        Includes a possible backlash overshoot past ``p_final``, made at the scan
        velocity, and its return.
        """
        travel = abs(self.p_final - self.p_initial) + 2 * abs(self.backlash)
        return travel / self.velocity + 2 * self.accl


def _compute_axis_geometry(
    axis, duration, accl, taxi_allowance=0.0, backlash=0.0, extra_runout=0.0
):
    """Velocity and run-up/run-out positions for ``axis`` to cross start->end in
    ``duration``.

    ``velocity = |end - start| / duration``.  Reaching it takes ``0.5 * velocity *
    accl`` of distance; the axis is parked that far (plus ``taxi_allowance``) before
    ``start`` and runs out the same distance beyond ``end``.

    ``backlash`` is the user-coordinate backlash (``BDST``, sign flipped when the
    record's ``DIR`` is ``Neg``).  When the scan runs in the backlash
    direction, the record stops ``|BDST|`` short of the target and covers the rest
    in a separate move at the backlash speed (``BVEL``, usually far faster), so the
    run-out is extended by ``|BDST|`` to keep that slow-down and jump past ``end``.
    ``extra_runout`` is added to the run-out only (room for late gated points).
    """
    if duration <= 0:
        raise ValueError(f"duration={duration:g} must be positive")
    if taxi_allowance < 0:
        raise ValueError(f"taxi_allowance={taxi_allowance:g} must be non-negative")
    if accl < 0:
        raise ValueError(
            f"axis {axis.name!r}: acceleration time {accl:g} s is negative"
        )
    direction = 1 if axis.end > axis.start else -1
    velocity = abs(axis.end - axis.start) / duration
    margin = 0.5 * velocity * accl + taxi_allowance
    extra = abs(backlash) if direction * backlash > 0 else 0.0
    return AxisGeometry(
        start=axis.start,
        end=axis.end,
        direction=direction,
        velocity=velocity,
        accl=float(accl),
        p_initial=axis.start - direction * margin,
        p_final=axis.end + direction * (margin + extra + extra_runout),
        backlash=float(backlash),
    )


_FIELD_SIGNALS = {}  # PV name -> EpicsSignalRO, made once and reused (stays connected)
_CONNECT_TIMEOUT = 5.0


def _record_field_signal(device, field):
    """Read-only signal for motor-record ``field`` (e.g. ``"BDST"``), or None.

    ``ophyd.EpicsMotor`` has no component for it, so one is made from the record
    name (``user_readback.pvname`` minus ``.RBV``) and cached per PV.  A device with
    its own signal of that name in lower case (e.g. a simulator's ``bdst``) uses
    that.  Only ever read, never written.  Call :func:`_ensure_connected` (or
    ``wait_for_connection``) before reading it.
    """
    sig = getattr(device, field.lower(), None)
    if sig is not None:
        return sig
    pvname = getattr(getattr(device, "user_readback", None), "pvname", None)
    if not isinstance(pvname, str) or not pvname.endswith(".RBV"):
        return None
    pv = f"{pvname[: -len('.RBV')]}.{field}"
    sig = _FIELD_SIGNALS.get(pv)
    if sig is None:
        from ophyd import EpicsSignalRO

        name = f"{device.name}_{field.lower()}"
        sig = _FIELD_SIGNALS[pv] = EpicsSignalRO(pv, name=name)
    return sig


def _backlash_signal(device):
    """Read-only ``BDST`` (backlash distance) signal of a motor record, or None."""
    return _record_field_signal(device, "BDST")


def _base_speed_signal(device):
    """Read-only ``VBAS`` (base speed) signal of a motor record, or None."""
    return _record_field_signal(device, "VBAS")


def _read_base_speed(device, axis_name):
    """``VBAS`` of the axis, or 0.0 if it cannot be read (best effort).

    The motor record raises any ``VELO`` below ``VBAS`` to ``VBAS``, so a scan
    slower than that would silently fly too fast.
    """
    sig = _base_speed_signal(device)
    if sig is None:
        return 0.0
    try:
        if not getattr(sig, "connected", True):
            sig.wait_for_connection(timeout=_CONNECT_TIMEOUT)
        return float((yield from bps.rd(sig)))
    except Exception as exc:  # not essential: the velocity put still checks itself
        logger.debug("diode_fly: cannot read VBAS of %s (%s)", axis_name, exc)
        return 0.0


def _ensure_connected(sig, axis_name):
    """Wait for a signal made on the fly to connect before it is read.

    ``read()`` raises DisconnectedError at once if ophyd has not yet seen the
    connection callback, even when the channel itself is up (a new signal object
    on an already-connected PV): seen on the beamline, 2026-12-07.  Assuming no
    backlash instead would silently bring the missing-points problem back.
    """
    if getattr(sig, "connected", True):
        return
    try:
        sig.wait_for_connection(timeout=_CONNECT_TIMEOUT)
    except Exception as exc:
        raise RuntimeError(
            f"diode_fly: cannot connect to {getattr(sig, 'pvname', sig.name)} for axis"
            f" {axis_name!r} within {_CONNECT_TIMEOUT:g} s; pass"
            " FlyAxis(..., backlash=<user-coordinate BDST>) to skip reading it"
        ) from exc


def _user_backlash(device, bdst):
    """Convert the record's ``BDST`` (dial sign) to user coordinates.

    The motor record approaches every target from the dial direction given by the
    sign of ``BDST``; with ``DIR = Neg`` (user = -dial) that is the opposite user
    direction.  Seen on 3idxps1:m4 (``BDST = -0.1``): user-positive moves stopped
    0.1 short and finished at ``BVEL``.  A device without ``user_offset_dir`` is
    taken as ``DIR = Pos``.
    """
    dir_sig = getattr(device, "user_offset_dir", None)
    if dir_sig is None or not bdst:
        return bdst
    direction = yield from bps.rd(dir_sig)
    return -bdst if direction in (1, "Neg") else bdst


def _check_axis_limits(axis, geom, vbas=0.0):
    """Raise ValueError if the run-up/run-out range or the velocity is unreachable.

    Soft limits come from ``device.limits`` ((0, 0) means "no limits", as in the motor
    record); the velocity ceiling from ``device.velocity.limits`` (the PV's control
    limits) when the signal provides them; the floor from ``vbas`` (the record's
    base speed) when given.
    """
    limits = getattr(axis.device, "limits", None)
    if limits is not None and tuple(limits) != (0, 0):
        low, high = limits
        for label, p in zip(("run-up", "run-out"), geom.extremes, strict=True):
            if not low <= p <= high:
                raise ValueError(
                    f"axis {axis.name!r}: {label} position {p:g} (including backlash"
                    f" {geom.backlash:g}) is outside limits [{low:g}, {high:g}];"
                    " shrink the range or taxi_allowance."
                )
    vlimits = getattr(axis.device.velocity, "limits", None)
    vmax = vlimits[1] if vlimits else None
    if vmax and geom.velocity > vmax:
        raise ValueError(
            f"axis {axis.name!r}: scan velocity {geom.velocity:g} exceeds"
            f" VMAX {vmax:g}; use fewer points per span or a longer t_count."
        )
    if vbas and 0 < geom.velocity < vbas:
        raise ValueError(
            f"axis {axis.name!r}: scan velocity {geom.velocity:g} is below the motor's"
            f" base speed VBAS {vbas:g} (the record would run at VBAS); use fewer"
            " points, a shorter t_count or a wider range."
        )


# --- The plan -------------------------------------------------------------------


@plan
def diode_fly(
    axes,
    *,
    n_points: int,
    t_count: float,
    taxi_allowance: float = 0.0,
    scaler="scaler_c",
    diode=None,
    ion_chamber="scaler_b.channels.chan02.s",
    return_to_start: bool = False,
    overhead: Optional[float] = None,
    overhead_trials: int = 3,
    mode: str = "gated",
    gate_margin: float = 0.2,
):
    """Fly ``axes`` while counting the diode on ``scaler``, reading the ion chamber.

    Parameters
    ----------
    axes : sequence of FlyAxis
        Axes to fly together (at least one).  Each crosses ``start -> end`` in
        ``n_points * (t_count + overhead) * (1 + gate_margin)`` (gated) or
        ``n_points * (t_count + overhead)`` (free).
    n_points : int
        Number of points.  Gated mode returns exactly this many (or raises); free
        mode returns about this many (+-1; more if the overhead fluctuates).
    t_count : float [s]
        Counting time per point (the scaler preset time).
    taxi_allowance : float
        Extra run-up/run-out distance (axis units) beyond the acceleration distance.
        Motor backlash (``BDST``) is read from each motor and allowed for on top of
        this (see ``FlyAxis.backlash``); nothing on the motor is changed.
    scaler : ophyd ``ScalerCH`` or its registry name
        The scaler triggered for every point.  Default ``"scaler_c"``
        (``3ids:scaler1``, the EPICS scan's ``PV-Counts`` scaler).  Needs
        ``trigger()``, ``preset_time``, ``count_mode``, ``channels.chan<N>.s``.
    diode : readable signal or registry name, optional
        Diode channel; must belong to ``scaler`` (only the triggered scaler updates
        it).  Default ``scaler.channels.chan03.s`` (``3ids:scaler1.S3``).
    ion_chamber : readable signal or registry name
        Flux channel.  Default ``"scaler_b.channels.chan02.s"`` (``3ida:scaler1.S2``,
        the EPICS ``Flux-PV-Name``).  On ``scaler`` it comes from the same count as
        the diode; on any other device it is read as-is once per point (its latest
        value, e.g. from that scaler's auto-count) and never triggered.

    return_to_start : bool
        If True, afterwards move every flown axis back to where it was before the fly
        (at its normal velocity), also after an abort.  Default False: axes are left at
        their run-out position.  Anything else you moved beforehand is not touched.
    overhead : float [s], optional
        Time per point spent outside the count (trigger round trip, position and
        channel reads), during which the axes keep moving.  Default None: measured
        just before the fly by timing ``overhead_trials`` real point cycles (same
        reads and trigger as the fly) with the axes still parked, after one untimed
        warm-up count.  This costs ``(overhead_trials + 1) * (t_count + overhead)``
        seconds.  Pass a number to skip the measurement; ``0`` gives the old
        uncompensated velocity (fewer than ``n_points`` points).
    overhead_trials : int
        Number of timed cycles for the measurement (default 3).
    mode : {"gated", "free"}
        ``"gated"`` (default): the span is cut into ``n_points`` equal cells (step
        ``span / n_points`` along the first axis) and count ``k`` is started when the
        first axis' readback crosses the gate that puts the count's middle at the
        centre of cell ``k``.  The plan polls the readback between counts.  If a
        cycle ran long and the axis is already past the next gate, that point is
        taken at once (late) and named in the summary line; the run-out has room
        for two late cycles.  If the axes reach the end of their travel before
        all points are taken, RuntimeError is raised: never fewer points silently.
        ``"free"``: count back-to-back, keep points inside ``[start, end]``.
    gate_margin : float
        Gated mode only.  Velocity is ``step / ((t_count + overhead) * (1 +
        gate_margin))``, so each cycle fits between gates with this spare fraction
        (default 0.2: counts cover ~83% of each cell, the scan is 20% slower than
        free mode).  Smaller: more of the span counted, more late points.

    Returns
    -------
    ``(diode_values, ic_values, motor_values)`` -- see the module docstring.

    Output
    ------
    One log line per scan: INFO ``diode_fly: 21 of 21 point(s) in 23.4 s (gated,
    overhead 0.006 s)``, or a WARNING when points started late (with their indices)
    or nothing was recorded.  A BDST that cannot be read is also a warning.  The
    details (measured overhead, backlash, each late point, velocity) are DEBUG:
    ``logging.getLogger("id3c.user.autofocus.flyscan_diode").setLevel("DEBUG")``.
    """
    axes = list(axes)
    if not axes:
        raise ValueError("diode_fly needs at least one axis to fly")
    if not all(isinstance(ax, FlyAxis) for ax in axes):
        raise TypeError(
            "axes must be FlyAxis objects, e.g. FlyAxis('sample_stage.xprime', 0, 1)"
        )
    scaler = find_device(scaler)
    if int(n_points) != n_points:
        raise ValueError(f"n_points={n_points} must be a whole number")
    n_points = int(n_points)  # e.g. 21.0 from a configuration file
    if n_points < 1:
        raise ValueError(f"n_points={n_points} must be >= 1")
    if t_count <= 0:
        raise ValueError(f"t_count={t_count:g} must be positive")
    if overhead is not None and overhead < 0:
        raise ValueError(f"overhead={overhead:g} must be non-negative")
    if overhead_trials < 1:
        raise ValueError(f"overhead_trials={overhead_trials} must be >= 1")
    if mode not in ("gated", "free"):
        raise ValueError(f"mode={mode!r} must be 'gated' or 'free'")
    if gate_margin < 0:
        raise ValueError(f"gate_margin={gate_margin:g} must be non-negative")
    names = [ax.name for ax in axes]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate axis names: {names}")

    # Fail early, before the scaler or any axis is touched, on ranges that are out of
    # limits whatever the overhead: the best case (infinite duration, zero velocity)
    # needs only taxi_allowance of run-up.  The full check follows the measurement.
    accls, backlashes, base_speeds = [], [], []
    for ax in axes:
        accls.append((yield from bps.rd(ax.device.acceleration)))
        base_speeds.append((yield from _read_base_speed(ax.device, ax.name)))
        if ax.backlash is not None:
            bdst = float(ax.backlash)
        elif (sig := _backlash_signal(ax.device)) is not None:
            _ensure_connected(sig, ax.name)
            raw = float((yield from bps.rd(sig)))
            bdst = yield from _user_backlash(ax.device, raw)
        else:
            bdst = 0.0
            logger.warning(
                "diode_fly: cannot read BDST of %s; assuming no backlash (pass"
                " FlyAxis(..., backlash=...) if it has one)",
                ax.name,
            )
        backlashes.append(bdst)
        if bdst:
            logger.debug(
                "diode_fly: %s backlash %g in user units: %s",
                ax.name,
                bdst,
                "run-out extended past the backlash move"
                if (ax.end - ax.start) * bdst > 0
                else "overshoots the run-out, then returns",
            )
        _check_axis_limits(
            ax,
            _compute_axis_geometry(
                ax, float("inf"), accls[-1], taxi_allowance, backlashes[-1]
            ),
        )

    diode_sig = find_device(diode) if diode is not None else scaler.channels.chan03.s
    if ion_chamber is None:
        raise ValueError(
            "ion_chamber is required (default 'scaler_b.channels.chan02.s')"
        )
    ic_sig = find_device(ion_chamber)
    # Only the triggered scaler updates its channels.
    if getattr(diode_sig, "root", None) is not scaler:
        raise ValueError(
            f"diode {diode_sig.name!r} is not a channel of scaler {scaler.name!r}"
        )
    if getattr(ic_sig, "root", None) is not scaler:
        logger.debug(
            "diode_fly: ion chamber %s is not on %s; read as-is per point, not counted"
            " with the diode",
            ic_sig.name,
            scaler.name,
        )

    # Settings the fly changes; put back afterwards, even on abort.
    restore = [scaler.preset_time, (yield from bps.rd(scaler.preset_time))]
    restore += [scaler.count_mode, (yield from bps.rd(scaler.count_mode))]
    for ax in axes:
        restore += [ax.device.velocity, (yield from bps.rd(ax.device.velocity))]

    start_positions = []
    if return_to_start:
        for ax in axes:
            start_positions.append((yield from bps.rd(ax.device.user_readback)))

    diode_values, ic_values, motor_values = [], [], []
    late = []  # (index, how late as a fraction of a step), for the summary line
    t_begin = time.monotonic()
    statuses = []  # the axes' fly moves, so cleanup knows which are still running

    def read_point():
        # One point; the overhead measurement times exactly this cycle.
        before = []
        for ax in axes:
            before.append((yield from bps.rd(ax.device.user_readback)))
        yield from bps.trigger(scaler, wait=True)
        after = []
        for ax in axes:
            after.append((yield from bps.rd(ax.device.user_readback)))
        pos = [0.5 * (b + a) for b, a in zip(before, after, strict=True)]
        d = float((yield from bps.rd(diode_sig)))
        i = float((yield from bps.rd(ic_sig)))
        return pos, d, i

    def measure_overhead():
        yield from read_point()  # warm-up: first count after new settings may lag
        t0 = time.monotonic()
        for _ in range(overhead_trials):
            yield from read_point()
        cycle = (time.monotonic() - t0) / overhead_trials
        return max(cycle - t_count, 0.0)

    def fly():
        nonlocal overhead
        yield from bps.mv(scaler.count_mode, "OneShot", scaler.preset_time, t_count)
        if overhead is None:
            overhead = yield from measure_overhead()
            logger.debug(
                "diode_fly: measured overhead %.3f s per point (t_count %g s,"
                " %d trial(s))",
                overhead,
                t_count,
                overhead_trials,
            )
        cycle = t_count + overhead
        gated = mode == "gated"
        duration = n_points * cycle * ((1 + gate_margin) if gated else 1)
        geoms = []
        for ax, accl, bdst, vbas in zip(
            axes, accls, backlashes, base_speeds, strict=True
        ):
            v = abs(ax.end - ax.start) / duration
            late_room = 2 * cycle * v if gated else 0.0  # two late cycles of travel
            g = _compute_axis_geometry(
                ax, duration, accl, taxi_allowance, bdst, late_room
            )
            _check_axis_limits(ax, g, vbas)
            geoms.append(g)
        timeout = max(g.travel_time for g in geoms) + 30.0
        windows = [g.window for g in geoms]

        # Taxi to the run-up positions at the normal speed, then set the scan speed.
        yield from bps.mv(
            *[
                x
                for ax, g in zip(axes, geoms, strict=True)
                for x in (ax.device, g.p_initial)
            ]
        )
        yield from bps.mv(
            *[
                x
                for ax, g in zip(axes, geoms, strict=True)
                for x in (ax.device.velocity, g.velocity)
            ]
        )
        # Start all axes toward their run-out positions, then count until they arrive.
        for ax, g in zip(axes, geoms, strict=True):
            statuses.append((yield from bps.abs_set(ax.device, g.p_final, group="fly")))
        deadline = time.monotonic() + timeout
        if gated:
            yield from gated_points(geoms[0], deadline)
        else:
            while not all(st.done for st in statuses):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"axes still moving after {timeout:g} s")
                pos, d, i = yield from read_point()
                if all(lo <= p <= hi for p, (lo, hi) in zip(pos, windows, strict=True)):
                    record(pos, d, i)
        yield from bps.wait("fly")  # raises if a move failed

    def record(pos, d, i):
        diode_values.append(d)
        ic_values.append(i)
        motor_values.append(pos[0] if len(pos) == 1 else tuple(pos))

    def gated_points(g, deadline):
        # Gates on the first axis: count k starts at gate_k so its middle lands on
        # the centre of cell k.  The recorded position spans the readbacks around
        # the trigger (count + its round trip), so centre on t_count + overhead.
        lead = g.direction
        step = abs(g.end - g.start) / n_points
        half_window = 0.5 * g.velocity * (t_count + overhead)
        readback = axes[0].device.user_readback
        for k in range(n_points):
            gate = g.start + lead * ((k + 0.5) * step - half_window)
            waited = False
            while True:
                r = yield from bps.rd(readback)
                ahead = lead * (gate - r)  # distance still to go to the gate
                if ahead <= 0:
                    break
                if all(st.done for st in statuses):
                    raise RuntimeError(
                        f"diode_fly: only {k} of {n_points} points before the axes"
                        " reached the end of their travel"
                    )
                if time.monotonic() > deadline:
                    raise TimeoutError(f"diode_fly: gate {k} not reached in time")
                waited = True
                eta = ahead / g.velocity
                if eta > 0.02:  # far away: don't hammer the IOC with reads
                    yield from bps.sleep(min(0.5 * eta, 0.05))
            if not waited and k:
                late.append((k, -ahead / step))
                logger.debug(
                    "diode_fly: point %d started late, %.3g past its gate (%.0f%% of"
                    " a step)",
                    k,
                    -ahead,
                    100 * -ahead / step,
                )
            if all(st.done for st in statuses):
                raise RuntimeError(
                    f"diode_fly: only {k} of {n_points} points before the axes"
                    " reached the end of their travel"
                )
            record(*(yield from read_point()))
        logger.debug("diode_fly: gated: velocity %.4g, step %.4g", g.velocity, step)

    def cleanup():
        # statuses may be shorter than axes (a failure before every axis was launched)
        for ax, st in zip(axes, statuses):  # noqa: B905
            if not st.done:
                yield from bps.stop(ax.device)
        yield from bps.mv(*restore)  # includes the normal velocity
        if return_to_start:
            yield from bps.mv(
                *[
                    x
                    for ax, p in zip(axes, start_positions, strict=True)
                    for x in (ax.device, p)
                ]
            )

    yield from bpp.finalize_wrapper(fly(), cleanup())

    # One line per scan; a warning only when something needs a look.
    elapsed = time.monotonic() - t_begin
    if mode == "free" and not diode_values:
        logger.warning("diode_fly: no point fell inside the span; nothing recorded")
    elif late:
        worst = max(f for _, f in late)
        logger.warning(
            "diode_fly: %d point(s) in %.1f s, %d started late (point(s) %s; worst"
            " %.0f%% of a step)",
            len(diode_values),
            elapsed,
            len(late),
            ", ".join(str(k) for k, _ in late),
            100 * worst,
        )
    else:
        logger.info(
            "diode_fly: %d of %d point(s) in %.1f s (%s, overhead %.3f s)",
            len(diode_values),
            n_points,
            elapsed,
            mode,
            overhead,
        )
    return diode_values, ic_values, motor_values


def run_diode_flyscan(RE, axes, **plan_kwargs):
    """Run :func:`diode_fly` with ``RE``; return the lists it returns.

    Returns ``(diode_values, ic_values, motor_values)``.  Convenience for blocking
    code: ``RE(plan)`` only returns run uids, and ``RE.call_returns_result`` (the
    alternative) can only be chosen when the RunEngine is created, so the plan's
    return value is captured here.  Raises ``RuntimeError`` if the plan did not finish.

    A pause (Ctrl-C) leaves the RunEngine paused with the axes still moving; a
    half-flown scan is not worth resuming, so call ``RE.abort()``: it stops the axes
    and restores the motor velocity, scaler preset time and count mode.
    """
    captured = []

    def run():
        captured.append((yield from diode_fly(axes, **plan_kwargs)))

    RE(run())
    if not captured:
        raise RuntimeError("diode_fly did not finish (RunEngine stopped or aborted it)")
    return captured[0]
