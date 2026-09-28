from pathlib import Path
from types import SimpleNamespace

import pytest

from nerdush.observability.profiling import ProfilerService


class FakeStats(list):
    # Initialize FakeStats from the supplied settings and collaborators.
    def __init__(self, *items):
        super().__init__(items)
        self.saved = []

    # Sort the requested value.
    def sort(self, sort_type, sort_order):
        assert sort_type == "ttot"
        assert sort_order == "desc"
        super().sort(key=lambda item: item.ttot, reverse=True)

    # Save the requested value.
    def save(self, path, type):
        assert type == "pstat"
        self.saved.append((path, type))
        Path(path).write_bytes(b"fake-pstat")


class FakeYappi:
    # Initialize FakeYappi from the supplied settings and collaborators.
    def __init__(self):
        self.events = []
        self.stats = FakeStats(
            SimpleNamespace(
                module="nerdush/slow.py",
                name="slow",
                lineno=10,
                ncall=2,
                ttot=4.0,
                tsub=3.5,
                tavg=2.0,
            ),
            SimpleNamespace(
                module="nerdush/fast.py",
                name="fast",
                lineno=20,
                ncall=4,
                ttot=1.0,
                tsub=0.5,
                tavg=0.25,
            ),
        )

    # Clear stats.
    def clear_stats(self):
        self.events.append("clear")

    # Set clock type.
    def set_clock_type(self, clock):
        self.events.append(("clock", clock))

    # Start the requested value.
    def start(self):
        self.events.append("start")

    # Stop the requested value.
    def stop(self):
        self.events.append("stop")

    # Retrieve func stats.
    def get_func_stats(self):
        return self.stats


# Regression case: profiler start stop and top.
def test_profiler_start_stop_and_top(tmp_path) -> None:
    backend = FakeYappi()
    profiler = ProfilerService(output_dir=tmp_path, backend=backend)

    started = profiler.start("wall")
    assert started.active is True
    assert started.clock_type == "wall"
    assert backend.events[:3] == ["clear", ("clock", "wall"), "start"]

    duplicate = profiler.start("cpu")
    assert duplicate.active is True
    assert duplicate.clock_type == "wall"

    report = profiler.stop()
    assert report is not None
    assert report.clock_type == "wall"
    assert report.function_count == 2
    assert report.pstat_path.exists()
    assert report.text_path.exists()
    assert "slow" in report.rows[0]
    assert "total=4.000000s" in report.rows[0]
    assert profiler.top(1) == (report.rows[0],)
    assert profiler.status().active is False


# Regression case: profiler disabled does not load backend.
def test_profiler_disabled_does_not_load_backend(tmp_path) -> None:
    profiler = ProfilerService(enabled=False, output_dir=tmp_path)

    with pytest.raises(RuntimeError, match="disabled"):
        profiler.start()

    assert profiler.status().active is False


# Regression case: profiler stop is idempotent.
def test_profiler_stop_is_idempotent(tmp_path) -> None:
    profiler = ProfilerService(output_dir=tmp_path, backend=FakeYappi())

    assert profiler.stop() is None


# Regression case: profiler live top defaults to application scope.
def test_profiler_live_top_defaults_to_application_scope(tmp_path) -> None:
    backend = FakeYappi()
    backend.stats.append(
        SimpleNamespace(
            module="/usr/local/lib/python3.13/asyncio/locks.py",
            name="wait",
            lineno=200,
            ncall=100,
            ttot=99.0,
            tsub=99.0,
            tavg=0.99,
        )
    )
    profiler = ProfilerService(output_dir=tmp_path, backend=backend)
    profiler.start("wall")

    app_rows = profiler.top(10)
    all_rows = profiler.top(10, scope="all")

    assert len(app_rows) == 2
    assert all("nerdush/" in row for row in app_rows)
    assert "asyncio/locks.py" in all_rows[0]
    assert profiler.status().active is True


# Regression case: profiler completed top can filter application scope.
def test_profiler_completed_top_can_filter_application_scope(tmp_path) -> None:
    backend = FakeYappi()
    backend.stats.append(
        SimpleNamespace(
            module="/usr/local/lib/python3.13/asyncio/locks.py",
            name="wait",
            lineno=200,
            ncall=100,
            ttot=99.0,
            tsub=99.0,
            tavg=0.99,
        )
    )
    profiler = ProfilerService(output_dir=tmp_path, backend=backend)
    profiler.start("wall")
    profiler.stop()

    assert len(profiler.top(10)) == 2
    assert "asyncio/locks.py" in profiler.top(10, scope="all")[0]
