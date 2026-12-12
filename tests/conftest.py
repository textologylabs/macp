"""Fixtures shared by session-manager and adapter conformance tests."""

import pytest


@pytest.fixture
def managed(tmp_path):
    from conformance.peers import managed_case

    with managed_case(tmp_path) as case:
        yield case


_ACP_LIVE_PROMPTS = {
    "full": 5,
    "guide": 1,
    "deny": 1,
    "cancel": 1,
    "allow": 1,
    "recover": 2,
    "timeout": 1,
    "kiro": 1,
    "codex": 1,
}


def pytest_addoption(parser):
    group = parser.getgroup("ACP live tests")
    group.addoption("--acp-live", action="store_true", help="Opt in to the fenced ACP live tests")
    group.addoption("--acp-live-case", choices=tuple(_ACP_LIVE_PROMPTS))
    group.addoption("--acp-live-budget", type=int)
    group.addoption(
        "--no-persist", action="store_true", help="Disable native ACP session persistence"
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    if config.option.collectonly:
        return
    live = [item for item in items if item.get_closest_marker("live") is not None]
    if not config.getoption("--acp-live"):
        for item in live:
            item.add_marker(pytest.mark.skip(reason="requires the fenced ACP live launcher"))
        return
    case = config.getoption("--acp-live-case")
    budget = config.getoption("--acp-live-budget")
    if case is None or budget is None or budget != _ACP_LIVE_PROMPTS[case]:
        raise pytest.UsageError("Select one ACP live case and its exact documented prompt budget")
    if config.getoption("--no-persist") and case in {"full", "recover"}:
        raise pytest.UsageError("The full and recover cases require native persistence")
    chosen = [item for item in live if item.name == f"test_{case}"]
    if len(chosen) != 1:
        raise pytest.UsageError("The selected ACP live test must be collected exactly once")
    deselected = [item for item in items if item not in chosen]
    config.hook.pytest_deselected(items=deselected)
    items[:] = chosen
