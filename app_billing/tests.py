"""
Kudos Pro (`app_billing`): wer Pro hat, was gesperrt ist, und dass nur Paddle mit gültiger
Signatur ein Abo eintragen kann.
"""

import hashlib
import hmac
import json
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from app_auth.models import Profile
from app_auth.testing import make_profile
from app_billing.entitlements import has_pro
from app_billing.models import Entitlement, EntitlementSource, EntitlementStatus
from app_maintenance.models import AssemblyStatus, Bike, BikeAssembly, ComponentGroup

SECRET = "pdl_ntfset_test"
WEBHOOK = "/api/billing/paddle/webhook/"
ENFORCED = override_settings(BILLING_ENFORCED=True)


def grant(profile, days=30, **fields):
    return Entitlement.objects.create(
        profile=profile,
        source=EntitlementSource.GRANT,
        expires_at=timezone.now() + timedelta(days=days),
        **fields,
    )


class HasProTests(TestCase):
    def setUp(self):
        self.profile = make_profile()

    def test_everyone_has_pro_until_billing_is_enforced(self):
        self.assertTrue(has_pro(self.profile))

    @ENFORCED
    def test_valid_expired_and_canceled(self):
        self.assertFalse(has_pro(self.profile))

        expired = grant(self.profile, days=-1)
        self.assertFalse(has_pro(self.profile))

        expired.status = EntitlementStatus.CANCELED
        expired.expires_at = timezone.now() + timedelta(days=3)
        expired.save()
        self.assertTrue(has_pro(self.profile), "gekündigt läuft bis Periodenende")

        expired.status = EntitlementStatus.PAUSED
        expired.save()
        self.assertFalse(has_pro(self.profile))


@ENFORCED
class GatedEndpointTests(APITestCase):
    def setUp(self):
        self.profile = make_profile()
        self.client.force_authenticate(self.profile.user)
        self.bike = Bike.objects.create(athlete=self.profile, name="Rad")

    def test_pro_endpoints_answer_pro_required(self):
        for url in (
            "/api/activities/aero-history/",
            f"/api/maintenance/bikes/{self.bike.pk}/next-ride/",
            f"/api/maintenance/bikes/{self.bike.pk}/stats/",
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403, url)
            self.assertEqual(response.data["code"], "pro_required", url)

    def test_with_pro_they_open(self):
        grant(self.profile)
        response = self.client.get(f"/api/maintenance/bikes/{self.bike.pk}/next-ride/")
        self.assertEqual(response.status_code, 200)

    def test_free_parts_stay_free(self):
        self.assertEqual(self.client.get("/api/maintenance/bikes/").status_code, 200)
        self.assertEqual(
            self.client.get(
                f"/api/maintenance/bikes/{self.bike.pk}/history/"
            ).status_code,
            200,
        )

    def test_second_wheelset_is_pro_the_first_is_not(self):
        group = ComponentGroup.objects.filter(kind="assembly").first()
        url = f"/api/maintenance/bikes/{self.bike.pk}/assemblies/"
        payload = {"group_id": group.pk, "parts": [], "intervals": []}

        first = self.client.post(url, payload, format="json")
        self.assertNotEqual(first.data.get("code"), "pro_required", first.data)
        BikeAssembly.objects.get_or_create(
            bike=self.bike, group=group, defaults={"status": AssemblyStatus.ACTIVE}
        )

        second = self.client.post(url, payload, format="json")
        self.assertEqual(second.status_code, 403)
        self.assertEqual(second.data["code"], "pro_required")

    def test_me_reports_pro(self):
        self.assertFalse(self.client.get("/api/strava/me/").data["pro"])
        grant(self.profile)
        self.assertTrue(self.client.get("/api/strava/me/").data["pro"])


def _signed(body: dict, secret=SECRET, ts=None):
    raw = json.dumps(body).encode()
    ts = str(int(ts or time.time()))
    h1 = hmac.new(secret.encode(), f"{ts}:".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"ts={ts};h1={h1}"


def _event(profile_id, event_type="subscription.created", occurred=None, **data):
    now = timezone.now()
    return {
        "event_type": event_type,
        "occurred_at": (occurred or now).isoformat(),
        "data": {
            "id": "sub_01",
            "status": "active",
            "custom_data": {"profile_id": str(profile_id)},
            "items": [
                {"price": {"id": "pri_y", "billing_cycle": {"interval": "year"}}}
            ],
            "current_billing_period": {
                "starts_at": now.isoformat(),
                "ends_at": (now + timedelta(days=365)).isoformat(),
            },
            "scheduled_change": None,
            "management_urls": {
                "cancel": "https://sandbox.paddle.test/cancel",
                "update_payment_method": "https://sandbox.paddle.test/pay",
            },
            **data,
        },
    }


@override_settings(PADDLE_WEBHOOK_SECRET=SECRET, BILLING_ENFORCED=True)
class PaddleWebhookTests(APITestCase):
    def setUp(self):
        self.profile = make_profile()

    def post(self, body, **kwargs):
        raw, header = _signed(body, **kwargs)
        return self.client.generic(
            "POST",
            WEBHOOK,
            raw,
            content_type="application/json",
            HTTP_PADDLE_SIGNATURE=header,
        )

    def test_signed_event_grants_pro(self):
        response = self.post(_event(self.profile.pk))

        self.assertEqual(response.status_code, 200)
        entitlement = Entitlement.objects.get(external_id="sub_01")
        self.assertEqual(entitlement.plan, "yearly")
        self.assertEqual(entitlement.cancel_url, "https://sandbox.paddle.test/cancel")
        self.assertTrue(has_pro(self.profile))

    def test_bad_or_old_signature_is_rejected(self):
        self.assertEqual(
            self.post(_event(self.profile.pk), secret="falsch").status_code, 401
        )
        self.assertEqual(
            self.post(_event(self.profile.pk), ts=time.time() - 3600).status_code, 401
        )
        self.assertFalse(Entitlement.objects.exists())

    def test_scheduled_cancel_runs_until_the_period_ends(self):
        self.post(_event(self.profile.pk))
        end = timezone.now() + timedelta(days=20)
        self.post(
            _event(
                self.profile.pk,
                "subscription.updated",
                scheduled_change={"action": "cancel", "effective_at": end.isoformat()},
            )
        )

        entitlement = Entitlement.objects.get(external_id="sub_01")
        self.assertAlmostEqual(
            entitlement.expires_at.timestamp(), end.timestamp(), delta=1
        )
        self.assertTrue(has_pro(self.profile))

    def test_canceled_ends_pro_and_older_events_do_not_revive_it(self):
        start = timezone.now()
        self.post(_event(self.profile.pk, occurred=start))
        self.post(
            _event(
                self.profile.pk,
                "subscription.canceled",
                occurred=start + timedelta(minutes=5),
                status="canceled",
                canceled_at=(start - timedelta(seconds=1)).isoformat(),
                current_billing_period=None,
            )
        )
        self.assertFalse(has_pro(self.profile))

        self.post(_event(self.profile.pk, "subscription.updated", occurred=start))
        self.assertFalse(has_pro(self.profile))

    def test_unknown_profile_and_other_events_are_acknowledged(self):
        self.assertEqual(self.post(_event(999999)).status_code, 200)
        self.assertEqual(
            self.post({"event_type": "transaction.completed", "data": {}}).status_code,
            200,
        )
        self.assertFalse(Entitlement.objects.exists())


class BillingStatusTests(APITestCase):
    @override_settings(
        PADDLE_CLIENT_TOKEN="test_tok",
        PADDLE_PRICE_MONTHLY="pri_m",
        PADDLE_PRICE_YEARLY="pri_y",
    )
    def test_status_carries_checkout_config(self):
        profile = make_profile()
        grant(profile, plan="grant")
        self.client.force_authenticate(profile.user)

        data = self.client.get("/api/billing/status/").data

        self.assertTrue(data["pro"])
        self.assertFalse(data["enforced"])
        self.assertEqual(data["entitlement"]["source"], "grant")
        self.assertTrue(data["checkout"]["available"])
        self.assertEqual(data["profile_id"], profile.pk)

    def test_requires_login(self):
        self.assertIn(self.client.get("/api/billing/status/").status_code, (401, 403))


@override_settings(PADDLE_API_KEY="key")
class AccountDeletionCancelsSubscriptionTests(APITestCase):
    def setUp(self):
        self.profile = make_profile()
        Entitlement.objects.create(
            profile=self.profile,
            source=EntitlementSource.WEB,
            external_id="sub_77",
            expires_at=timezone.now() + timedelta(days=30),
        )
        self.client.force_authenticate(self.profile.user)

    @patch("app_billing.paddle.requests.post")
    def test_subscription_is_canceled_before_the_account_goes(self, post):
        post.return_value = MagicMock(raise_for_status=MagicMock())
        response = self.client.delete("/api/strava/me/?confirm=true")

        self.assertEqual(response.status_code, 204)
        self.assertIn("/subscriptions/sub_77/cancel", post.call_args.args[0])
        self.assertFalse(Profile.objects.filter(pk=self.profile.pk).exists())

    @patch("app_billing.paddle.requests.post", side_effect=requests.ConnectionError())
    def test_account_stays_when_canceling_fails(self, _):
        response = self.client.delete("/api/strava/me/?confirm=true")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["code"], "subscription_cancel_failed")
        self.assertTrue(Profile.objects.filter(pk=self.profile.pk).exists())


class GrantProCommandTests(TestCase):
    def test_existing_profiles_get_a_year_once(self):
        profiles = [make_profile(), make_profile()]

        call_command("grant_pro", "--existing", stdout=StringIO())
        call_command("grant_pro", "--existing", stdout=StringIO())

        for profile in profiles:
            entitlement = Entitlement.objects.get(profile=profile)
            self.assertEqual(entitlement.source, "grant")
            days = (entitlement.expires_at - timezone.now()).days
            self.assertIn(days, (364, 365))

    def test_single_profile_and_dry_run(self):
        chosen, other = make_profile(), make_profile()

        call_command("grant_pro", "--existing", "--dry-run", stdout=StringIO())
        self.assertFalse(Entitlement.objects.exists())

        call_command(
            "grant_pro", "--profile", str(chosen.pk), "--days", "30", stdout=StringIO()
        )
        self.assertTrue(Entitlement.objects.filter(profile=chosen).exists())
        self.assertFalse(Entitlement.objects.filter(profile=other).exists())


@ENFORCED
class PredictionMailIsProTests(TestCase):
    @patch("app_maintenance.api.services.get_predicted_unsafe_bikes", return_value=[])
    def test_only_pro_profiles_are_forecast(self, predict):
        from app_notifications.tasks import check_bike_unsafe_predictions

        free = make_profile(email="frei@example.org")
        pro = make_profile(email="pro@example.org")
        grant(pro)

        check_bike_unsafe_predictions()

        checked = [call.args[0].pk for call in predict.call_args_list]
        self.assertIn(pro.pk, checked)
        self.assertNotIn(free.pk, checked)
