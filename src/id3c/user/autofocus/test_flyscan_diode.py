"""Beamline check for ``diode_fly``: run one flyscan and report whether it worked.

Not a pytest test (it moves a real motor and counts a real scaler); pytest skips it.
Run it from the IPython session where ``id3c.startup`` is loaded::

    from id3c.user.autofocus.test_flyscan_diode import check_flyscan
    result = check_flyscan(RE)                          # 21 points, defaults below
    result = check_flyscan(RE, "sample_stage.base_y", width=0.1, t_count=0.2)

or from a shell (imports ``id3c.startup`` itself)::

    python -m id3c.user.autofocus.test_flyscan_diode --points 21 --plot

By default it scans ``width`` centred on the axis' current position and returns the
axis there afterwards.  It prints the PVs used, every recorded point, and a list of
PASS / WARN / FAIL checks: point count, grid position and late points (gated mode,
the default), positions, spacing and coverage, diode signal, ion chamber, and that
motor/scaler settings were restored.  The returned dict holds
the raw lists and the check results.
"""

import argparse
import logging
import math
import statistics
import time

from ._registry import find_device
from .flyscan_diode import FlyAxis
from .flyscan_diode import _backlash_signal
from .flyscan_diode import run_diode_flyscan

__all__ = ["check_flyscan"]
__test__ = False  # beamline script, not a unit test: keep pytest from collecting it

_PLAN_LOGGER = "id3c.user.autofocus.flyscan_diode"


class _PlanLog(logging.Handler):
    """Collect the plan's log lines (measured overhead, points kept)."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep the record."""
        self.records.append(record)


def _pv(obj):
    """Best-effort PV name of a signal or device, for the report."""
    return getattr(obj, "pvname", None) or getattr(obj, "prefix", None) or "?"


def _get(signal):
    """Read a signal for the report; never let a read failure hide the results."""
    try:
        return signal.get()
    except Exception as exc:  # report it, keep going
        return f"<read failed: {exc}>"


def check_flyscan(
    RE,
    axis="sample_stage.xprime",
    *,
    width=0.15,
    start=None,
    end=None,
    n_points=21,
    t_count=0.5,
    taxi_allowance=0.0,
    scaler="scaler_c",
    diode=None,
    ion_chamber="scaler_b.channels.chan02.s",
    overhead=None,
    mode="gated",
    gate_margin=0.2,
    return_to_start=True,
    plot=False,
):
    """Run one ``diode_fly`` scan and print whether it worked.

    Parameters
    ----------
    RE : RunEngine
        The session's RunEngine.
    axis : str or EpicsMotor
        Axis to fly.  Default ``"sample_stage.xprime"`` (``3idxps1:m4``, the
        horizontal wire motor).
    width : float
        Scan width centred on the current position, used when ``start``/``end``
        are not given.  Default 0.15 (the autofocus horizontal scan).
    start, end : float, optional
        Absolute scan limits; override ``width``.
    n_points, t_count, taxi_allowance, scaler, diode, ion_chamber, overhead
        Passed to ``diode_fly`` (see its docstring).  Default 21 points of 0.5 s.
    mode, gate_margin
        Passed to ``diode_fly``.  Default ``"gated"`` with margin 0.2: exactly
        ``n_points`` points, each centred on its cell; the report shows how far each
        point is from its cell centre and which were taken late.
    return_to_start : bool
        Move the axis back afterwards.  Default True.
    plot : bool
        Also plot diode, ion chamber and diode/IC against position.

    Returns
    -------
    dict with ``diode``, ``ic``, ``pos``, ``checks`` (list of (status, text)),
    ``ok`` (no FAIL), ``late`` (indices of late points), ``error`` (the exception
    if the scan raised, else None) and ``elapsed`` [s].
    """
    motor = find_device(axis)
    sc = find_device(scaler)
    diode_sig = find_device(diode) if diode is not None else sc.channels.chan03.s
    ic_sig = find_device(ion_chamber)

    here = motor.user_readback.get()
    if start is None or end is None:
        start, end = here - width / 2, here + width / 2
    span = abs(end - start)
    step = span / n_points  # nominal spacing if the points fill the span evenly
    sign = 1 if end > start else -1
    centres = [start + sign * (k + 0.5) * step for k in range(n_points)]
    gated = mode == "gated"

    before = {
        "velocity": motor.velocity.get(),
        "preset_time": _get(sc.preset_time),
        "count_mode": _get(sc.count_mode),
        "ic_value": _get(ic_sig),
    }

    print("=" * 72)
    print("diode_fly check")
    print("=" * 72)
    print(f"axis        : {motor.name} ({_pv(motor)})  now at {here:.5g}")
    print(f"scan        : {start:.5g} -> {end:.5g}  (span {span:.5g})")
    print(f"points      : {n_points} requested, t_count {t_count:g} s, step {step:.4g}")
    if gated:
        print(
            f"mode        : gated, margin {gate_margin:g}: exactly {n_points} points,"
            f" one per cell, centres {centres[0]:.5g} ... {centres[-1]:.5g}"
        )
    else:
        print("mode        : free: back-to-back counts, points inside the span kept")
    print(f"scaler      : {sc.name} ({_pv(sc)}), triggered every point")
    print(f"diode       : {diode_sig.name} ({_pv(diode_sig)})")
    same = getattr(ic_sig, "root", None) is sc
    how = "same count as diode" if same else "read only, not triggered"
    print(f"ion chamber : {ic_sig.name} ({_pv(ic_sig)}), {how}")
    print(f"velocity    : {before['velocity']:g} before the scan")
    bsig = _backlash_signal(motor)
    if bsig is None:
        print("backlash    : BDST unknown (not an EPICS motor), assumed 0")
    else:
        bdst = _get(bsig)
        dsig = getattr(motor, "user_offset_dir", None)
        dirv = _get(dsig) if dsig is not None else "Pos"
        neg = dirv in (1, "Neg")
        txt = f"BDST {bdst} (dial), DIR {dirv}"
        if isinstance(bdst, (int, float)) and bdst:
            user = -bdst if neg else bdst
            sense = "same as" if (end - start) * user > 0 else "against"
            txt += f" -> {user:+g} in user units, final approach {sense} the scan"
        print(f"backlash    : {txt}")
    print("-" * 72)

    handler = _PlanLog()
    plan_logger = logging.getLogger(_PLAN_LOGGER)
    old_level, old_propagate = plan_logger.level, plan_logger.propagate
    plan_logger.addHandler(handler)
    # Collect the plan's DEBUG details here (reported below), not on the console.
    plan_logger.setLevel(logging.DEBUG)
    plan_logger.propagate = False
    t0 = time.monotonic()
    error = None
    d, i, p = [], [], []
    try:
        d, i, p = run_diode_flyscan(
            RE,
            [FlyAxis(motor, start, end)],
            n_points=n_points,
            t_count=t_count,
            taxi_allowance=taxi_allowance,
            scaler=sc,
            diode=diode_sig,
            ion_chamber=ic_sig,
            overhead=overhead,
            mode=mode,
            gate_margin=gate_margin,
            return_to_start=return_to_start,
        )
    except Exception as exc:  # report it with everything else, then return
        error = exc
    finally:
        elapsed = time.monotonic() - t0
        plan_logger.removeHandler(handler)
        plan_logger.setLevel(old_level)
        plan_logger.propagate = old_propagate

    measured = [
        r.args[0] for r in handler.records if "measured overhead" in r.getMessage()
    ]
    ov = measured[0] if measured else overhead
    late = sorted(
        {r.args[0] for r in handler.records if "started late" in r.getMessage()}
    )
    if error is not None:
        print(f"!! scan raised {type(error).__name__}: {error}")

    # --- table of points -------------------------------------------------------
    ratio = [di / ii if ii else math.nan for di, ii in zip(d, i, strict=True)]
    steps = [b - a for a, b in zip(p, p[1:], strict=False)]
    # off-grid: distance from the cell centre, % of a step (+ = later in the scan)
    dev = [100 * sign * (pk - c) / step for pk, c in zip(p, centres, strict=False)]
    print(
        f"{'#':>3} {'position':>12} {'step':>10} {'diode':>10} {'ion ch':>10}"
        f" {'diode/IC':>11}" + (f" {'off-grid':>9}" if gated else "")
    )
    for k, (pk, dk, ik, rk) in enumerate(zip(p, d, i, ratio, strict=True)):
        st = f"{steps[k - 1]:10.5f}" if k else " " * 10
        row = f"{k:3d} {pk:12.5f} {st} {dk:10.1f} {ik:10.1f} {rk:11.5g}"
        if gated and k < len(dev):
            row += f" {dev[k]:+8.1f}%" + (" late" if k in late else "")
        print(row)
    print("-" * 72)

    # --- checks ----------------------------------------------------------------
    checks = []

    def add(status, text):
        checks.append((status, text))

    n = len(p)
    if error is not None:
        add("FAIL", f"scan raised {type(error).__name__}: {error}")
    if n == n_points:
        add("PASS", f"point count: {n} of {n_points} requested")
    elif n == 0:
        add("FAIL", "point count: no points recorded")
    else:
        add("FAIL", f"point count: {n} recorded, {n_points} requested")
    if not (len(d) == len(i) == len(p)):
        add("FAIL", f"list lengths differ: diode {len(d)}, ic {len(i)}, pos {len(p)}")

    if ov is not None:
        cyc = t_count + ov
        add(
            "INFO",
            f"overhead {ov:.3f} s per point ({'measured' if measured else 'given'})"
            f"; cycle {cyc:.3f} s, {100 * ov / cyc:.0f}% dead time",
        )
    expected = n_points * (t_count + (ov or 0)) * ((1 + gate_margin) if gated else 1)
    add("INFO", f"scan took {elapsed:.1f} s in total (fly itself ~{expected:.1f} s)")
    if gated and ov is not None:
        cover = 100 * t_count / ((t_count + ov) * (1 + gate_margin))
        add(
            "INFO",
            f"each count covers ~{cover:.0f}% of its cell (rest: wait + overhead)",
        )

    if gated and n:
        worst = max(abs(x) for x in dev)
        txt = f"grid: max {worst:.1f}% of a step from the cell centre"
        if late:
            add("WARN", txt + f"; {len(late)} late point(s): {late} (slow cycle)")
        elif worst > 10:
            add("WARN", txt + " -> off-grid without a late warning (check timing)")
        else:
            add("PASS", txt + ", no late points")

    if n >= 2:
        lo, hi = min(start, end), max(start, end)
        if all(sign * s > 0 for s in steps):
            add("PASS", "positions move steadily in the scan direction")
        else:
            add("FAIL", "positions are not monotonic (backlash, stall, or reversal)")
        if all(lo <= x <= hi for x in p):
            add("PASS", "all positions inside [start, end]")
        elif gated:
            add("WARN", "some positions are outside [start, end] (late points)")
        else:
            add("FAIL", "some positions are outside [start, end]")

        a = [abs(s) for s in steps]
        mean_s = statistics.fmean(a)
        cv = statistics.pstdev(a) / mean_s if mean_s else math.inf
        txt = (
            f"spacing mean {mean_s:.4g} (nominal {step:.4g}), min {min(a):.4g},"
            f" max {max(a):.4g}, CV {100 * cv:.0f}%"
        )
        if max(a) > 1.5 * step or min(a) < 0.5 * step:
            add("WARN", txt + " -> uneven (a slow read or a stall)")
        else:
            add("PASS", txt)

        gap_start = abs(p[0] - start)
        gap_end = abs(end - p[-1])
        txt = (
            f"coverage: first point {gap_start:.4g} from start, last {gap_end:.4g}"
            f" from end (nominal step {step:.4g})"
        )
        add("WARN" if max(gap_start, gap_end) > 1.5 * step else "PASS", txt)

    if n:
        dmin, dmax, dmean = min(d), max(d), statistics.fmean(d)
        noise = math.sqrt(dmean) if dmean > 0 else 0.0
        txt = f"diode: min {dmin:g}, max {dmax:g}, mean {dmean:.4g}"
        if dmax <= 0:
            add("FAIL", txt + " -> no counts (wrong channel, no beam, or gain off)")
        elif dmax - dmin < 5 * max(noise, 1.0):
            add(
                "WARN",
                txt + f" -> flat (range < 5x counting noise {noise:.1f}):"
                " background only? beam not on the wire, or wrong channel",
            )
        else:
            add(
                "PASS",
                txt + f" -> structure, range {dmax - dmin:g} vs noise {noise:.1f}",
            )

        imin, imax = min(i), max(i)
        txt = f"ion chamber: min {imin:g}, max {imax:g}"
        if imin <= 0:
            add("FAIL", txt + " -> zero/negative: cannot normalize")
        elif imin == imax and not same:
            add(
                "WARN",
                txt + " -> identical every point: is that scaler auto-counting"
                " (stale value)?",
            )
        elif imax > 1.2 * imin:
            add("WARN", txt + " -> varies >20% during the scan (beam/flux unstable)")
        else:
            add("PASS", txt + " -> steady")

        if n >= 3 and dmax - dmin >= 5 * max(noise, 1.0):
            dr = [
                abs(b - a) / abs(y - x) if y != x else 0.0
                for a, b, x, y in zip(ratio, ratio[1:], p, p[1:], strict=False)
            ]
            k = max(range(len(dr)), key=dr.__getitem__)
            add(
                "INFO",
                f"steepest diode/IC change between {p[k]:.5f} and"
                f" {p[k + 1]:.5f} (edge estimate {(p[k] + p[k + 1]) / 2:.5f})",
            )

    after_v = motor.velocity.get()
    restored = (
        after_v == before["velocity"]
        and _get(sc.preset_time) == before["preset_time"]
        and _get(sc.count_mode) == before["count_mode"]
    )
    add(
        "PASS" if restored else "FAIL",
        f"settings restored: velocity {after_v:g}, preset_time"
        f" {_get(sc.preset_time)}, count_mode {_get(sc.count_mode)}",
    )
    if return_to_start:
        back = motor.user_readback.get()
        tol = step / 10
        add(
            "PASS" if abs(back - here) <= tol else "WARN",
            f"axis back at {back:.5g} (started at {here:.5g})",
        )

    width_ = max(len(s) for s, _ in checks)
    for status, text in checks:
        print(f"[{status:<{width_}}] {text}")
    ok = not any(s == "FAIL" for s, _ in checks)
    warns = sum(s == "WARN" for s, _ in checks)
    print("=" * 72)
    print(
        f"RESULT: {'OK' if ok else 'FAILED'}"
        + (f" ({warns} warning(s))" if warns else "")
    )
    print("=" * 72)

    if plot and n:
        import matplotlib.pyplot as plt

        fig, axes = plt.subplots(3, 1, sharex=True, figsize=(7, 8))
        for ax_, y, label in zip(
            axes, (d, i, ratio), ("diode", "ion chamber", "diode / IC"), strict=True
        ):
            ax_.plot(p, y, "o-", ms=4)
            ax_.set_ylabel(label)
        axes[-1].set_xlabel(f"{motor.name} position")
        axes[0].set_title(f"diode_fly: {n}/{n_points} points, t_count {t_count:g} s")
        fig.tight_layout()
        plt.show()

    return {
        "late": late,
        "error": error,
        "diode": d,
        "ic": i,
        "pos": p,
        "checks": checks,
        "ok": ok,
        "elapsed": elapsed,
    }


def main(argv=None):
    """Command-line entry: load the instrument, run :func:`check_flyscan`."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--axis", default="sample_stage.xprime")
    ap.add_argument("--points", type=int, default=21)
    ap.add_argument("--t-count", type=float, default=0.5)
    ap.add_argument("--width", type=float, default=0.15)
    ap.add_argument("--start", type=float)
    ap.add_argument("--end", type=float)
    ap.add_argument("--overhead", type=float, help="skip the measurement")
    ap.add_argument("--mode", choices=("gated", "free"), default="gated")
    ap.add_argument("--margin", type=float, default=0.2, help="gate margin")
    ap.add_argument("--stay", action="store_true", help="leave axis at run-out")
    ap.add_argument("--plot", action="store_true")
    a = ap.parse_args(argv)

    from id3c.startup import RE  # connects to the instrument: beamline only

    result = check_flyscan(
        RE,
        a.axis,
        width=a.width,
        start=a.start,
        end=a.end,
        n_points=a.points,
        t_count=a.t_count,
        overhead=a.overhead,
        mode=a.mode,
        gate_margin=a.margin,
        return_to_start=not a.stay,
        plot=a.plot,
    )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
