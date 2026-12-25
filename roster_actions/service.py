"""Manual lineup previews and single-attempt execution for the configured team."""

from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from decisions.models import Decision
from decisions.sources.client import fetch_json
from decisions.sources.free import SCHEDULE_BASE, game_context, parse_schedule
from leagues.espn.client import ESPNClient, ESPNError, ESPNWriteUncertain
from leagues.espn.sync import points, save_player
from leagues.locking import sync_lease
from leagues.models import FantasyTeam, RosterSlot, RosterSnapshot, SyncLease

from .models import AuditEvent, RosterAction


def manager_snapshot():
    team = (
        FantasyTeam.objects.filter(
            league__espn_id=settings.ESPN_LEAGUE_ID,
            league__season=settings.ESPN_SEASON,
            espn_id=settings.ESPN_TEAM_ID,
        )
        .select_related("league")
        .first()
    )
    snapshot = team.roster_snapshots.order_by("-captured_at", "-pk").first() if team else None
    if snapshot is None:
        raise ESPNError("Update the league to save your roster first.")
    return snapshot


def validate_targets(rows, counts, targets):
    """Validate the complete resulting roster, including atomic swaps."""
    try:
        capacities = {int(k): v for k, v in counts.items()}
        if not capacities or any(type(v) is not int or v < 0 for v in capacities.values()):
            raise ValueError
        if set(targets) != {r["player_id"] for r in rows}:
            raise ValueError
        for row in rows:
            target = targets[row["player_id"]]
            if type(target) is not int or target not in capacities:
                raise ValueError
            if target != row["slot"] and target not in row["eligible"]:
                raise ESPNError(f"{row['name']} is not eligible for that slot.")
        used = Counter(targets.values())
        if any(used[slot] > capacity for slot, capacity in capacities.items()):
            raise ESPNError(
                "The proposed lineup exceeds a roster slot's capacity. Include both players in a swap."
            )
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ESPNError(
            "Incomplete roster, eligibility, or lineup rules. Update and try again."
        ) from None
    return [
        {
            "player_id": r["player_id"],
            "name": r["name"],
            "from_slot": r["slot"],
            "to_slot": targets[r["player_id"]],
        }
        for r in rows
        if r["slot"] != targets[r["player_id"]]
    ]


def preview_lineup(snapshot, targets, user, *, mcp_client_id=None):
    if snapshot.pk != manager_snapshot().pk:
        raise ESPNError("The saved roster changed. Reload the editor.")
    if (
        snapshot.scoring_period != snapshot.team.league.scoring_period
        or snapshot.captured_at < timezone.now() - timedelta(hours=2)
    ):
        raise ESPNError("Update the league before editing this roster.")
    rows = [
        {
            "player_id": r.player.espn_id,
            "name": r.player.name,
            "slot": r.lineup_slot_id,
            "eligible": r.eligible_slots,
        }
        for r in snapshot.slots.select_related("player")
    ]
    counts = snapshot.team.league.settings.get("rosterSettings", {}).get("lineupSlotCounts", {})
    changes = validate_targets(rows, counts, targets)
    if not changes:
        raise ESPNError("No lineup changes selected.")
    payload = {
        "user_id": user.pk,
        "targets": {str(k): v for k, v in targets.items()},
        "original": {str(r["player_id"]): r["slot"] for r in rows},
        "changes": changes,
    }
    if mcp_client_id is not None:
        payload.update({"mcp_client_id": mcp_client_id, "mcp_approved": False})
    with transaction.atomic():
        decision = Decision.objects.create(
            team=snapshot.team,
            roster_snapshot=snapshot,
            kind="manual_lineup",
            shadow_mode=False,
            rationale="Manager-selected lineup changes; confirmation required.",
            recommendation={"changes": changes},
        )
        action = RosterAction.objects.create(
            decision=decision,
            payload=payload,
        )
        AuditEvent.objects.create(
            league=snapshot.team.league,
            action=action,
            kind="lineup.preview",
            details={"user_id": user.pk, **({"mcp_client_id": mcp_client_id} if mcp_client_id else {})},
        )
    return action


def approve_mcp_lineup(action, user):
    if not user.has_perms(["decisions.view_decision", "roster_actions.execute_lineup"]):
        raise ESPNError("You do not have permission to change lineups.")
    with transaction.atomic():
        locked = RosterAction.objects.select_for_update().get(pk=action.pk)
        payload = locked.payload
        if (
            payload.get("user_id") != user.pk
            or not payload.get("mcp_client_id")
            or locked.decision.kind != "manual_lineup"
        ):
            raise ESPNError("This lineup preview does not belong to your account.")
        if locked.status != RosterAction.Status.PROPOSED:
            raise ESPNError("This preview was already approved or submitted. Check its status.")
        if locked.created_at < timezone.now() - timedelta(minutes=5):
            raise ESPNError("This preview expired. Create a new preview before approving.")
        payload["mcp_approved"] = True
        payload["mcp_approved_at"] = timezone.now().isoformat()
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
        AuditEvent.objects.create(
            league=locked.decision.team.league,
            action=locked,
            kind="lineup.mcp_approved",
            details={"user_id": user.pk, "mcp_client_id": payload["mcp_client_id"]},
        )
    return locked


def live_rows(data, team):
    try:
        if data["id"] != team.league.espn_id or data["seasonId"] != team.league.season:
            raise ValueError
        item = next(t for t in data["teams"] if t["id"] == team.espn_id)
        rows = []
        for entry in item["roster"]["entries"]:
            player = entry["playerPoolEntry"]["player"]
            rows.append(
                {
                    "player_id": player["id"],
                    "name": player["fullName"],
                    "slot": entry["lineupSlotId"],
                    "eligible": player["eligibleSlots"],
                    "locked": entry["playerPoolEntry"].get("lineupLocked"),
                    "player": player,
                }
            )
        if not rows or len({r["player_id"] for r in rows}) != len(rows):
            raise ValueError
        return rows
    except (KeyError, TypeError, ValueError, StopIteration):
        raise ESPNError("ESPN roster data is incomplete; no change sent.") from None


def execute_lineup(action, user, *, mcp_client_id=None):
    if not user.has_perm("roster_actions.execute_lineup"):
        raise ESPNError("You do not have permission to change lineups.")
    action_client_id = action.payload.get("mcp_client_id")
    if action_client_id is not None:
        if action_client_id != mcp_client_id or not action.payload.get("mcp_approved"):
            raise ESPNError("This MCP preview needs approval and submission from its requesting connection.")
    elif mcp_client_id is not None:
        raise ESPNError("This preview does not belong to the requesting MCP connection.")
    if not settings.ESPN_LINEUP_WRITES_ENABLED:
        raise ESPNError("Manual ESPN writes are disabled. The preview has been saved.")
    team = action.decision.team
    if (
        team.espn_id != settings.ESPN_TEAM_ID
        or team.league.espn_id != settings.ESPN_LEAGUE_ID
        or team.league.season != settings.ESPN_SEASON
        or action.payload.get("user_id") != user.pk
        or action.decision.kind != "manual_lineup"
    ):
        raise ESPNError("This lineup preview does not belong to your configured team and account.")
    with sync_lease(team.league.espn_id, team.league.season) as lease:
        # Atomic claim prevents duplicate clicks and deliveries from ever sending twice.
        claimed = RosterAction.objects.filter(
            pk=action.pk,
            status=RosterAction.Status.PROPOSED,
            created_at__gte=timezone.now() - timedelta(minutes=5),
        ).update(status=RosterAction.Status.APPROVED, updated_at=timezone.now())
        if not claimed:
            raise ESPNError(
                "This preview expired or was already confirmed. Check its status before a new change."
            )
        sent = False
        try:
            with ESPNClient(
                team.league.espn_id,
                team.league.season,
                espn_s2=settings.ESPN_S2,
                swid=settings.ESPN_SWID,
            ) as client:
                data = client.league()
                rows = live_rows(data, team)
                week = data.get("scoringPeriodId")
                if week != action.decision.roster_snapshot.scoring_period:
                    raise ESPNError(
                        "ESPN's current scoring week changed. Update and preview again."
                    )
                if {str(r["player_id"]): r["slot"] for r in rows} != action.payload["original"]:
                    raise ESPNError(
                        "Your ESPN roster changed since the preview. Update and preview again."
                    )
                if not any(
                    str(owner).upper() == settings.ESPN_SWID.upper()
                    for t in data["teams"]
                    if t["id"] == team.espn_id
                    for owner in t.get("owners", [])
                ):
                    raise ESPNError("The configured ESPN account is not an owner of this team.")
                targets = {int(k): v for k, v in action.payload["targets"].items()}
                changes = validate_targets(
                    rows,
                    data["settings"].get("rosterSettings", {}).get("lineupSlotCounts", {}),
                    targets,
                )
                # Fresh uncached schedule: preview evidence must not authorize a write.
                schedule = parse_schedule(
                    fetch_json(f"{SCHEDULE_BASE}{team.league.season}?view=proTeamSchedules_wl")
                )
                now = timezone.now()
                for row in rows:
                    if row["slot"] == targets[row["player_id"]]:
                        continue
                    context = game_context(
                        schedule.get(str(row["player"].get("proTeamId"))), week, now
                    )
                    if row["locked"] is not False or context["state"] not in {"scheduled", "bye"}:
                        raise ESPNError(
                            f"{row['name']} is locked or lock/schedule evidence is unknown."
                        )
                if not SyncLease.objects.filter(
                    key=lease[0], token=lease[1], expires_at__gt=now
                ).exists():
                    raise ESPNError("Lineup reservation expired; no change sent.")
                _record(action, RosterAction.Status.ATTEMPTED, "lineup.attempted", user)
                sent = True
                client.move_lineup(team_id=team.espn_id, week=week, changes=changes)
                verified = client.league()
                observed = live_rows(verified, team)
                if (
                    verified.get("scoringPeriodId") != week
                    or {r["player_id"]: r["slot"] for r in observed} != targets
                ):
                    raise ESPNWriteUncertain(
                        "ESPN has not confirmed the new lineup. Check ESPN; do not resubmit."
                    )
                with transaction.atomic():
                    snapshot = RosterSnapshot.objects.create(team=team, scoring_period=week)
                    for row in observed:
                        player = save_player(row["player"])
                        RosterSlot.objects.create(
                            snapshot=snapshot,
                            player=player,
                            lineup_slot_id=row["slot"],
                            eligible_slots=player.eligible_slots,
                            injury_status=player.injury_status,
                            pro_team_id=player.pro_team_id,
                            projected_points=points(row["player"], team.league.season, week, 1),
                            actual_points=points(row["player"], team.league.season, week, 0),
                        )
                    _record(action, RosterAction.Status.COMPLETED, "lineup.completed", user)
        except Exception as exc:
            # Once dispatched, any unverified outcome requires manual reconciliation.
            status = RosterAction.Status.ATTEMPTED if sent else RosterAction.Status.FAILED
            _record(
                action,
                status,
                "lineup.uncertain" if sent else "lineup.failed",
                user,
                error_type=type(exc).__name__,
            )
            if sent:
                raise ESPNWriteUncertain(
                    "Lineup outcome is unverified. Check ESPN before making another change."
                ) from None
            if isinstance(exc, ESPNError):
                raise
            raise ESPNError(
                "Lineup validation failed; no change sent. Update and try again."
            ) from None
    return action


def _record(action, status, kind, user, **details):
    action.status = status
    action.save(update_fields=["status", "updated_at"])
    AuditEvent.objects.create(
        league=action.decision.team.league,
        action=action,
        kind=kind,
        details={"user_id": user.pk, **details},
    )
