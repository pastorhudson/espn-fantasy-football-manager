"""MCP tools for saved ESPN league data and authorized background refreshes."""

from datetime import timedelta
from urllib.parse import urlparse
from uuid import UUID

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.routing import Route

from leagues.espn.client import ESPNError
from roster_actions.models import RosterAction
from roster_actions.service import execute_lineup, manager_snapshot, preview_lineup

from .dispatch import enqueue_update
from .matchups import matchups_data, my_matchup_data, schedule_data
from .mcp_auth import DEFAULT_OAUTH_SCOPES, DjangoOAuthProvider
from .mcp_data import (
    league_rosters_data,
    league_teams_data,
    manager_roster_data,
    player_projections_data,
    sync_status_data,
)
from .models import TradeOffer
from .nfl_schedule import nfl_schedule_data, player_schedule_data
from .trades import list_offer_evidence, offer_evidence
from .transactions import league_transactions_data

provider = DjangoOAuthProvider()
public_url = urlparse(settings.PUBLIC_BASE_URL)
client_registration_options = ClientRegistrationOptions(
    enabled=True,
    valid_scopes=["league:read", "league:sync", "league:lineup"],
    default_scopes=list(DEFAULT_OAUTH_SCOPES),
)
mcp = MCPServer(
    "Fantasy Football Manager",
    instructions=("Read saved ESPN league data, request background refreshes, and prepare approved lineup "
                  "changes when authorized. State uncertainty and never retry an unverified lineup write."),
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=settings.PUBLIC_BASE_URL,
        resource_server_url=settings.MCP_RESOURCE_URL,
        validate_token_resource=True,
        required_scopes=["league:read"],
        scopes_supported=list(DEFAULT_OAUTH_SCOPES),
        client_registration_options=client_registration_options,
    ),
)
mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp", stateless_http=True, json_response=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=[public_url.netloc, "127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=[
            f"{public_url.scheme}://{public_url.netloc}",
            "http://127.0.0.1:*",
            "http://localhost:*",
            "http://[::1]:*",
        ],
    ),
)
# Keep sync opt-in while advertising read and lineup access as the default grant.
oauth_metadata = build_metadata(
    issuer_url=settings.PUBLIC_BASE_URL,
    service_documentation_url=None,
    client_registration_options=client_registration_options,
    revocation_options=RevocationOptions(),
).model_copy(update={"scopes_supported": list(DEFAULT_OAUTH_SCOPES)})
oauth_metadata_route_index = next(
    index for index, route in enumerate(mcp_app.routes)
    if route.path == "/.well-known/oauth-authorization-server"
)
mcp_app.routes[oauth_metadata_route_index] = Route(
    "/.well-known/oauth-authorization-server",
    endpoint=cors_middleware(MetadataHandler(oauth_metadata).handle, ["GET", "OPTIONS"]),
    methods=["GET", "OPTIONS"],
)


@mcp.tool(title="List trade offers",
          description="List pending ESPN trade offers with players, teams, projections, and injuries.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def list_trade_offers() -> dict:
    offers = await sync_to_async(list_offer_evidence)()
    return {"offers": offers, "count": len(offers)}


@mcp.tool(title="Get trade offer",
          description="Get complete saved evidence for one ESPN trade offer by its offer ID.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def get_trade_offer(offer_id: str) -> dict:
    def get():
        offer = TradeOffer.objects.select_related("league", "proposing_team").filter(
            espn_id=offer_id
        ).first()
        return offer_evidence(offer) if offer else None
    offer = await sync_to_async(get)()
    return {"offer": offer, "found": offer is not None}


def read_only_tool(title, description):
    return mcp.tool(
        title=title, description=description,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )


@read_only_tool("Get my roster", "Get the manager's latest roster, lineup slots, projections, and injuries.")
async def get_my_roster() -> dict:
    return await sync_to_async(manager_roster_data)()


@read_only_tool(
    "Get sync status",
    "Report the latest successful ESPN sync and manager roster observation times, their ages, "
    "saved scoring periods, and whether an update is queued, running, or available.",
)
async def get_sync_status() -> dict:
    return await sync_to_async(sync_status_data)()


def _request_sync(user_id):
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return {"status": "forbidden", "reason": "invalid_user"}
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return {"status": "forbidden", "reason": "invalid_user"}
    if not user.has_perms(["decisions.view_decision", "leagues.request_sync"]):
        return {
            "status": "forbidden",
            "reason": "missing_permission",
            "message": "Your account needs the same permissions as the Update now button.",
        }
    result = enqueue_update()
    enqueued = result.get("enqueued", False)
    return {
        "status": "queued" if enqueued else "not_queued",
        "queued": enqueued,
        "phase": result["phase"],
        "message": result["message"],
    }


@mcp.tool(
    title="Trigger ESPN sync",
    description=(
        "Request a background refresh of saved ESPN league data. Requires league:sync and the "
        "manager's existing Update now permissions. A queued request is not a completed refresh; "
        "poll get_sync_status before relying on newer data. This does not change the ESPN roster."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
)
async def trigger_sync() -> dict:
    access_token = get_access_token()
    if access_token is None:
        return {"status": "unauthorized", "message": "An authenticated league connection is required."}
    if "league:sync" not in access_token.scopes:
        return {
            "status": "forbidden",
            "reason": "missing_scope",
            "message": "Reconnect and authorize the league:sync scope to request updates.",
        }
    return await sync_to_async(_request_sync)(access_token.subject)


def _lineup_identity(access_token):
    if access_token is None:
        return {"status": "unauthorized", "message": "An authenticated league connection is required."}
    if "league:lineup" not in access_token.scopes:
        return {
            "status": "forbidden",
            "reason": "missing_scope",
            "message": "Reconnect and authorize the league:lineup scope to manage lineups.",
        }
    try:
        user_id = int(access_token.subject)
    except (TypeError, ValueError):
        return {"status": "forbidden", "reason": "invalid_user"}
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return {"status": "forbidden", "reason": "invalid_user"}
    if not user.has_perms(["decisions.view_decision", "roster_actions.execute_lineup"]):
        return {
            "status": "forbidden",
            "reason": "missing_permission",
            "message": "Your account needs the same permissions as the Edit lineup page.",
        }
    client_id = getattr(access_token, "client_id", None)
    if not client_id:
        return {"status": "forbidden", "reason": "invalid_client"}
    return user, str(client_id)


def _lineup_action_url(action):
    path = reverse("lineup-confirm", args=[action.pk])
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}{path}"


def _mcp_preview_lineup(user, client_id, snapshot_id, moves):
    try:
        if type(snapshot_id) is not int or not isinstance(moves, dict) or not moves:
            raise ESPNError("Provide the current roster snapshot ID and at least one player move.")
        snapshot = manager_snapshot()
        if snapshot.pk != snapshot_id:
            raise ESPNError("The saved roster changed. Get the latest roster and preview again.")
        targets = {
            row.player.espn_id: row.lineup_slot_id
            for row in snapshot.slots.select_related("player")
        }
        normalized_moves = {}
        for player_id, target_slot in moves.items():
            try:
                player_id = int(player_id)
            except (TypeError, ValueError):
                raise ESPNError("Each move must use a roster player ID and an integer slot ID.") from None
            if type(target_slot) is not int or player_id in normalized_moves or player_id not in targets:
                raise ESPNError("Each move must use a roster player ID and an integer slot ID.")
            normalized_moves[player_id] = target_slot
        targets.update(normalized_moves)
        action = preview_lineup(snapshot, targets, user, mcp_client_id=client_id)
    except ESPNError as exc:
        return {"status": "rejected", "message": str(exc)}
    return {
        "status": "previewed",
        "action_id": str(action.idempotency_key),
        "snapshot_id": snapshot.pk,
        "week": snapshot.scoring_period,
        "changes": action.payload["changes"],
        "approval_url": _lineup_action_url(action),
        "expires_at": (action.created_at + timedelta(minutes=5)).isoformat(),
        "message": "Review these exact changes in Marvn and approve them before asking MCP to submit.",
    }


def _mcp_action(user, client_id, action_id):
    try:
        action_id = UUID(action_id)
    except (TypeError, ValueError, AttributeError):
        return None
    return (
        RosterAction.objects.select_related("decision__team__league", "decision__roster_snapshot")
        .filter(
            idempotency_key=action_id,
            payload__user_id=user.pk,
            payload__mcp_client_id=client_id,
            decision__kind="manual_lineup",
        )
        .first()
    )


def _mcp_action_status(action, message=None):
    expired = (
        action.status == RosterAction.Status.PROPOSED
        and action.created_at < timezone.now() - timedelta(minutes=5)
    )
    if action.status == RosterAction.Status.COMPLETED:
        status = "verified"
        default_message = "ESPN confirmed the lineup and the saved roster was updated."
    elif action.status in {RosterAction.Status.ATTEMPTED, RosterAction.Status.APPROVED}:
        status = "uncertain"
        default_message = "Check ESPN before doing anything else; do not resubmit this action."
    elif action.status == RosterAction.Status.FAILED:
        status = "not_sent"
        default_message = "No lineup change was sent. Review the error and create a fresh preview if needed."
    elif expired:
        status = "expired"
        default_message = "This preview expired. Create a fresh preview before requesting a change."
    elif action.payload.get("mcp_approved"):
        status = "approved"
        default_message = "Approved in Marvn and ready for one MCP submission."
    else:
        status = "awaiting_approval"
        default_message = "Approve these exact changes in Marvn before submitting."
    result = {
        "status": status,
        "action_status": action.status,
        "action_id": str(action.idempotency_key),
        "approved": bool(action.payload.get("mcp_approved")),
        "changes": action.payload.get("changes", []),
        "message": message or default_message,
    }
    if action.status == RosterAction.Status.PROPOSED and not expired:
        result["approval_url"] = _lineup_action_url(action)
    return result


def _get_mcp_lineup_status(user, client_id, action_id):
    action = _mcp_action(user, client_id, action_id)
    return _mcp_action_status(action) if action else {
        "status": "not_found",
        "message": "No lineup action exists for this account and MCP connection.",
    }


def _submit_mcp_lineup(user, client_id, action_id):
    action = _mcp_action(user, client_id, action_id)
    if action is None:
        return {"status": "not_found", "message": "No lineup action exists for this account and MCP connection."}
    if action.status != RosterAction.Status.PROPOSED:
        return _mcp_action_status(action)
    if action.created_at < timezone.now() - timedelta(minutes=5):
        return _mcp_action_status(action)
    if not action.payload.get("mcp_approved"):
        return _mcp_action_status(action)
    try:
        execute_lineup(action, user, mcp_client_id=client_id)
    except ESPNError as exc:
        action.refresh_from_db()
        message = str(exc)
        if action.status in {RosterAction.Status.ATTEMPTED, RosterAction.Status.APPROVED}:
            message = f"{message} Check ESPN before doing anything else; do not resubmit this action."
        return _mcp_action_status(action, message=message)
    action.refresh_from_db()
    return _mcp_action_status(action)


@mcp.tool(
    title="Preview lineup changes",
    description=(
        "Preview explicit player-to-slot moves against the latest saved roster. Requires the "
        "league:lineup scope and lineup permissions. This does not write to ESPN; approve the exact "
        "preview in the linked Marvn page before submitting."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False),
)
async def preview_lineup_changes(snapshot_id: int, moves: dict[str, int]) -> dict:
    identity = await sync_to_async(_lineup_identity)(get_access_token())
    if isinstance(identity, dict):
        return identity
    user, client_id = identity
    return await sync_to_async(_mcp_preview_lineup)(user, client_id, snapshot_id, moves)


@mcp.tool(
    title="Submit approved lineup changes",
    description=(
        "Submit one exact lineup preview after it has been approved in Marvn. Requires the "
        "league:lineup scope, lineup permissions, and a fresh approval. ESPN locks and schedule are "
        "rechecked. Never retry an uncertain result; check ESPN and get_lineup_action_status."
    ),
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
)
async def submit_lineup(action_id: str) -> dict:
    identity = await sync_to_async(_lineup_identity)(get_access_token())
    if isinstance(identity, dict):
        return identity
    user, client_id = identity
    return await sync_to_async(_submit_mcp_lineup)(user, client_id, action_id)


@read_only_tool(
    "Get lineup action status",
    "Check a lineup preview or submission created by this MCP connection. Uncertain actions must not be retried.",
)
async def get_lineup_action_status(action_id: str) -> dict:
    identity = await sync_to_async(_lineup_identity)(get_access_token())
    if isinstance(identity, dict):
        return identity
    user, client_id = identity
    return await sync_to_async(_get_mcp_lineup_status)(user, client_id, action_id)


@read_only_tool("List league teams", "List every team in the configured ESPN league.")
async def list_league_teams() -> dict:
    return await sync_to_async(league_teams_data)()


@read_only_tool("Get league rosters", "Get the latest saved roster for every team in the ESPN league.")
async def get_league_rosters() -> dict:
    return await sync_to_async(league_rosters_data)()


@read_only_tool(
    "List player projections",
    "List all ESPN projections available in the latest league rosters and bounded free-agent sample.",
)
async def list_player_projections() -> dict:
    return await sync_to_async(player_projections_data)()


@read_only_tool("Get my matchup", "Get the manager's opponent and both saved starting lineups for a scoring week. Defaults to the latest synced week; missing lineups are explicit.")
async def get_my_matchup(week: int | None = None) -> dict:
    return await sync_to_async(my_matchup_data)(week)


@read_only_tool("Get league matchups", "Get all matchups and saved starting lineups for a scoring week. Scores are matchup-period totals, which may span several weeks.")
async def get_league_matchups(week: int | None = None) -> dict:
    return await sync_to_async(matchups_data)(week)


@read_only_tool("Get league schedule", "Get the saved season schedule, optionally filtered by ESPN team ID. Open sides may be byes or undecided opponents. Future schedules may change.")
async def get_league_schedule(team_id: int | None = None) -> dict:
    return await sync_to_async(schedule_data)(team_id)


@read_only_tool(
    "Get league transactions",
    "Get saved pickups, drops, and trades, newest first, with player names, sending and receiving "
    "teams, ESPN status, and timestamps. Optional ESPN team/player IDs filter whole transactions. "
    "Limit is 1–200. History covers saved sync observations; pending offers use list_trade_offers.",
)
async def get_league_transactions(
    team_id: int | None = None, player_id: int | None = None, limit: int = 50,
) -> dict:
    return await sync_to_async(league_transactions_data)(team_id, player_id, limit)


@mcp.tool(title="Get NFL game schedule",
          description="Fetch live ESPN regular-season NFL games, kickoff times, opponents, and status. "
          "Week 1–18 defaults to the saved league week. Time zone uses an IANA name.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
async def get_nfl_schedule(week: int | None = None, timezone_name: str = "America/New_York") -> dict:
    return await sync_to_async(nfl_schedule_data)(week, timezone_name)


@mcp.tool(title="Get player schedules and decision times",
          description="Find my first/next kickoff and each roster player's live ESPN game and suggested "
          "injury-review time. Includes bench alternatives. Uses latest saved roster; actual lineup locks "
          "and availability must be confirmed in ESPN. Optional fantasy team ID and player ID filter "
          "the results; week is NFL regular-season week 1–18, defaulting to saved league week.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
async def get_player_schedule(week: int | None = None, team_id: int | None = None,
                              player_id: int | None = None,
                              timezone_name: str = "America/New_York") -> dict:
    return await sync_to_async(player_schedule_data)(week, team_id, player_id, timezone_name)
