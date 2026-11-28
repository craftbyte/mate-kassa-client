"""Fixtures of the browser tests: `till` is the running backend, `ui` its page at 800x480.

    @pytest.mark.till(language="sl", card="none", bank=None, ready=False, cart_idle_seconds=20)

changes the till of one test; `@pytest.mark.screen("setup")` names its first screen.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).parent
INSTALL_HINT = "run `uv run --group ui playwright install chromium`, then `uv run --group ui pytest tests/ui`"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if HERE in item.path.parents:
            item.add_marker(pytest.mark.ui)


@pytest.fixture(scope="session")
def browser() -> Iterator[Any]:
    """Headless Chromium, started once. Without it the browser tests are skipped."""
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch()
        except Error as error:
            pytest.skip(f"Chromium for Playwright is missing; {INSTALL_HINT} ({error.message.splitlines()[0]})")
        yield chromium
        chromium.close()


@pytest.fixture
def till(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    from ui.support import Till

    marker = request.node.get_closest_marker("till")
    backend = Till(tmp_path, **(marker.kwargs if marker else {}))
    yield backend
    backend.stop()


@pytest.fixture
def ui(request: pytest.FixtureRequest, browser: Any, till: Any) -> Iterator[Any]:
    """The till's page, loaded and on its first screen, with a frozen clock."""
    from playwright.sync_api import expect

    from ui.support import VIEWPORT, Ui

    expect.set_options(timeout=5000)
    marker = request.node.get_closest_marker("screen")
    context = browser.new_context(viewport=VIEWPORT, has_touch=True)
    driver = Ui(context.new_page(), till)
    driver.open(*(marker.args if marker else ()))
    yield driver
    context.close()
    assert driver.errors == []
    # Everything is bundled: the page loads nothing from the network (spec 1).
    assert [url for url in driver.requests if not url.startswith((till.url, "data:"))] == []
