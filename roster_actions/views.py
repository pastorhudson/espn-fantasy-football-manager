from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from decisions.views import slot_name
from leagues.espn.client import ESPNError

from .models import RosterAction
from .service import approve_mcp_lineup, execute_lineup, manager_snapshot, preview_lineup


class LineupView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = ("decisions.view_decision", "roster_actions.execute_lineup")

    def get(self, request):
        try:
            snapshot = manager_snapshot()
        except ESPNError as exc:
            return render(request, "roster_actions/edit.html", {"error": str(exc)})
        counts = snapshot.team.league.settings.get("rosterSettings", {}).get("lineupSlotCounts", {})
        rows = []
        for row in snapshot.slots.select_related("player").order_by(
            "lineup_slot_id", "player__name"
        ):
            options = [
                {"id": int(k), "name": slot_name(int(k))}
                for k, count in counts.items()
                if count and (int(k) == row.lineup_slot_id or int(k) in row.eligible_slots)
            ]
            rows.append({"row": row, "options": options})
        return render(request, "roster_actions/edit.html", {"snapshot": snapshot, "rows": rows})

    def post(self, request):
        try:
            snapshot = manager_snapshot()
            if int(request.POST.get("snapshot", "0")) != snapshot.pk:
                raise ESPNError("Your saved roster changed. Reload the editor.")
            targets = {
                r.player.espn_id: int(request.POST[f"player_{r.player.espn_id}"])
                for r in snapshot.slots.select_related("player")
            }
            action = preview_lineup(snapshot, targets, request.user)
        except (ValueError, KeyError):
            return HttpResponseBadRequest("Choose a slot for every roster player.")
        except ESPNError as exc:
            messages.error(request, str(exc))
            return redirect("lineup-edit")
        return redirect("lineup-confirm", pk=action.pk)


class LineupConfirmView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = ("decisions.view_decision", "roster_actions.execute_lineup")

    def action(self, request, pk):
        return get_object_or_404(
            RosterAction.objects.select_related(
                "decision__team__league", "decision__roster_snapshot"
            ),
            pk=pk,
            decision__kind="manual_lineup",
            payload__user_id=request.user.pk,
        )

    def get(self, request, pk):
        action = self.action(request, pk)
        changes = [
            {**c, "from_name": slot_name(c["from_slot"]), "to_name": slot_name(c["to_slot"])}
            for c in action.payload["changes"]
        ]
        return render(
            request,
            "roster_actions/confirm.html",
            {
                "action": action,
                "changes": changes,
                "writes_enabled": settings.ESPN_LINEUP_WRITES_ENABLED,
                "mcp_approval": bool(action.payload.get("mcp_client_id")),
            },
        )

    def post(self, request, pk):
        action = self.action(request, pk)
        if action.payload.get("mcp_client_id"):
            try:
                approve_mcp_lineup(action, request.user)
            except ESPNError as exc:
                messages.error(request, str(exc))
                return redirect("lineup-confirm", pk=pk)
            messages.success(request, "Approved these exact changes for ChatGPT to submit once.")
            return redirect("lineup-confirm", pk=pk)
        try:
            execute_lineup(action, request.user)
        except ESPNError as exc:
            messages.error(request, str(exc))
            return redirect("lineup-confirm", pk=pk)
        messages.success(request, "Your lineup change was verified in ESPN.")
        return redirect("my-team")
