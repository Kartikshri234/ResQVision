"""REST API for ResQVision. Every endpoint is role-aware: admins see everything,
police and hospital users only see accidents their organisation was alerted about."""
from datetime import timedelta
import csv
from functools import wraps
import hmac
import io
import logging
import math
import mimetypes

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.db.models import Avg, Count, F, Q
from django.db.models.functions import ExtractHour, TruncDate
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from . import services
from .models import (Accident, Alert, Ambulance, Camera, Hospital, Notification, PoliceStation,
                     SystemSetting, TimelineEvent)

User = get_user_model()
log = logging.getLogger("resqvision")
ACTIVE = ["confirmed", "alert_sent", "accepted", "team_dispatched", "arrived"]
DONE = ["resolved", "closed"]


# ---------------------------------------------------------------- helpers
def err(msg, code=400):
    return Response({"error": msg}, status=code)


def admin_only(fn):
    @wraps(fn)
    def wrapper(request, *args, **kwargs):
        if request.user.role != "admin":
            return err("Admin access required.", 403)
        return fn(request, *args, **kwargs)
    return wrapper


def my_org(user):
    if user.role == "police":
        return getattr(user, "police_profile", None)
    if user.role == "hospital":
        return getattr(user, "hospital_profile", None)
    return None


def _my_ambulance(user):
    return getattr(user, "ambulance_profile", None) if user.role == "ambulance" else None


def base_qs():
    return Accident.objects.select_related("camera").prefetch_related(
        "alerts__police_station", "alerts__hospital", "alerts__ambulance", "timeline")


def scoped(user):
    qs = base_qs()
    if user.role == "admin":
        return qs
    if user.role == "ambulance":
        amb = _my_ambulance(user)
        return qs.filter(alerts__ambulance=amb) if amb else qs.none()
    org = my_org(user)
    if not org:
        return qs.none()
    field = "alerts__police_station" if user.role == "police" else "alerts__hospital"
    return qs.filter(**{field: org})


def kind_status(alerts, kind):
    sts = [a.status for a in alerts if a.kind == kind]
    if not sts:
        return "none"
    live = [s for s in sts if s != "rejected"]
    if not live:
        return "rejected"
    return max(live, key=lambda s: services.RANK[s])


def alert_json(al):
    return {
        "id": al.id, "kind": al.kind, "org": al.org_name, "distance_km": al.distance_km,
        "status": al.status, "reject_reason": al.reject_reason, "team_name": al.team_name,
        "notes": al.notes,
        "ambulance": al.ambulance.vehicle_number if al.ambulance_id else "",
        "updated_at": al.updated_at.isoformat(),
    }


def accident_json(a, user, detail=False):
    alerts = list(a.alerts.all())
    org = my_org(user)
    amb = _my_ambulance(user)
    mine = None
    for al in alerts:
        if org and ((user.role == "police" and al.police_station_id == org.id) or
                    (user.role == "hospital" and al.hospital_id == org.id)):
            mine = alert_json(al)
        elif amb and al.ambulance_id == amb.id:
            mine = alert_json(al)
    d = {
        "id": a.id, "accident_id": a.accident_id, "detected_at": a.detected_at.isoformat(),
        "latitude": a.latitude, "longitude": a.longitude, "location": a.location,
        "camera": a.camera.camera_id if a.camera else "", "camera_name": a.camera.name if a.camera else "",
        "accident_type": a.accident_type, "confidence": round(a.confidence * 100),
        "severity": a.severity, "vehicles": a.vehicles, "people_count": a.people_count,
        # Evidence is served by evidence() below, which checks the signed-in user may see this accident.
        "snapshot": f"/api/accidents/{a.id}/evidence/snapshot/" if a.snapshot else "",
        "video": f"/api/accidents/{a.id}/evidence/video/" if a.video else "",
        "status": a.status, "status_label": a.get_status_display(), "is_simulated": a.is_simulated,
        "police_status": kind_status(alerts, "police"), "hospital_status": kind_status(alerts, "hospital"),
        "my_alert": mine,
    }
    if detail:
        d["timeline"] = [{"message": t.message, "actor": t.actor, "at": t.created_at.isoformat()}
                         for t in a.timeline.all()]
        if user.role == "admin":
            d["alerts"] = [alert_json(x) for x in alerts]
    return d


def detail(pk, user):
    return accident_json(get_object_or_404(base_qs(), pk=pk), user, True)


def _hospitals():
    """Hospitals with their ambulance counts computed in the same query (instead of 2 queries each)."""
    return Hospital.objects.annotate(
        n_amb=Count("ambulances", distinct=True),
        n_free=Count("ambulances", filter=Q(ambulances__status="available"), distinct=True))


def org_json(o, kind, admin=False):
    """`admin=True` also reveals the login username; other roles must not learn who can sign in where."""
    d = {"id": o.id, "kind": kind, "name": o.name, "address": o.address, "latitude": o.latitude,
         "longitude": o.longitude, "phone": o.phone, "is_active": o.is_active}
    if admin:
        d["account"] = o.account.username if o.account_id else ""
    if kind == "hospital":
        n_amb, n_free = getattr(o, "n_amb", None), getattr(o, "n_free", None)
        d.update(accepting_emergencies=o.accepting_emergencies, total_beds=o.total_beds,
                 available_beds=o.available_beds,
                 ambulances=n_amb if n_amb is not None else o.ambulances.count(),
                 ambulances_available=(n_free if n_free is not None
                                       else o.ambulances.filter(status="available").count()))
    return d


def daily_counts(qs, days):
    """Accidents per local day for the last `days` days, using ONE grouped query."""
    today = timezone.localdate()
    rows = (qs.filter(detected_at__date__gte=today - timedelta(days=days - 1))
            .annotate(d=TruncDate("detected_at")).values("d").annotate(n=Count("id")).order_by())
    by_day = {r["d"]: r["n"] for r in rows}
    out = []
    for i in range(days - 1, -1, -1):
        day = today - timedelta(days=i)
        out.append({"date": day.strftime("%d %b"), "count": by_day.get(day, 0)})
    return out


def false_alarm_count():
    """Dismissed detections: closed without any service ever being alerted."""
    return Accident.objects.filter(status="closed", alerts__isnull=True).count()


def camera_json(c):
    return {"id": c.id, "camera_id": c.camera_id, "name": c.name, "latitude": c.latitude,
            "longitude": c.longitude, "road_name": c.road_name, "stream_url": c.stream_url,
            "is_active": c.is_active, "last_seen": c.last_seen.isoformat() if c.last_seen else None,
            "is_online": c.is_online}


# ---------------------------------------------------------------- dashboard / map
@api_view(["GET"])
def dashboard(request):
    u = request.user
    qs = scoped(u).distinct()
    if u.role == "admin":
        daily = daily_counts(Accident.objects.all(), 7)
        false_alarms = false_alarm_count()
        return Response({
            "role": "admin",
            "total": Accident.objects.count(),
            "active": Accident.objects.filter(status__in=ACTIVE).count(),
            "pending_responses": Alert.objects.filter(status="pending").exclude(accident__status="closed").count(),
            "resolved": Accident.objects.filter(status__in=DONE).count() - false_alarms,
            "false_alarms": false_alarms,
            "verification_pending": Accident.objects.filter(status="verification_pending").count(),
            "hospitals": Hospital.objects.filter(is_active=True).count(),
            "police": PoliceStation.objects.filter(is_active=True).count(),
            "cameras": Camera.objects.filter(is_active=True).count(),
            "daily": daily,
            "recent": [accident_json(a, u) for a in qs[:6]],
        })
    org = my_org(u)
    alerts = Alert.objects.none()
    if org:
        alerts = Alert.objects.filter(**{"police_station" if u.role == "police" else "hospital": org})
    data = {
        "role": u.role, "org": org.name if org else "",
        "new": alerts.filter(status="pending").exclude(accident__status="closed").count(),
        "active": alerts.filter(status__in=["accepted", "dispatched", "arrived"]).count(),
        "resolved": alerts.filter(status="resolved").count(),
        "rejected": alerts.filter(status="rejected").count(),
        "recent": [accident_json(a, u) for a in qs[:6]],
    }
    if u.role == "hospital" and org:
        data["hospital"] = org_json(org, "hospital")
    return Response(data)


@api_view(["GET"])
def map_data(request):
    u = request.user
    wanted = ACTIVE + (["verification_pending"] if u.role == "admin" else [])
    accs = scoped(u).filter(status__in=wanted).distinct()
    org = my_org(u)
    amb_qs = Ambulance.objects.select_related("hospital", "account").filter(
        latitude__isnull=False, longitude__isnull=False
    )
    if u.role == "hospital" and org:
        amb_qs = amb_qs.filter(hospital=org)
    elif u.role == "police":
        amb_qs = amb_qs.filter(alert__accident__in=accs).distinct()
    elif u.role == "ambulance":
        amb = _my_ambulance(u)
        amb_qs = amb_qs.filter(pk=amb.pk) if amb else amb_qs.none()
    out = {
        "accidents": [{"id": a.id, "accident_id": a.accident_id, "latitude": a.latitude,
                       "longitude": a.longitude, "severity": a.severity, "status": a.status,
                       "status_label": a.get_status_display(), "location": a.location} for a in accs],
        "hospitals": [org_json(h, "hospital") for h in _hospitals().filter(is_active=True)],
        "police": [org_json(p, "police") for p in PoliceStation.objects.filter(is_active=True)],
        "cameras": [camera_json(c) for c in Camera.objects.filter(is_active=True)] if u.role == "admin" else [],
        "ambulances": [_amb_json(a) for a in amb_qs],
        "me": {"kind": u.role, "id": org.id} if org else None,
    }
    return Response(out)


# ---------------------------------------------------------------- accidents
def _filtered_accidents(request):
    u = request.user
    qs = scoped(u)
    view = request.query_params.get("view", "all")
    if u.role == "admin":
        if view == "new":
            qs = qs.filter(status="verification_pending")
        elif view == "active":
            qs = qs.filter(status__in=ACTIVE)
        elif view == "history":
            qs = qs.filter(status__in=DONE)
    elif view in ("new", "active", "history") and u.role in ("police", "hospital"):
        org = my_org(u)
        field = "alerts__police_station" if u.role == "police" else "alerts__hospital"
        sts = {"new": ["pending"], "active": ["accepted", "dispatched", "arrived"],
               "history": ["resolved", "rejected"]}[view]
        qs = qs.filter(**{field: org, "alerts__status__in": sts})
        if view == "new":
            qs = qs.exclude(status="closed")
    q = request.query_params.get("q", "").strip()
    if q:
        qs = qs.filter(Q(accident_id__icontains=q) | Q(location__icontains=q) | Q(accident_type__icontains=q))
    sev = request.query_params.get("severity")
    if sev in ("low", "medium", "high"):
        qs = qs.filter(severity=sev)
    return qs.distinct()


@api_view(["GET"])
def accidents(request):
    u = request.user
    return Response([accident_json(a, u) for a in _filtered_accidents(request)[:200]])


def _csv_cell(val):
    s = str(val or "")
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


@api_view(["GET"])
def accidents_export(request):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Accident ID", "Detected At", "Type", "Severity", "Confidence %", "Status",
                "Location", "Latitude", "Longitude", "Camera", "Vehicles", "People Count"])
    for a in _filtered_accidents(request)[:1000]:
        w.writerow([
            _csv_cell(a.accident_id),
            timezone.localtime(a.detected_at).strftime("%Y-%m-%d %H:%M:%S"),
            _csv_cell(a.accident_type),
            _csv_cell(a.severity),
            round(a.confidence * 100),
            _csv_cell(a.get_status_display()),
            _csv_cell(a.location),
            a.latitude,
            a.longitude,
            _csv_cell(a.camera.camera_id if a.camera else ""),
            _csv_cell(a.vehicles),
            a.people_count,
        ])
    resp = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="resqvision-accidents.csv"'
    return resp


@api_view(["GET"])
def accident_detail(request, pk):
    a = get_object_or_404(scoped(request.user).distinct(), pk=pk)
    return Response(accident_json(a, request.user, True))


def _can_view_accident(user, pk):
    if user.role == "admin":
        return True
    if user.role == "ambulance":
        amb = _my_ambulance(user)
        return bool(amb and Alert.objects.filter(accident_id=pk, ambulance=amb).exists())
    org = my_org(user)
    if not org:
        return False
    field = "police_station" if user.role == "police" else "hospital"
    return Alert.objects.filter(accident_id=pk, **{field: org}).exists()


@require_GET
def evidence(request, pk, kind):
    """Snapshot / video of an accident, only for signed-in users who may see that accident.

    Evidence can show victims and number plates, so it is never served as a public static file.
    """
    if not request.user.is_authenticated:
        return HttpResponse(status=403)
    if kind not in ("snapshot", "video") or not _can_view_accident(request.user, pk):
        return HttpResponse(status=404)
    a = get_object_or_404(Accident, pk=pk)
    f = a.snapshot if kind == "snapshot" else a.video
    if not f:
        return HttpResponse(status=404)
    try:
        handle = f.open("rb")
    except (FileNotFoundError, ValueError):
        return HttpResponse(status=404)
    resp = FileResponse(handle, content_type=mimetypes.guess_type(f.name)[0] or "application/octet-stream")
    resp["Cache-Control"] = "private, max-age=3600"
    return resp


@api_view(["POST"])
@admin_only
def accident_confirm(request, pk):
    a = get_object_or_404(Accident, pk=pk)
    if a.status not in ("verification_pending", "detected"):
        return err("This accident is already confirmed.")
    services.confirm_accident(a, actor=request.user.get_full_name() or request.user.username)
    return Response(detail(pk, request.user))


@api_view(["POST"])
@admin_only
def accident_close(request, pk):
    a = get_object_or_404(Accident, pk=pk)
    if a.status == "closed":
        return err("This incident is already closed.")
    reason = (request.data.get("reason") or "").strip()
    actor = request.user.get_full_name() or request.user.username
    open_alerts = list(a.alerts.exclude(status__in=["resolved", "rejected"]))
    a.status = "closed"
    a.save(update_fields=["status"])
    for al in open_alerts:
        al.status = "resolved"
        al.save()
        if al.ambulance_id:
            Ambulance.objects.filter(pk=al.ambulance_id).update(status="available")
        if al.org:
            services.notify(al.org.account, f"{a.accident_id} closed", reason or "Closed by admin", a)
    services.add_event(a, "Incident closed" + (f": {reason}" if reason else ""), actor)
    return Response(detail(pk, request.user))


@api_view(["POST"])
def alert_respond(request, pk):
    # One transaction per response: the alert row is locked so two responders (or a double click)
    # cannot both move the same alert, or assign the same ambulance, at the same time.
    with transaction.atomic():
        return _alert_respond(request, pk)


def _alert_respond(request, pk):
    # of=("self",) locks only the alert row; PostgreSQL refuses FOR UPDATE on the nullable joined tables.
    al = get_object_or_404(
        Alert.objects.select_related("accident", "police_station", "hospital", "ambulance")
        .select_for_update(of=("self",)), pk=pk)
    u, org, acc = request.user, al.org, al.accident
    is_ambulance = u.role == "ambulance" and al.ambulance_id and al.ambulance.account_id == u.id
    if not (u.role == "admin" or (org and org.account_id == u.id) or is_ambulance):
        return err("This alert is not assigned to you.", 403)
    if acc.status == "closed":
        return err("This incident is closed.")
    d = request.data
    action, s = d.get("action"), al.status
    if is_ambulance and action not in ("arrive", "resolve"):
        return err("Ambulance accounts can only mark arrival and completion.", 403)
    who = (f"Ambulance {al.ambulance.vehicle_number}" if is_ambulance
           else (org.name if org else "Admin") + (" (via admin)" if u.role == "admin" else ""))
    if action == "accept" and s == "pending":
        al.status = "accepted"
        msg = f"{who} accepted the incident"
        if al.kind == "hospital" and d.get("reserve_bed"):
            if Hospital.objects.filter(pk=al.hospital_id, available_beds__gt=0).update(
                    available_beds=F("available_beds") - 1):
                msg += " (1 bed reserved)"
    elif action == "reject" and s == "pending":
        reason = (d.get("reason") or "").strip()
        if not reason:
            return err("Please give a reason for rejecting.")
        al.status, al.reject_reason = "rejected", reason[:255]
        msg = f"{who} rejected the incident: {reason}"
    elif action == "dispatch" and s == "accepted":
        if al.kind == "police":
            team = (d.get("team_name") or "").strip()
            if not team:
                return err("Enter the response team name.")
            al.team_name = team[:100]
            msg = f"{who} dispatched {team} to the location"
        else:
            avail = Ambulance.objects.filter(hospital=al.hospital, status="available")
            amb = None
            if d.get("ambulance_id"):
                amb = avail.select_for_update().filter(pk=d["ambulance_id"]).first()
                if not amb:
                    return err("That ambulance is not available.")
            elif avail.exists():
                return err("Select an ambulance to assign.")
            if amb:
                amb.status = "dispatched"
                amb.save()
                al.ambulance = amb
            msg = (f"{who} dispatched ambulance {amb.vehicle_number}" if amb
                   else f"{who} dispatched emergency staff")
        al.status = "dispatched"
    elif action == "arrive" and s == "dispatched":
        al.status = "arrived"
        msg = f"{who}: responders arrived at the scene"
    elif action == "resolve" and s in ("dispatched", "arrived"):
        al.status = "resolved"
        msg = f"{who} marked the response as completed"
        if al.ambulance_id:
            Ambulance.objects.filter(pk=al.ambulance_id).update(status="available")
    else:
        return err("That action isn't available for the current status.")
    notes = (d.get("notes") or "").strip()[:1000]
    if notes:
        al.notes = notes
        msg = f"{msg} — {notes[:120]}"
    al.save()
    services.add_event(acc, msg, who)
    if action == "reject":
        services.escalate(acc, al.kind)
    services.sync_status(acc)
    services.notify_admins(f"{acc.accident_id}: {al.kind} update", msg, acc)
    return Response(detail(acc.pk, u))


# ---------------------------------------------------------------- hospitals / police stations
def _coord(raw, label, limit):
    """A finite number within +-limit (rejects 'nan', 'inf' and impossible coordinates)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number.")
    if not math.isfinite(value) or abs(value) > limit:
        raise ValueError(f"{label} must be between -{limit} and {limit}.")
    return value


def _apply_org(o, kind, d):
    for f in ("name", "address", "phone"):
        if f in d:
            setattr(o, f, str(d[f] or "").strip())
    if "latitude" in d:
        o.latitude = _coord(d["latitude"], "Latitude", 90)
    if "longitude" in d:
        o.longitude = _coord(d["longitude"], "Longitude", 180)
    if "is_active" in d:
        o.is_active = bool(d["is_active"])
    if kind == "hospital":
        for f in ("total_beds", "available_beds"):
            if f in d:
                try:
                    setattr(o, f, max(0, int(d[f])))
                except (TypeError, ValueError):
                    raise ValueError("Bed counts must be whole numbers.")
        if ("total_beds" in d or "available_beds" in d) and o.available_beds > o.total_beds:
            raise ValueError("Available beds cannot exceed total beds.")
        if "accepting_emergencies" in d:
            o.accepting_emergencies = bool(d["accepting_emergencies"])
    if "account_username" in d:
        name = (d["account_username"] or "").strip()
        if not name:
            o.account = None
        else:
            user = User.objects.filter(username__iexact=name, role=kind).first()
            if not user:
                raise ValueError(f"No {kind} user named '{name}'.")
            if type(o).objects.filter(account=user).exclude(pk=o.pk).exists():
                raise ValueError("That user is already linked to another organisation.")
            o.account = user


def _sync_account_link(o, kind, old_account_id=None):
    """Keep User.police_station / User.hospital in step with the organisation's login account.

    The organisation's `account` is what grants access; the user's own link is shown in the profile and the
    user form, so it must not point somewhere else.
    """
    field = "police_station" if kind == "police" else "hospital"
    if old_account_id and old_account_id != o.account_id:
        User.objects.filter(pk=old_account_id, **{field: o}).update(**{field: None})
    if o.account_id:
        User.objects.filter(pk=o.account_id).update(**{field: o})


def _org_list(request, Model, kind):
    if request.method == "POST":
        if request.user.role != "admin":
            return err("Admin access required.", 403)
        d = request.data
        if not str(d.get("name", "")).strip():
            return err("Name is required.")
        if d.get("latitude") in (None, "") or d.get("longitude") in (None, ""):
            return err("Latitude and longitude are required.")
        o = Model(latitude=0, longitude=0)
        try:
            _apply_org(o, kind, d)
        except (ValueError, TypeError) as e:
            return err(str(e) or "Invalid value.")
        o.save()
        _sync_account_link(o, kind)
        return Response(org_json(o, kind, admin=True), status=201)
    is_admin = request.user.role == "admin"
    qs = _hospitals() if kind == "hospital" else Model.objects.all()
    qs = qs.select_related("account") if is_admin else qs.filter(is_active=True)
    return Response([org_json(o, kind, admin=is_admin) for o in qs.order_by("name")])


def _org_item(request, pk, Model, kind):
    o = get_object_or_404(Model, pk=pk)
    is_admin = request.user.role == "admin"
    if request.method == "GET":
        return Response(org_json(o, kind, admin=is_admin))
    if not is_admin:
        return err("Admin access required.", 403)
    if request.method == "DELETE":
        # Deleting would cascade away every alert it ever handled (the incident history and the statistics).
        if Alert.objects.filter(**{"police_station" if kind == "police" else "hospital": o}).exists():
            return err(f"{o.name} has incident history and cannot be deleted. Mark it inactive instead.")
        o.delete()
        return Response({"ok": True})
    old_account_id = o.account_id
    try:
        _apply_org(o, kind, request.data)
    except (ValueError, TypeError) as e:
        return err(str(e) or "Invalid value.")
    o.save()
    _sync_account_link(o, kind, old_account_id)
    return Response(org_json(o, kind, admin=True))


@api_view(["GET", "POST"])
def hospitals(request):
    return _org_list(request, Hospital, "hospital")


@api_view(["GET", "PATCH", "DELETE"])
def hospital_item(request, pk):
    return _org_item(request, pk, Hospital, "hospital")


@api_view(["GET", "POST"])
def police_stations(request):
    return _org_list(request, PoliceStation, "police")


@api_view(["GET", "PATCH", "DELETE"])
def police_item(request, pk):
    return _org_item(request, pk, PoliceStation, "police")


@api_view(["GET", "PATCH"])
def hospital_me(request):
    h = my_org(request.user) if request.user.role == "hospital" else None
    if not h:
        return err("No hospital is linked to this account.", 404)
    if request.method == "PATCH":
        d = request.data
        try:
            if "accepting_emergencies" in d:
                h.accepting_emergencies = bool(d["accepting_emergencies"])
            if "total_beds" in d:
                h.total_beds = max(0, int(d["total_beds"]))
            if "available_beds" in d:
                h.available_beds = max(0, int(d["available_beds"]))
        except (TypeError, ValueError):
            return err("Bed counts must be whole numbers.")
        if h.available_beds > h.total_beds:
            return err("Available beds cannot exceed total beds.")
        h.save()
    return Response(org_json(h, "hospital"))


# ---------------------------------------------------------------- ambulances
def _amb_json(a):
    return {"id": a.id, "hospital": a.hospital.name, "vehicle_number": a.vehicle_number,
            "driver_name": a.driver_name, "driver_phone": a.driver_phone, "status": a.status,
            "account": a.account.username if a.account_id else "",
            "latitude": a.latitude, "longitude": a.longitude,
            "location_updated_at": a.location_updated_at.isoformat() if a.location_updated_at else None}


@api_view(["POST"])
def ambulance_location(request):
    """Update live GPS coordinates for the signed-in ambulance unit."""
    if request.user.role != "ambulance":
        return err("Ambulance access required.", 403)
    amb = _my_ambulance(request.user)
    if not amb:
        return err("No ambulance is linked to this account.", 404)
    try:
        amb.latitude = _coord(request.data.get("latitude"), "Latitude", 90)
        amb.longitude = _coord(request.data.get("longitude"), "Longitude", 180)
    except ValueError as e:
        return err(str(e))
    amb.location_updated_at = timezone.now()
    amb.save(update_fields=["latitude", "longitude", "location_updated_at"])
    return Response(_amb_json(amb))


def _resolve_ambulance_account(name, instance=None):
    name = (name or "").strip()
    if not name:
        return None
    user = User.objects.filter(username__iexact=name, role="ambulance").first()
    if not user:
        raise ValueError(f"No ambulance user named '{name}'.")
    qs = Ambulance.objects.filter(account=user)
    if instance is not None:
        qs = qs.exclude(pk=instance.pk)
    if qs.exists():
        raise ValueError("That user is already linked to another ambulance.")
    return user


@api_view(["GET"])
def ambulance_me(request):
    if request.user.role != "ambulance":
        return err("Ambulance access required.", 403)
    amb = Ambulance.objects.select_related("hospital", "account").filter(account=request.user).first()
    if not amb:
        return Response({"ambulance": None, "active": [], "history": []})
    alerts = (Alert.objects.filter(ambulance=amb).select_related("accident__camera")
              .prefetch_related("accident__alerts__police_station", "accident__alerts__hospital",
                                "accident__alerts__ambulance")
              .order_by("-updated_at", "-id"))
    active, history = [], []
    for al in alerts[:50]:
        item = accident_json(al.accident, request.user)
        if al.status in ("accepted", "dispatched", "arrived") and al.accident.status != "closed":
            active.append(item)
        else:
            history.append(item)
    return Response({"ambulance": _amb_json(amb), "active": active, "history": history})


def _hospital_for(request):
    if request.user.role == "hospital":
        return my_org(request.user)
    if request.user.role == "admin":
        hid = request.data.get("hospital") or request.query_params.get("hospital")
        return Hospital.objects.filter(pk=hid).first() if hid else None
    return None


@api_view(["GET", "POST"])
def ambulances(request):
    if request.user.role not in ("hospital", "admin"):
        return err("Not allowed.", 403)
    h = _hospital_for(request)
    if request.method == "POST":
        if not h:
            return err("No hospital is linked to this account.")
        vehicle = (request.data.get("vehicle_number") or "").strip()
        if not vehicle:
            return err("Vehicle number is required.")
        try:
            acct = _resolve_ambulance_account(request.data.get("account_username")) if "account_username" in request.data else None
        except ValueError as e:
            return err(str(e))
        a = Ambulance.objects.create(hospital=h, vehicle_number=vehicle[:30],
                                     driver_name=str(request.data.get("driver_name") or "")[:100],
                                     driver_phone=str(request.data.get("driver_phone") or "")[:20],
                                     account=acct)
        return Response(_amb_json(a), status=201)
    qs = Ambulance.objects.select_related("hospital", "account")
    qs = qs.filter(hospital=h) if h else (qs if request.user.role == "admin" else qs.none())
    return Response([_amb_json(a) for a in qs.order_by("vehicle_number")])


@api_view(["PATCH", "DELETE"])
def ambulance_item(request, pk):
    a = get_object_or_404(Ambulance.objects.select_related("hospital", "account"), pk=pk)
    if not (request.user.role == "admin" or a.hospital.account_id == request.user.id):
        return err("Not allowed.", 403)
    if request.method == "DELETE":
        if a.status == "dispatched":
            return err("This ambulance is on a mission and cannot be deleted.")
        a.delete()
        return Response({"ok": True})
    d = request.data
    if "account_username" in d:
        try:
            a.account = _resolve_ambulance_account(d.get("account_username"), instance=a)
        except ValueError as e:
            return err(str(e))
    if d.get("status") in ("available", "dispatched", "maintenance"):
        a.status = d["status"]
    for f, n in (("vehicle_number", 30), ("driver_name", 100), ("driver_phone", 20)):
        if f in d:
            setattr(a, f, str(d[f])[:n])
    a.save()
    return Response(_amb_json(a))


# ---------------------------------------------------------------- cameras
def _apply_camera(c, d):
    for f in ("camera_id", "name", "road_name", "stream_url"):
        if f in d:
            setattr(c, f, str(d[f] or "").strip())
    if "latitude" in d:
        c.latitude = _coord(d["latitude"], "Latitude", 90)
    if "longitude" in d:
        c.longitude = _coord(d["longitude"], "Longitude", 180)
    if "is_active" in d:
        c.is_active = bool(d["is_active"])


@api_view(["GET", "POST"])
@admin_only
def cameras(request):
    if request.method == "POST":
        d = request.data
        if not str(d.get("camera_id", "")).strip() or not str(d.get("name", "")).strip():
            return err("Camera ID and name are required.")
        if Camera.objects.filter(camera_id=str(d["camera_id"]).strip()).exists():
            return err("A camera with that ID already exists.")
        c = Camera(latitude=0, longitude=0)
        try:
            _apply_camera(c, d)
        except (ValueError, TypeError) as e:
            return err(str(e) or "Latitude and longitude must be numbers.")
        c.save()
        return Response(camera_json(c), status=201)
    return Response([camera_json(c) for c in Camera.objects.all().order_by("camera_id")])


@api_view(["PATCH", "DELETE"])
@admin_only
def camera_item(request, pk):
    c = get_object_or_404(Camera, pk=pk)
    if request.method == "DELETE":
        c.delete()
        return Response({"ok": True})
    try:
        _apply_camera(c, request.data)
    except (ValueError, TypeError) as e:
        return err(str(e) or "Latitude and longitude must be numbers.")
    c.save()
    return Response(camera_json(c))


# Account management lives in accounts.views.UserAdminViewSet (routed at /api/users/).


# ---------------------------------------------------------------- notifications
def _notif_json(n):
    return {"id": n.id, "title": n.title, "message": n.message, "accident_id": n.accident_id,
            "is_read": n.is_read, "created_at": n.created_at.isoformat()}


@api_view(["GET"])
def notifications(request):
    # Every signed-in screen polls this endpoint, so use it as the heartbeat that re-routes alerts nobody
    # answered in time (also available as `manage.py escalate_stale_alerts` for a scheduler).
    if cache.add("stale-alert-sweep", 1, 20):
        try:
            services.escalate_stale_alerts()
        except Exception:  # never let the sweep break a notification poll
            log.exception("Escalation of unanswered alerts failed")
    qs = Notification.objects.filter(user=request.user)
    return Response({"items": [_notif_json(n) for n in qs[:100]], "unread": qs.filter(is_read=False).count()})


@api_view(["POST"])
def notifications_read(request, pk=None):
    qs = Notification.objects.filter(user=request.user)
    if pk:
        qs = qs.filter(pk=pk)
    qs.update(is_read=True)
    return Response({"ok": True})


# ---------------------------------------------------------------- analytics & settings (admin)
@api_view(["GET"])
@admin_only
def analytics(request):
    qs = Accident.objects.all()
    daily = daily_counts(qs, 14)
    hours = [0] * 24
    for r in qs.annotate(h=ExtractHour("detected_at")).values("h").annotate(n=Count("id")).order_by():
        hours[r["h"]] = r["n"]
    alerts = Alert.objects.all()
    total_alerts = alerts.count()
    responded = alerts.exclude(status__in=["pending", "rejected"]).count()
    return Response({
        "daily": daily,
        "hours": hours,
        "severity": {r["severity"]: r["n"] for r in qs.values("severity").annotate(n=Count("id"))},
        "types": list(qs.exclude(accident_type="").values("accident_type").annotate(n=Count("id")).order_by("-n")),
        "status": {r["status"]: r["n"] for r in qs.values("status").annotate(n=Count("id"))},
        "alerts": {"total": total_alerts, "responded": responded,
                   "rejected": alerts.filter(status="rejected").count(),
                   "acceptance_rate": round(responded * 100 / total_alerts) if total_alerts else 0},
        "ai": {"detections": qs.count(),
               "avg_confidence": round((qs.aggregate(a=Avg("confidence"))["a"] or 0) * 100, 1),
               # Counted from the timeline so a manual confirmation is not mistaken for an automatic one.
               "auto_verified": TimelineEvent.objects.filter(message="Accident verified automatically").count(),
               "manually_confirmed": TimelineEvent.objects.filter(message="Accident confirmed manually").count(),
               "false_alarms": false_alarm_count(),
               "pending_verification": qs.filter(status="verification_pending").count(),
               "simulated": qs.filter(is_simulated=True).count(),
               "cameras": Camera.objects.filter(is_active=True).count()},
    })


@api_view(["GET", "PATCH"])
@admin_only
def system_settings(request):
    s = SystemSetting.get()
    if request.method == "PATCH":
        d = request.data
        try:
            if "notify_radius_km" in d:
                s.notify_radius_km = max(1.0, float(d["notify_radius_km"]))
            if "max_police" in d:
                s.max_police = max(1, int(d["max_police"]))
            if "max_hospitals" in d:
                s.max_hospitals = max(1, int(d["max_hospitals"]))
            if "min_confidence" in d:
                c = float(d["min_confidence"])
                s.min_confidence = c / 100 if c > 1 else c
            if "auto_alert" in d:
                s.auto_alert = bool(d["auto_alert"])
        except (TypeError, ValueError):
            return err("Please enter valid numbers.")
        if not 0 <= s.min_confidence <= 1:
            return err("Confidence threshold must be between 0 and 100%.")
        s.save()
    return Response({"notify_radius_km": s.notify_radius_km, "max_police": s.max_police,
                     "max_hospitals": s.max_hospitals, "min_confidence": round(s.min_confidence * 100),
                     "auto_alert": s.auto_alert})


@api_view(["POST"])
@admin_only
def simulate(request):
    cam = Camera.objects.filter(pk=request.data.get("camera_id")).first() if request.data.get("camera_id") else None
    try:
        a = services.simulate_accident(camera=cam, low_confidence=bool(request.data.get("low_confidence")))
    except ValueError as e:
        return err(str(e))
    return Response(detail(a.pk, request.user), status=201)


# ---------------------------------------------------------------- AI service ingest
SNAPSHOT_TYPES = ("image/jpeg", "image/png", "image/webp")
VIDEO_TYPES = ("video/mp4", "video/webm", "video/quicktime")


def check_upload(f, kind):
    """Return an error message for an unacceptable evidence upload, or None when it is fine."""
    if f is None:
        return None
    limit = settings.MAX_SNAPSHOT_BYTES if kind == "snapshot" else settings.MAX_VIDEO_BYTES
    if f.size > limit:
        return f"The {kind} is too large (maximum {max(1, limit // (1024 * 1024))} MB)."
    ctype = (getattr(f, "content_type", "") or "").lower()
    if ctype not in (SNAPSHOT_TYPES if kind == "snapshot" else VIDEO_TYPES):
        return f"Unsupported {kind} file type."
    try:
        if kind == "snapshot":
            from PIL import Image
            Image.open(f).verify()
        else:
            head = f.read(12)
            if not (head[4:8] == b"ftyp" or head[:4] == b"\x1a\x45\xdf\xa3"):
                return "The video is not a valid MP4 or WebM file."
    except Exception:
        return f"The {kind} is not a valid file."
    finally:
        f.seek(0)
    return None


def _valid_api_key(request):
    provided = request.headers.get("X-API-Key", "")
    expected = settings.AI_SERVICE_API_KEY
    return bool(expected and hmac.compare_digest(provided.encode(), expected.encode()))


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def camera_heartbeat(request):
    """Heartbeat ping from the Python AI service so admins can see which cameras are online."""
    if not _valid_api_key(request):
        return err("Invalid API key.", 401)
    cid = str(request.data.get("camera_id") or "").strip()
    if not cid:
        return err("camera_id is required.")
    cam = Camera.objects.filter(camera_id=cid).first()
    if not cam:
        return err("Unknown camera_id.", 404)
    cam.last_seen = timezone.now()
    cam.save(update_fields=["last_seen"])
    return Response({"ok": True, "camera_id": cam.camera_id, "last_seen": cam.last_seen.isoformat()})


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def public_report(request):
    """Public SOS / eyewitness accident report; always requires admin verification before alerting."""
    ip = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip() or request.META.get("REMOTE_ADDR", "")
    rkey = f"sos-rate:{ip}"
    cache.add(rkey, 0, 60)
    try:
        if cache.incr(rkey) > 5:
            return err("Too many reports. Please wait a minute before trying again.", 429)
    except ValueError:
        cache.set(rkey, 1, 60)
    d = request.data
    try:
        lat = _coord(d.get("latitude"), "Latitude", 90)
        lng = _coord(d.get("longitude"), "Longitude", 180)
        people = max(0, int(d.get("people_count") or 0))
    except (TypeError, ValueError) as e:
        return err(str(e) or "Valid coordinates and people count are required.")
    snapshot = request.FILES.get("snapshot")
    problem = check_upload(snapshot, "snapshot")
    if problem:
        return err(problem)
    sev = d.get("severity") if d.get("severity") in ("low", "medium", "high") else "medium"
    reporter = (str(d.get("reporter_name") or "").strip() or "Citizen")[:80]
    phone = str(d.get("reporter_phone") or "").strip()[:20]
    desc = str(d.get("description") or "").strip()[:200]
    a = Accident.objects.create(
        latitude=lat, longitude=lng,
        location=str(d.get("location") or "")[:255],
        accident_type=str(d.get("accident_type") or "Public SOS report")[:60],
        confidence=0.5, severity=sev,
        vehicles=str(d.get("vehicles") or "")[:200],
        people_count=people, snapshot=snapshot, status="verification_pending",
    )
    msg = f"Public SOS report submitted by {reporter}" + (f" ({phone})" if phone else "") + (f": {desc}" if desc else "")
    services.add_event(a, msg, reporter)
    services.notify_admins(f"Verify SOS {a.accident_id}",
                           f"{a.location or 'Reported location'} · awaiting admin verification.", a)
    return Response({"accident_id": a.accident_id, "status": a.status}, status=201)


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def ingest(request):
    """Verified accident events from the Python AI service (multipart or JSON, X-API-Key header)."""
    if not _valid_api_key(request):
        return err("Invalid API key.", 401)
    d = request.data
    cam = Camera.objects.filter(camera_id=d.get("camera_id")).first()
    try:
        lat = float(d.get("latitude") or (cam.latitude if cam else "x"))
        lng = float(d.get("longitude") or (cam.longitude if cam else "x"))
        conf = float(d.get("confidence", 0))
        people = max(0, int(d.get("people_count") or 0))
        if not all(math.isfinite(v) for v in (lat, lng, conf)) or not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValueError("out of range")
    except (TypeError, ValueError):
        return err("Unknown camera_id and no valid latitude/longitude; confidence must be a number.")
    conf = min(max(conf / 100 if conf > 1 else conf, 0.0), 1.0)
    try:
        when = parse_datetime(str(d.get("detected_at") or "")) or timezone.now()
    except ValueError:
        when = timezone.now()
    if timezone.is_naive(when):
        when = timezone.make_aware(when)
    snapshot, video = request.FILES.get("snapshot"), request.FILES.get("video")
    problem = check_upload(snapshot, "snapshot") or check_upload(video, "video")
    if problem:
        return err(problem)
    if cam:  # suppress duplicate reports of the same crash from one camera
        dup = Accident.objects.filter(camera=cam, detected_at__gte=when - timedelta(minutes=2)).exclude(
            status="closed").first()
        if dup:
            return Response({"duplicate": True, "accident_id": dup.accident_id})
    sev = d.get("severity") if d.get("severity") in ("low", "medium", "high") else "medium"
    a = Accident.objects.create(
        camera=cam, latitude=lat, longitude=lng, detected_at=when, confidence=conf, severity=sev,
        location=str(d.get("location") or (cam.road_name or cam.name if cam else ""))[:255],
        accident_type=str(d.get("accident_type") or "")[:60], vehicles=str(d.get("vehicles") or "")[:200],
        people_count=people, snapshot=snapshot, video=video)
    services.process_accident(a)
    return Response({"accident_id": a.accident_id, "status": a.status}, status=201)
