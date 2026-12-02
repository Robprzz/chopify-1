"""Atom feed channel identity: real feeds publish channelId without the "UC" prefix."""
import pytest

import youtube_monitor

BARE = "X" * 22
CHANNEL = "UC" + BARE
OTHER = "Y" * 22
VIDEOS = ["a" * 11, "b" * 11, "c" * 11]


def feed(root_id, entries):
    body = "".join(
        f"<entry><id>yt:video:{video}</id><yt:videoId>{video}</yt:videoId>"
        f"<yt:channelId>{channel}</yt:channelId><title>Video {video}</title>"
        f"<published>2026-11-0{i + 1}T10:00:00+00:00</published></entry>"
        for i, (video, channel) in enumerate(entries))
    return (f'<?xml version="1.0" encoding="UTF-8"?><feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
            f'xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">'
            f"<id>yt:channel:{root_id}</id><yt:channelId>{root_id}</yt:channelId>"
            f"<title>Canal real</title>{body}</feed>").encode()


def latest(raw):
    return youtube_monitor.Atom(lambda _path: raw).latest(CHANNEL)


def test_real_format_without_uc_prefix_accepts_all_entries():
    name, items = latest(feed(BARE, [(v, BARE) for v in VIDEOS]))
    assert name == "Canal real"
    assert [item["id"] for item in items] == VIDEOS


def test_legacy_format_with_uc_prefix_still_accepted():
    name, items = latest(feed(CHANNEL, [(v, CHANNEL) for v in VIDEOS]))
    assert name == "Canal real" and len(items) == 3


@pytest.mark.parametrize("root_id", [OTHER, "UC" + OTHER, "", "UCUC" + BARE[:20]])
def test_feed_from_another_channel_is_rejected(root_id):
    with pytest.raises(youtube_monitor.FeedError):
        latest(feed(root_id, [(VIDEOS[0], root_id)]))


def test_foreign_entry_is_skipped_inside_valid_feed():
    entries = [(VIDEOS[0], BARE), (VIDEOS[1], OTHER), (VIDEOS[2], "UC" + OTHER)]
    _, items = latest(feed(BARE, entries))
    assert [item["id"] for item in items] == [VIDEOS[0]]
