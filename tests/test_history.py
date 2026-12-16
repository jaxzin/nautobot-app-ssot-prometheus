import pytest

from nautobot_ssot_prometheus.integrations.node_exporter.history import confirm_absence


def health(start=0, end=3660, step=15):
    rows = [(float(t), 1.0) for t in range(start, end + 1, step)]
    return {"up": rows, "netclass": rows.copy(), "netdev": rows.copy()}


def test_continuously_healthy_absence_confirms_after_one_hour():
    assert confirm_absence(health(), [], 0, 3660, 15)
    assert not confirm_absence(health(end=3590), [], 0, 3590, 15)


def test_three_sparse_samples_cannot_stand_in_for_missing_history():
    assert not confirm_absence({"up": [(0, 1), (1800, 1), (3600, 1)]}, [], 0, 3600, 15)
    # Three real samples can suffice when that is the actual scrape interval.
    assert confirm_absence({"up": [(0, 1), (1800, 1), (3600, 1)]}, [], 0, 3600, 1800)


def test_failed_scrape_resets_confirmation_but_does_not_block_forever():
    data = health()
    data["netclass"][100] = (1500, 0)
    assert not confirm_absence(data, [], 0, 3660, 15)
    data = health(end=5400)
    data["netclass"][100] = (1500, 0)
    assert confirm_absence(data, [], 0, 5400, 15)


def test_reappearance_restarts_window():
    assert not confirm_absence(health(), [(1500, 1)], 0, 3660, 15)
    assert confirm_absence(health(end=5400), [(1500, 1)], 0, 5400, 15)


@pytest.mark.parametrize("eligible", [None, 100, 5000])
def test_changed_or_missing_scope_checkpoint_holds(eligible):
    assert not confirm_absence(health(), [], eligible, 3660, 15)


def test_stale_final_health_and_gaps_hold():
    assert not confirm_absence(health(), [], 0, 4000, 15)
    data = health()
    data["up"] = [(t, v) for t, v in data["up"] if not 1500 < t < 1600]
    assert not confirm_absence(data, [], 0, 3660, 15)


def test_duplicate_times_do_not_count_as_distinct_scrapes():
    assert not confirm_absence(
        {"up": [(0, 1)] * 3 + [(3600, 1)] * 3}, [], 0, 3600, 1800
    )


def test_conflicting_duplicate_times_fail_closed():
    data = health()
    data["up"].append((3000, 0))
    assert not confirm_absence(data, [], 0, 3660, 15)


def test_failure_between_offset_collector_samples_is_not_hidden():
    data = health(end=3700)
    data["netdev"] = [(t + 2, v) for t, v in data["netdev"]]
    data["netdev"].append((3599, 0))
    assert not confirm_absence(data, [], 0, 3700, 15)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, 0])
def test_invalid_intervals_hold(bad):
    assert not confirm_absence(health(), [], 0, 3660, bad)


def test_missing_health_and_invalid_presence_are_not_absence():
    assert not confirm_absence({}, [], 0, 3660, 15)
    assert not confirm_absence({"up": []}, [], 0, 3660, 15)
    assert not confirm_absence(health(), [(float("nan"), 1)], 0, 3660, 15)
    assert not confirm_absence(health(), [(3500, float("nan"))], 0, 3660, 15)


def test_future_sample_holds():
    data = health()
    data["up"].append((4000, 1))
    assert not confirm_absence(data, [], 0, 3660, 15)


def test_staggered_channels_need_not_share_exact_endpoints():
    data = health(end=3600)
    data["netdev"] = [(time + 2, value) for time, value in data["netdev"]]
    assert confirm_absence(data, [], 0, 3602, 15)


@pytest.mark.parametrize("channel", ["up", "netclass", "netdev", "enumeration"])
def test_one_missing_scrape_in_any_required_channel_restarts_the_hour(channel):
    data = health(step=30)
    data["enumeration"] = data["up"].copy()
    data[channel] = [(t, value) for t, value in data[channel] if t != 3300]
    assert not confirm_absence(data, [], 0, 3660, 30)


@pytest.mark.parametrize("end, expected", [(4200, False), (4230, True)])
def test_missing_scrape_recovers_only_after_a_full_observed_hour(end, expected):
    data = health(end=end, step=30)
    data["enumeration"] = [(t, v) for t, v in data["up"] if t != 600]
    # The first successful enumeration after the gap is at 630, not 600.
    assert confirm_absence(data, [], 0, end, 30) is expected


def test_scrape_jitter_and_independent_channel_offsets_do_not_reset_the_hour():
    data = health(step=30)
    data["enumeration"] = [
        (t + 2 + (0.01 if index % 2 else 0), value)
        for index, (t, value) in enumerate(data["up"])
    ]
    assert confirm_absence(data, [], 0, 3662.01, 30)


@pytest.mark.parametrize("channel", ["up", "netclass", "netdev", "enumeration"])
def test_trailing_missed_scrapes_cannot_authorize_absence(channel):
    data = health(end=3660, step=30)
    data["enumeration"] = data["up"].copy()
    data[channel] = [(t, value) for t, value in data[channel] if t <= 3600]
    assert not confirm_absence(data, [], 0, 3660, 30)
