"""Tests for camera heartbeat, ambulance responder flow, CSV export, management commands, and AI detector."""
import io
from datetime import timedelta

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from ai_service.detector import AccidentDetector, DetectorConfig

from .models import Accident, Alert, Ambulance, Camera, Hospital, PoliceStation, SystemSetting


class FeatureWorkflowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_superuser("feat-admin", "f-admin@example.com", "AdminPass9!")
        self.hospital = Hospital.objects.create(name="Feat Hospital", latitude=28.61, longitude=77.21,
                                                total_beds=20, available_beds=10, accepting_emergencies=True)
        self.hosp_user = User.objects.create_user("feat-hosp", password="HospPass9!", role=User.Role.HOSPITAL,
                                                  hospital=self.hospital, is_approved=True)
        self.amb_user = User.objects.create_user("feat-amb", password="AmbPass9!", role=User.Role.AMBULANCE,
                                                 first_name="Ravi Driver", is_approved=True)
        self.other_amb_user = User.objects.create_user("feat-amb-2", password="AmbPass9!", role=User.Role.AMBULANCE,
                                                       is_approved=True)
        self.ambulance = Ambulance.objects.create(hospital=self.hospital, vehicle_number="DL-01-AMB-99",
                                                  driver_name="Ravi", account=self.amb_user)
        self.camera = Camera.objects.create(camera_id="CAM-FEAT", name="Feat Cam", latitude=28.61, longitude=77.21)
        SystemSetting.get()

    def test_camera_heartbeat_requires_api_key_and_marks_camera_online(self):
        bad = self.client.post("/api/cameras/heartbeat/", {"camera_id": "CAM-FEAT"}, format="json")
        self.assertEqual(bad.status_code, 401)

        ok = self.client.post("/api/cameras/heartbeat/", {"camera_id": "CAM-FEAT"}, format="json",
                              HTTP_X_API_KEY=settings.AI_SERVICE_API_KEY)
        self.assertEqual(ok.status_code, 200)
        self.camera.refresh_from_db()
        self.assertTrue(self.camera.is_online)

        self.camera.last_seen = timezone.now() - timedelta(minutes=5)
        self.camera.save(update_fields=["last_seen"])
        self.assertFalse(self.camera.is_online)

    def test_ambulance_user_sees_assigned_mission_and_can_arrive_and_resolve(self):
        acc = Accident.objects.create(camera=self.camera, latitude=28.61, longitude=77.21,
                                      location="Ring Road", confidence=0.9, status="team_dispatched")
        al = Alert.objects.create(accident=acc, kind="hospital", hospital=self.hospital,
                                  status="dispatched", ambulance=self.ambulance)
        other_acc = Accident.objects.create(latitude=28.62, longitude=77.22, location="Other", status="alert_sent")
        Alert.objects.create(accident=other_acc, kind="hospital", hospital=self.hospital, status="pending")

        self.client.force_authenticate(self.amb_user)
        me = self.client.get("/api/ambulance/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["ambulance"]["vehicle_number"], "DL-01-AMB-99")
        self.assertEqual(len(me.data["active"]), 1)
        self.assertEqual(me.data["active"][0]["id"], acc.pk)

        # Scoping: cannot see accidents not assigned to this ambulance.
        self.assertEqual(self.client.get(f"/api/accidents/{other_acc.pk}/").status_code, 404)

        # Cannot reject/accept; can arrive and resolve with field notes.
        self.assertEqual(
            self.client.post(f"/api/alerts/{al.pk}/respond/", {"action": "reject", "reason": "no"}, format="json").status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/alerts/{al.pk}/respond/", {"action": "arrive", "notes": "On scene"}, format="json").status_code, 200
        )
        self.assertEqual(
            self.client.post(f"/api/alerts/{al.pk}/respond/", {"action": "resolve", "notes": "Patient transferred"}, format="json").status_code, 200
        )
        al.refresh_from_db()
        self.ambulance.refresh_from_db()
        self.assertEqual(al.status, "resolved")
        self.assertEqual(al.notes, "Patient transferred")
        self.assertEqual(self.ambulance.status, "available")

    def test_ambulance_gps_location_shows_on_map(self):
        self.client.force_authenticate(self.amb_user)
        res = self.client.post("/api/ambulance/location/", {"latitude": 28.615, "longitude": 77.215}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["latitude"], 28.615)
        self.client.force_authenticate(self.admin)
        m = self.client.get("/api/map/")
        self.assertEqual(m.status_code, 200)
        self.assertEqual(len(m.data["ambulances"]), 1)
        self.assertEqual(m.data["ambulances"][0]["vehicle_number"], "DL-01-AMB-99")

    def test_hospital_can_reserve_bed_on_accept(self):
        acc = Accident.objects.create(latitude=28.61, longitude=77.21, location="Bed Road", status="alert_sent")
        al = Alert.objects.create(accident=acc, kind="hospital", hospital=self.hospital, status="pending")
        self.client.force_authenticate(self.hosp_user)
        res = self.client.post(f"/api/alerts/{al.pk}/respond/", {"action": "accept", "reserve_bed": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.hospital.refresh_from_db()
        self.assertEqual(self.hospital.available_beds, 9)

    def test_public_sos_report_creates_verification_pending_incident(self):
        res = self.client.post("/api/report/", {
            "location": "Main Highway KM 4",
            "latitude": 28.625,
            "longitude": 77.225,
            "severity": "high",
            "people_count": 2,
            "reporter_name": "Witness A",
            "description": "Two cars collided",
        }, format="json")
        self.assertEqual(res.status_code, 201)
        acc = Accident.objects.get(accident_id=res.data["accident_id"])
        self.assertEqual(acc.status, "verification_pending")
        self.assertEqual(acc.severity, "high")
        self.assertTrue(acc.timeline.filter(actor="Witness A").exists())

    def test_hospital_can_link_ambulance_account_and_rejects_duplicate_link(self):
        self.client.force_authenticate(self.hosp_user)
        res = self.client.post("/api/ambulances/", {
            "vehicle_number": "DL-01-AMB-100",
            "account_username": "feat-amb",
        }, format="json")
        self.assertEqual(res.status_code, 400)

        ok = self.client.post("/api/ambulances/", {
            "vehicle_number": "DL-01-AMB-100",
            "account_username": "feat-amb-2",
        }, format="json")
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.data["account"], "feat-amb-2")

    def test_accidents_csv_export_scopes_and_neutralizes_formulas(self):
        Accident.objects.create(latitude=28.61, longitude=77.21, location="=CMD()",
                                accident_type="Car collision", confidence=0.92, status="confirmed")
        self.client.force_authenticate(self.admin)
        resp = self.client.get("/api/accidents/export/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        body = resp.content.decode("utf-8")
        self.assertIn("'=CMD()", body)

    def test_ingest_rejects_corrupt_snapshot_upload(self):
        bad_img = SimpleUploadedFile("bad.png", b"not-an-image", content_type="image/png")
        resp = self.client.post("/api/ingest/", {
            "camera_id": "CAM-FEAT",
            "confidence": "0.9",
            "snapshot": bad_img,
        }, format="multipart", HTTP_X_API_KEY=settings.AI_SERVICE_API_KEY)
        self.assertEqual(resp.status_code, 400)

    def test_management_commands_simulate_and_escalate_stale(self):
        PoliceStation.objects.create(name="Cmd Police 1", latitude=28.61, longitude=77.21)
        PoliceStation.objects.create(name="Cmd Police 2", latitude=28.62, longitude=77.22)
        out = io.StringIO()
        call_command("simulate_accident", "--camera", "CAM-FEAT", stdout=out)
        self.assertIn("RV-", out.getvalue())

        # Age pending alerts beyond timeout and verify escalate_stale_alerts re-routes them.
        Alert.objects.update(created_at=timezone.now() - timedelta(minutes=10))
        out2 = io.StringIO()
        call_command("escalate_stale_alerts", stdout=out2)
        self.assertIn("re-routed", out2.getvalue())


class DetectorLogicTests(TestCase):
    def test_moving_vehicle_collision_is_detected_and_stationary_is_ignored(self):
        det = AccidentDetector(DetectorConfig(fps=10.0))
        events = []
        # Two cars approaching and colliding, then stopping.
        for step in range(25):
            if step < 12:
                x1 = 100 + step * 15
                x2 = 340 - step * 5
            else:
                # Overlapping and stopped
                x1, x2 = 265, 285
            events += det.update([
                {"id": 1, "name": "car", "box": (x1, 100, x1 + 60, 140)},
                {"id": 2, "name": "car", "box": (x2, 100, x2 + 60, 140)},
            ])
        self.assertTrue(any(e.accident_type == "car_collision" for e in events))

        # Two stationary touching cars must not trigger an accident.
        det_static = AccidentDetector(DetectorConfig(fps=10.0))
        static_events = []
        for _ in range(20):
            static_events += det_static.update([
                {"id": 1, "name": "car", "box": (100, 100, 160, 140)},
                {"id": 2, "name": "car", "box": (140, 100, 200, 140)},
            ])
        self.assertEqual(static_events, [])

    def test_traffic_jam_suppresses_detection(self):
        det = AccidentDetector(DetectorConfig(fps=10.0, jam_vehicles=8))
        slow = [{"id": i, "name": "car", "box": (i * 70, 100, i * 70 + 50, 140)} for i in range(8)]
        for _ in range(5):
            self.assertEqual(det.update(slow), [])
        self.assertTrue(det.jam)
