from datetime import timedelta

from fantasy.state import Ledger, Snapshot

ME = "11824032"


def _snap(activity):
    s = Snapshot()
    s.manager_id, s.activity = ME, activity
    return s


def test_moves_survive_after_the_league_feed_forgets_them(tmp_path):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    ago = lambda d: (now - timedelta(days=d)).isoformat()
    feed = [{"activityTypeId": 31, "user1Id": int(ME), "playerMasterId": 1, "createdAt": ago(1)},
            {"activityTypeId": 1, "user1Id": 999, "user2Id": int(ME), "playerMasterId": 2, "createdAt": ago(1)},
            {"activityTypeId": 1, "user1Id": 999, "user2Id": 888, "playerMasterId": 3, "createdAt": ago(1)}]
    led = Ledger(str(tmp_path))
    led.reconcile(_snap(feed))
    led.save()

    later = _snap([])                       # el feed ya no los enseña y es otro run
    Ledger(str(tmp_path)).reconcile(later)
    assert later.recent_acquisitions(14, now) == {"1"}
    assert later.recent_departures(21, now) == {"2"}
    assert later.recent_departures(21, now + timedelta(days=21)) == set()
