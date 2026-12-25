from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.utils import timezone

from leagues.espn.client import ESPNClient, ESPNError, ESPNWriteUncertain
from leagues.models import FantasyTeam, League, RosterSlot, RosterSnapshot
from players.models import Player
from roster_actions.models import AuditEvent, RosterAction
from roster_actions.service import execute_lineup, preview_lineup

pytestmark = pytest.mark.django_db


@pytest.fixture
def lineup(settings):
    settings.ESPN_LEAGUE_ID = 123
    settings.ESPN_TEAM_ID = 1
    settings.ESPN_SEASON = 2026
    settings.ESPN_SWID = "{owner}"
    settings.ESPN_S2 = "private-cookie"
    settings.ESPN_LINEUP_WRITES_ENABLED = True
    league = League.objects.create(
        espn_id=123,
        season=2026,
        name="League",
        scoring_period=1,
        settings={"rosterSettings": {"lineupSlotCounts": {"0": 1, "20": 1, "21": 1}}},
    )
    team = FantasyTeam.objects.create(league=league, espn_id=1, name="Team")
    snapshot = RosterSnapshot.objects.create(team=team, scoring_period=1)
    entries = []
    for pid, slot in [(1, 0), (2, 20)]:
        player = Player.objects.create(
            espn_id=pid,
            name=f"Player {pid}",
            position_id=1,
            pro_team_id=pid,
            eligible_slots=[0, 20, 21],
        )
        RosterSlot.objects.create(
            snapshot=snapshot,
            player=player,
            lineup_slot_id=slot,
            pro_team_id=pid,
            eligible_slots=[0, 20, 21],
        )
        entries.append(
            {
                "lineupSlotId": slot,
                "playerPoolEntry": {
                    "lineupLocked": False,
                    "player": {
                        "id": pid,
                        "fullName": player.name,
                        "defaultPositionId": 1,
                        "proTeamId": pid,
                        "eligibleSlots": [0, 20, 21],
                    },
                },
            }
        )
    data = {
        "id": 123,
        "seasonId": 2026,
        "scoringPeriodId": 1,
        "settings": league.settings,
        "teams": [{"id": 1, "owners": ["{owner}"], "roster": {"entries": entries}}],
    }
    schedule = {
        "settings": {
            "proTeams": [
                {
                    "id": pid,
                    "byeWeek": 8,
                    "proGamesByScoringPeriod": {
                        "1": [
                            {
                                "id": pid,
                                "startTimeTBD": False,
                                "validForLocking": True,
                                "date": (timezone.now() + timedelta(days=1)).timestamp() * 1000,
                            }
                        ]
                    },
                }
                for pid in (1, 2)
            ]
        }
    }
    return snapshot, data, schedule


def run(action, admin_user, data, schedule, *, verified=None, error=None):
    if verified is None:
        verified = deepcopy(data)
        for entry in verified["teams"][0]["roster"]["entries"]:
            entry["lineupSlotId"] = 20 if entry["lineupSlotId"] == 0 else 0
    with (
        patch("roster_actions.service.ESPNClient") as factory,
        patch("roster_actions.service.fetch_json", return_value=schedule),
    ):
        client = factory.return_value.__enter__.return_value
        client.league.side_effect = [data, verified]
        client.move_lineup.side_effect = error
        try:
            execute_lineup(action, admin_user)
        finally:
            action.refresh_from_db()
        return client


def test_preview_and_verified_execution(lineup, admin_user):
    snapshot, data, schedule = lineup
    action = preview_lineup(snapshot, {1: 20, 2: 0}, admin_user)
    assert action.status == "proposed"
    client = run(action, admin_user, data, schedule)
    assert action.status == "completed"
    assert client.move_lineup.call_count == 1
    assert RosterSnapshot.objects.count() == 2
    assert {
        s.player.espn_id: s.lineup_slot_id
        for s in snapshot.team.roster_snapshots.first().slots.all()
    } == {1: 20, 2: 0}
    with pytest.raises(ESPNError, match="expired or was already"):
        run(action, admin_user, data, schedule)
    assert AuditEvent.objects.filter(kind="lineup.completed").count() == 1


@pytest.mark.parametrize(
    "problem",
    [
        "locked",
        "unknown_lock",
        "started",
        "unknown_schedule",
        "stale",
        "week",
        "owner",
        "eligibility",
        "capacity",
    ],
)
def test_revalidation_prevents_writes(lineup, admin_user, problem):
    snapshot, data, schedule = lineup
    action = preview_lineup(snapshot, {1: 20, 2: 0}, admin_user)
    entries = data["teams"][0]["roster"]["entries"]
    if problem == "locked":
        entries[0]["playerPoolEntry"]["lineupLocked"] = True
    elif problem == "unknown_lock":
        entries[0]["playerPoolEntry"].pop("lineupLocked")
    elif problem == "started":
        schedule["settings"]["proTeams"][0]["proGamesByScoringPeriod"]["1"][0]["date"] = 1
    elif problem == "unknown_schedule":
        schedule["settings"]["proTeams"] = []
    elif problem == "stale":
        entries[0]["lineupSlotId"] = 20
    elif problem == "week":
        data["scoringPeriodId"] = 2
    elif problem == "owner":
        data["teams"][0]["owners"] = ["other"]
    elif problem == "eligibility":
        entries[1]["playerPoolEntry"]["player"]["eligibleSlots"] = [20]
    else:
        data["settings"]["rosterSettings"]["lineupSlotCounts"]["20"] = 0
    with (
        patch("roster_actions.service.ESPNClient") as factory,
        patch("roster_actions.service.fetch_json", return_value=schedule),
    ):
        client = factory.return_value.__enter__.return_value
        client.league.return_value = data
        with pytest.raises(ESPNError):
            execute_lineup(action, admin_user)
        client.move_lineup.assert_not_called()
    action.refresh_from_db()
    assert action.status == "failed"


def test_unmoved_locked_player_can_stay(lineup, admin_user):
    snapshot, data, schedule = lineup
    # Moving only the bench player to eligible IR preserves the locked starter.
    data["teams"][0]["roster"]["entries"][0]["playerPoolEntry"]["lineupLocked"] = True
    schedule["settings"]["proTeams"][0]["proGamesByScoringPeriod"]["1"][0]["date"] = 1
    action = preview_lineup(snapshot, {1: 0, 2: 21}, admin_user)
    verified = deepcopy(data)
    verified["teams"][0]["roster"]["entries"][1]["lineupSlotId"] = 21
    run(action, admin_user, data, schedule, verified=verified)
    assert action.status == "completed"


@pytest.mark.parametrize("error", [None, ESPNWriteUncertain("private response")])
def test_unverified_outcome_cannot_be_replayed(lineup, admin_user, error):
    snapshot, data, schedule = lineup
    action = preview_lineup(snapshot, {1: 20, 2: 0}, admin_user)
    with pytest.raises(ESPNWriteUncertain):
        run(action, admin_user, data, schedule, verified=data, error=error)
    assert action.status == "attempted"
    with pytest.raises(ESPNError, match="already confirmed"):
        run(action, admin_user, data, schedule)
    assert "private" not in str(AuditEvent.objects.last().details)


def test_disabled_expired_and_permissions(lineup, admin_user, settings, django_user_model):
    snapshot, data, schedule = lineup
    action = preview_lineup(snapshot, {1: 20, 2: 0}, admin_user)
    settings.ESPN_LINEUP_WRITES_ENABLED = False
    with pytest.raises(ESPNError, match="disabled"):
        execute_lineup(action, admin_user)
    settings.ESPN_LINEUP_WRITES_ENABLED = True
    user = django_user_model.objects.create_user(username="reader")
    with pytest.raises(ESPNError, match="permission"):
        execute_lineup(action, user)
    RosterAction.objects.filter(pk=action.pk).update(
        created_at=timezone.now() - timedelta(minutes=6)
    )
    with pytest.raises(ESPNError, match="expired"):
        execute_lineup(action, admin_user)


def test_capacity_and_stale_preview(lineup, admin_user):
    snapshot, _, _ = lineup
    with pytest.raises(ESPNError, match="capacity"):
        preview_lineup(snapshot, {1: 0, 2: 0}, admin_user)
    RosterSnapshot.objects.create(team=snapshot.team, scoring_period=1)
    with pytest.raises(ESPNError, match="saved roster changed"):
        preview_lineup(snapshot, {1: 20, 2: 0}, admin_user)


def test_web_preview_confirmation_and_csrf(lineup, admin_user, client, django_user_model, settings):
    snapshot, _, _ = lineup
    assert client.get("/my-team/lineup/").status_code == 302
    user = django_user_model.objects.create_user(username="reader")
    client.force_login(user)
    assert client.get("/my-team/lineup/").status_code == 403
    client.force_login(admin_user)
    response = client.get("/my-team/lineup/")
    assert response.status_code == 200 and b"Preview changes" in response.content
    response = client.post(
        "/my-team/lineup/", {"snapshot": snapshot.pk, "player_1": 20, "player_2": 0}
    )
    action = RosterAction.objects.get()
    assert response.url == f"/my-team/lineup/{action.pk}/"
    assert b"Confirm changes in ESPN" in client.get(response.url).content
    from django.test import Client

    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(admin_user)
    assert csrf_client.post(response.url).status_code == 403
    settings.ESPN_LINEUP_WRITES_ENABLED = False
    assert b"writes are disabled" in client.get(response.url).content
    assert client.post(response.url).status_code == 302
    action.refresh_from_db()
    assert action.status == "proposed"


@pytest.mark.parametrize("status", [200, 403, 429, 500, 302])
def test_transport_payload_single_attempt_and_sanitization(settings, status):
    settings.ESPN_LINEUP_WRITES_ENABLED = True
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, text="secret-response")

    with ESPNClient(
        123, 2026, espn_s2="private", swid="{owner}", transport=httpx.MockTransport(respond)
    ) as client:
        try:
            client.move_lineup(
                team_id=1, week=1, changes=[{"player_id": 2, "from_slot": 20, "to_slot": 0}]
            )
        except ESPNError as exc:
            assert status != 200 and "secret" not in str(exc)
    assert len(requests) == 1
    assert requests[0].url.host == "lm-api-writes.fantasy.espn.com"
    import json

    body = json.loads(requests[0].content)
    assert body["type"] == "ROSTER" and body["isLeagueManager"] is False
    assert body["items"] == [
        {"playerId": 2, "type": "LINEUP", "fromLineupSlotId": 20, "toLineupSlotId": 0}
    ]
