"""
Tests that transcriptions can't be change after their status is COMPLETED and
cannot be seen if any part of the hierarchy is not published at transcription
contribution endpoints.
"""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils.timezone import now

from concordia.models import Asset, TranscriptionStatus

from .utils import CreateTestUsers, create_asset, create_transcription

# Patches TurnstileField.validate so the anonymous-user Turnstile check in
# `validate_anonymous_user` (concordia/views/decorators.py) always passes.
TURNSTILE_PASS = patch(
    "concordia.turnstile.fields.TurnstileField.validate", return_value=True
)


class CompletedTranscriptionReopenTests(CreateTestUsers, TestCase):
    """
    Verify the current transcription hasn't already been reviewed/accepted.
    """

    def _create_asset_with_completed_transcription(self):
        asset = create_asset()
        transcriber = self.create_test_user("transcriber")
        reviewer = self.create_test_user("reviewer")

        # The original, pre-review draft that rollback will expose/restore.
        draft = create_transcription(
            asset=asset,
            user=transcriber,
            text="Pre-review draft text",
        )

        # A later transcription that has been submitted *and reviewed and
        # accepted* -- i.e. "COMPLETED"
        create_transcription(
            asset=asset,
            user=transcriber,
            supersedes=draft,
            text="Final, reviewed and accepted text",
            submitted=now(),
            accepted=now(),
            reviewed_by=reviewer,
        )

        asset.refresh_from_db()
        self.assertEqual(asset.transcription_status, TranscriptionStatus.COMPLETED)
        return asset, draft

    def _assert_locked(self, response):
        self.assertEqual(
            409,
            response.status_code,
            "Action on a reviewed/completed transcription should have "
            "been rejected with 409, but it wasn't.",
        )

    def _assert_still_completed(self, asset):
        asset.refresh_from_db()
        self.assertEqual(
            asset.transcription_status,
            TranscriptionStatus.COMPLETED,
            "Asset should remain COMPLETED; the blocked action must not "
            "have changed its live state.",
        )

    # -- rollback --------------------------------------------------------

    def test_anonymous_cannot_reopen_completed_transcription(self):
        asset, _draft = self._create_asset_with_completed_transcription()

        self.client.logout()
        path = reverse("rollback-transcription", args=[asset.id])
        with TURNSTILE_PASS:
            response = self.client.post(path)

        self._assert_locked(response)
        self._assert_still_completed(asset)

    def test_authenticated_ordinary_user_cannot_reopen_completed_transcription(  # noqa: E501
        self,
    ):

        asset, _draft = self._create_asset_with_completed_transcription()

        self.login_user(username="ordinary_user")
        path = reverse("rollback-transcription", args=[asset.id])
        response = self.client.post(path)

        self._assert_locked(response)
        self._assert_still_completed(asset)

    # -- submit / review on an orphaned, lower-pk draft -------------------
    #
    # Note: submit_transcription/review_transcription cannot actually be
    # used to reopen a completed asset (see module docstring), because they
    # mutate the targeted row in place rather than inserting a new one, so
    # they can never change which row is `latest_transcription()`. These
    # two characterization tests document that directly: a stale draft
    # created *before* the asset was completed (lower pk) is still subject
    # to the `asset_already_completed_error` lock -- confirming the lock is
    # consistently applied -- and, separately, confirm the asset's
    # COMPLETED status is unaffected by the stale row either way.

    def test_submit_transcription_blocked_on_already_completed_asset(self):
        asset = create_asset()
        transcriber = self.create_test_user("transcriber")
        reviewer = self.create_test_user("reviewer")

        # A stale, never-submitted draft created *before* the asset is
        # completed, so it has a lower pk than the eventually-accepted
        # transcription and is never the "latest" at any point.
        stale = create_transcription(
            asset=asset,
            user=transcriber,
            text="Stale, abandoned draft from before completion",
        )

        draft = create_transcription(
            asset=asset,
            user=transcriber,
            text="Pre-review draft text",
        )
        create_transcription(
            asset=asset,
            user=transcriber,
            supersedes=draft,
            text="Final, reviewed and accepted text",
            submitted=now(),
            accepted=now(),
            reviewed_by=reviewer,
        )
        asset.refresh_from_db()
        self.assertEqual(asset.transcription_status, TranscriptionStatus.COMPLETED)

        self.client.logout()
        path = reverse("submit-transcription", args=[stale.id])
        with TURNSTILE_PASS:
            response = self.client.post(path)

        self._assert_locked(response)
        stale.refresh_from_db()
        self.assertIsNone(stale.submitted)
        self._assert_still_completed(asset)


class UnpublishedAssetTranscriptionLeakTests(CreateTestUsers, TestCase):
    """
    Rollback/rollforward/submit/review verify the asset (and its
    item/project/campaign chain) is published before fetching/returning
    its transcription text.
    """

    def _create_unpublished_asset_with_history(self):
        asset = create_asset(published=False)
        self.assertFalse(
            Asset.objects.published().filter(pk=asset.pk).exists(),
            "Test setup error: asset should not be in the published queryset.",
        )

        first = create_transcription(
            asset=asset,
            text="SENSITIVE: should not be readable without publishing",
        )
        second = create_transcription(
            asset=asset,
            user=first.user,
            supersedes=first,
            text="second, current version",
        )
        return asset, first, second

    def test_anonymous_cannot_read_unpublished_asset_text_via_rollback(self):
        asset, _sensitive, _current = self._create_unpublished_asset_with_history()
        transcription_count = asset.transcription_set.count()
        status = asset.transcription_status

        self.client.logout()
        path = reverse("rollback-transcription", args=[asset.id])
        with TURNSTILE_PASS:
            response = self.client.post(path)

        self.assertEqual(404, response.status_code)
        asset.refresh_from_db()
        self.assertEqual(transcription_count, asset.transcription_set.count())
        self.assertEqual(status, asset.transcription_status)

    def test_authenticated_ordinary_user_cannot_read_unpublished_asset_text_via_rollback(  # noqa: E501
        self,
    ):
        asset, _sensitive, _current = self._create_unpublished_asset_with_history()
        transcription_count = asset.transcription_set.count()
        status = asset.transcription_status

        self.login_user(username="ordinary_user")
        path = reverse("rollback-transcription", args=[asset.id])
        response = self.client.post(path)

        self.assertEqual(404, response.status_code)
        asset.refresh_from_db()
        self.assertEqual(transcription_count, asset.transcription_set.count())
        self.assertEqual(status, asset.transcription_status)

    def test_anonymous_cannot_read_unpublished_asset_text_via_rollforward(self):
        asset = create_asset(published=False)

        first = create_transcription(asset=asset, text="first version")
        create_transcription(
            asset=asset,
            user=first.user,
            supersedes=first,
            text="SENSITIVE: second version, should not be public",
        )

        # Roll back once (as the "owning" user, simulating in-progress
        # editing) so there is something to roll forward to.
        asset.rollback_transcription(first.user)
        transcription_count = asset.transcription_set.count()
        status = asset.transcription_status

        self.client.logout()
        path = reverse("rollforward-transcription", args=[asset.id])
        with TURNSTILE_PASS:
            response = self.client.post(path)

        self.assertEqual(404, response.status_code)
        asset.refresh_from_db()
        self.assertEqual(transcription_count, asset.transcription_set.count())
        self.assertEqual(status, asset.transcription_status)

    def test_submit_transcription_cannot_read_unpublished_asset_text(self):
        """
        submit_transcription/review_transcription are keyed by
        transcription pk, not asset pk, so this confirms the
        `asset__published=...` chain filter on the Transcription queryset
        has the same effect.
        """
        asset = create_asset(published=False)
        transcription = create_transcription(
            asset=asset, text="SENSITIVE: unpublished asset"
        )
        transcription_count = asset.transcription_set.count()
        status = asset.transcription_status

        self.client.logout()
        path = reverse("submit-transcription", args=[transcription.id])
        with TURNSTILE_PASS:
            response = self.client.post(path)

        self.assertEqual(404, response.status_code)
        self.assertEqual(transcription_count, asset.transcription_set.count())
        self.assertEqual(status, asset.transcription_status)


class StructuredLoggerAuditTests(CreateTestUsers, TestCase):
    """
    Confirms the audit trail: `asset_already_completed_error` is the single
    place that logs a block, so every call site (rollback, rollforward,
    save, OCR generation, submit, review) gets it for free.
    """

    def test_blocked_rollback_emits_structured_warning(self):
        asset = create_asset()
        transcriber = self.create_test_user("transcriber")
        reviewer = self.create_test_user("reviewer")
        draft = create_transcription(asset=asset, user=transcriber, text="draft")
        create_transcription(
            asset=asset,
            user=transcriber,
            supersedes=draft,
            text="final",
            submitted=now(),
            accepted=now(),
            reviewed_by=reviewer,
        )
        asset.refresh_from_db()

        self.login_user(username="ordinary_user")
        path = reverse("rollback-transcription", args=[asset.id])

        with patch("concordia.views.ajax.structured_logger") as mock_logger:
            response = self.client.post(path)

        self.assertEqual(409, response.status_code)
        mock_logger.warning.assert_called_once()
        _args, kwargs = mock_logger.warning.call_args
        self.assertEqual(
            kwargs.get("event_code"), "transcribe_attempt_on_completed_asset"
        )
        self.assertEqual(kwargs.get("asset"), asset)
