"""Shared test settings."""
import pytest

import project_titles


@pytest.fixture(autouse=True)
def no_title_network_lookups(monkeypatch):
    # Studio fills missing video titles with yt-dlp in the background; tests never use the network.
    monkeypatch.setattr(project_titles, "NETWORK", False)
