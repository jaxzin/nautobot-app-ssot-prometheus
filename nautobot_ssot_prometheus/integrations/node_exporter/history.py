"""Absence evidence from raw Prometheus samples, never resampled query points."""

import math


def _number(value):
    if isinstance(value, bool):
        raise TypeError
    value = float(value)
    if not math.isfinite(value):
        raise ValueError
    return value


def _normalize(rows, now):
    """Identical repeated timestamps count once; conflicting duplicates are unsafe."""
    samples = {}
    for raw_time, raw_value in rows:
        time, value = _number(raw_time), _number(raw_value)
        if time > now or time < 0 or (time in samples and samples[time] != value):
            raise ValueError
        samples[time] = value
    return sorted(samples.items())


def confirm_absence(
    health: dict[str, list[tuple[float, float]]],
    presence: list[tuple[float, float]],
    eligible_since: float | None,
    now: float,
    scrape_interval: float,
) -> bool:
    """Require a fresh continuous hour and three real successful scrapes per channel.

    The caller supplies *all* required health channels for the entity, and raw
    unfiltered presence series for its exact identity. Missing query results,
    warnings, unknown scope, and collection capability checks must hold changes
    before invoking this predicate. A missed scrape in any required channel
    restarts the hour at its next observed sample. No data is persisted here.
    """
    try:
        interval = _number(scrape_interval)
        now = _number(now)
        cutoff = _number(eligible_since)
        if (
            interval <= 0
            or cutoff < 0
            or cutoff > now
            or not isinstance(health, dict)
            or not health
        ):
            return False
        channels = [_normalize(rows, now) for rows in health.values()]
        observed = _normalize(presence, now)
        max_sample_gap = 1.5 * interval
        if observed:
            # Presence at the boundary is not an absence observation.
            cutoff = max(cutoff, math.nextafter(observed[-1][0], math.inf))
        for samples in channels:
            if not samples or now - samples[-1][0] > max_sample_gap:
                return False
            previous = None
            for time, value in samples:
                if value != 1:
                    cutoff = max(cutoff, math.nextafter(time, math.inf))
                # Round cadence to the nearest scrape: allow timestamp jitter,
                # but do not bridge even one missed collection. Channels may
                # have independent phases; their clocks need not match.
                if previous is not None and time - previous > max_sample_gap:
                    cutoff = max(cutoff, time)
                previous = time
        eligible = [
            [(time, value) for time, value in samples if time >= cutoff]
            for samples in channels
        ]
        if any(not samples for samples in eligible):
            return False
        for samples in eligible:
            # Channels need complete evidence after the same reset boundary,
            # not an atomic snapshot or identically timed scrape endpoints.
            if len(samples) < 3 or samples[-1][0] - samples[0][0] < 3600:
                return False
        return True
    except (ValueError, TypeError, OverflowError):
        return False
