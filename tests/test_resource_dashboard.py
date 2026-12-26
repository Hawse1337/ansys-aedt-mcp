"""Desktop scheduling tests use an isolated inbox and a simulated resource provider."""

import threading
import time

from test_approval_workspace import desktop  # noqa: F401

import resource_dashboard as dashboard


def _sample():
    policy = dict(enabled=True, paused=False, max_parallel=4, cpu_limit_percent=80,
                  reserve_memory_gb=8.0, job_memory_gb=16.0, cores_per_job=4)
    jobs = [
        dict(id="run-a", pid=11724, label="Array  ·  Run 01", cores=4, memory_gb=16,
             elapsed_s=3681.4, state="running"),
        dict(id="run-b", pid=26560, label="Filter  ·  Run 02", cores=4, memory_gb=16,
             elapsed_s=654, state="running"),
        dict(id="run-c", pid=None, label="Array  ·  Run 03", cores=6, memory_gb=24,
             wait_reason="同一会话或输出目录正在使用中",
             elapsed_s=31, state="waiting"),
    ]
    return dict(policy=policy, physical_cores=16, logical_cores=32, cpu_percent=53.2,
                total_memory_gb=128.0, available_memory_gb=72.5, reserved_cores=8, reserved_memory_gb=32,
                available_slots=2, running=2, waiting=1, reason="当前可再接收 2 个默认任务", jobs=jobs)


def _collect(app):
    deadline = time.monotonic() + 3
    app.root.update()
    while app.resources._future is not None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
        app.root.update()


def test_schedule_navigation_is_nonblocking_and_isolated(desktop, monkeypatch):
    app, _ = desktop
    gate = threading.Event()
    threads = []

    def blocked(changes):
        assert changes is None
        threads.append(threading.get_ident())
        assert gate.wait(2)
        return _sample()

    monkeypatch.setattr(dashboard, "_request", blocked)
    page = app.resources
    assert not threads
    app.shell.navigate(3)
    app.root.update()
    app.shell.refresh()
    app.shell.search()
    app.shell.escape()
    assert page.apply.instate(["disabled"])
    gate.set()
    _collect(app)
    assert len(threads) == 1 and threads[0] != threading.get_ident()
    assert app.shell.heading["text"] == "仿真调度"
    assert [v["text"] for v in page.values] == ["53.2 %", "72.5 GiB", "2 项"]
    assert page.mode["text"] == "并发" and "等待 1" in page.counts["text"]
    assert page.tree.set("run-a", "duration") == "01:01:21"
    assert page.tree.set("run-c", "pid") == "—"
    assert "同一会话" in page.queue_hint["text"]
    page.tree.selection_set("run-a")
    app.root.update()
    assert "已预留资源" in page.queue_hint["text"]
    assert not app.auto_approval_var.get() and not app.debug_mode_var.get()
    app.shell.navigate(0)
    app.root.update()
    assert page._timer is None and app.shell.heading["text"] == "待审批"


def test_scheduler_preserves_drafts_and_writes_only_changes(desktop, monkeypatch):
    app, _ = desktop
    page = app.resources
    sample = _sample()
    writes = []

    def provider(changes):
        if changes is not None:
            writes.append(changes)
            sample["policy"].update(changes)
        return sample

    monkeypatch.setattr(dashboard, "_request", provider)
    app.pages.select(page)
    _collect(app)
    page.tree.selection_set("run-b")
    page.inputs["max_parallel"].set("8")
    page.inputs["job_memory_gb"].set("2.5")
    page.inputs["paused"].set(True)
    sample["policy"]["cores_per_job"] = 7
    sample["jobs"] = sample["jobs"][1:]
    sample["jobs"][0]["state"] = "uncertain"
    app.shell.refresh()
    _collect(app)
    assert page.tree.selection() == ("run-b",)
    assert page.tree.set("run-b", "state") == "待核实"
    assert not page.tree.exists("run-a")
    assert page.inputs["max_parallel"].get() == "8"
    assert page.inputs["cores_per_job"].get() == "7"
    assert not writes
    page.apply.invoke()
    _collect(app)
    assert writes == [dict(max_parallel=8, job_memory_gb=2.5, paused=True)]
    assert page.mode["text"] == "已暂停" and page.apply.instate(["disabled"])
    for field, bad in (("cpu_limit_percent", "9"), ("max_parallel", "3.1"),
                       ("job_memory_gb", "nan"), ("reserve_memory_gb", "-1")):
        page.inputs[field].set(bad)
        page.apply.invoke()
        assert "请输入" in page.message["text"]
        page.reset.invoke()
        assert page.apply.instate(["disabled"])
    assert len(writes) == 1


def test_schedule_errors_clear_stale_values_and_recover(desktop, monkeypatch):
    app, _ = desktop
    page = app.resources
    sample = _sample()

    def failed(_):
        raise OSError("读写失败")

    monkeypatch.setattr(dashboard, "_request", lambda _: sample)
    app.pages.select(page)
    _collect(app)
    monkeypatch.setattr(dashboard, "_request", failed)
    page.inputs["enabled"].set(False)
    page.apply.invoke()
    _collect(app)
    assert "读写失败" in page.message["text"] and "不可用" in app.shell.subheading["text"]
    assert all(v["text"] == "—" for v in page.values)
    assert not page.tree.get_children() and page.apply.instate(["disabled"])
    assert not any(chart.samples for chart in page.trends)
    monkeypatch.setattr(dashboard, "_request", lambda _: sample)
    page.refresh()
    _collect(app)
    assert page.apply.instate(["!disabled"]) and not page.inputs["enabled"].get()
    page.reset.invoke()
    assert page.inputs["enabled"].get()
    assert len(page.tree.get_children()) == 3


def test_apply_during_poll_ignores_the_older_sample(desktop, monkeypatch):
    app, _ = desktop
    page = app.resources
    gate = threading.Event()
    started = threading.Event()
    writes = []
    errors = []
    monkeypatch.setattr(app.root, "report_callback_exception", lambda *args: errors.append(args))
    monkeypatch.setattr(dashboard, "_request", lambda _: _sample())
    app.pages.select(page)
    _collect(app)

    def delayed(changes):
        sample = _sample()
        if changes is None:
            started.set()
            assert gate.wait(2)
        else:
            writes.append(changes)
            sample["policy"].update(changes)
        return sample

    monkeypatch.setattr(dashboard, "_request", delayed)
    page.inputs["max_parallel"].set("3")
    page.refresh()
    assert started.wait(1)
    page.apply.invoke()
    assert page.apply.instate(["disabled"])
    gate.set()
    _collect(app)
    assert writes == [{"max_parallel": 3}] and not errors
    assert page.inputs["max_parallel"].get() == "3"
    assert page.apply.instate(["disabled"])


def test_real_provider_with_isolated_state_and_fixed_sample(desktop, tmp_path, monkeypatch):
    from aedt_guard import resources

    app, _ = desktop
    page = app.resources
    monkeypatch.setenv("AEDT_RESOURCE_DIR", str(tmp_path / "isolated-resource-test"))
    keys = ("logical_cores", "physical_cores", "cpu_percent", "total_memory_gb", "available_memory_gb")
    monkeypatch.setattr(resources, "_sample", lambda: {k: _sample()[k] for k in keys})
    app.pages.select(page)
    _collect(app)
    assert page.mode["text"] == "串行"
    page.inputs["cores_per_job"].set("20")
    page.apply.invoke()
    _collect(app)
    app.shell.refresh()
    _collect(app)
    assert "物理核数" in page.message["text"] and page.inputs["cores_per_job"].get() == "20"
    page.reset.invoke()
    page.inputs["enabled"].set(True)
    page.inputs["paused"].set(True)
    page.apply.invoke()
    _collect(app)
    assert page.mode["text"] == "已暂停" and page.values[2]["text"] == "0 项"
    assert resources.resource_status()["policy"]["enabled"]
