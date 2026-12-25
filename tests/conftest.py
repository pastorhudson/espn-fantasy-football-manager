from datetime import timedelta

import pytest
from django.utils import timezone

from leagues.models import FantasyTeam, League, RosterSlot, RosterSnapshot
from players.models import Player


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