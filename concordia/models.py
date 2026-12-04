import calendar
import csv
import datetime
import io
import json
import os.path
import time
import uuid
from decimal import Decimal
from itertools import chain
from logging import getLogger
from typing import Optional, Tuple, Union

import pytesseract
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import (
    Avg,
    Case,
    Count,
    ExpressionWrapper,
    F,
    JSONField,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Round
from django.db.models.signals import post_save
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from PIL import Image

from concordia.exceptions import RateLimitExceededError
from concordia.logging import ConcordiaLogger
from concordia.storage import ASSET_STORAGE
from configuration.utils import configuration_value
from prometheus_metrics.models import MetricsModelMixin

logger = getLogger(__name__)
structured_logger = ConcordiaLogger.get_logger(__name__)

metadata_default = dict

User._meta.get_field("email").__dict__["_unique"] = True

ONE_MINUTE = datetime.timedelta(minutes=1)
ONE_DAY = datetime.timedelta(days=1)
ONE_DAY_AGO = timezone.now() - ONE_DAY
THRESHOLD = 2


def resource_file_upload_path(instance, filename):
    """
    Return the upload path for a ConcordiaFile instance.

    If the instance already has a primary key and a stored path, that path is
    reused so the file is not moved on subsequent saves. Otherwise, a dated
    path is generated under ``cm-uploads/resources/`` using the lowercased
    filename.
    """
    if instance.id and instance.path:
        return instance.path
    path = "cm-uploads/resources/%Y/{0}".format(filename.lower())
    return time.strftime(path)


class ConcordiaUser(User):
    """
    Proxy model adding Concordia-specific helpers and rate-limit tracking.

    This avoids changing the base ``auth.User`` model while still attaching
    project-specific behavior such as email reconfirmation flow, review rate
    limiting and user locking.
    """

    class Meta:
        proxy = True

    @property
    def email_reconfirmation_cache_key(self):
        """
        Return the cache key used to store the pending reconfirmation email.
        """
        return settings.EMAIL_RECONFIRMATION_KEY.format(id=self.id)

    def set_email_for_reconfirmation(self, email):
        """
        Store a pending reconfirmation email address in the cache.

        The value is stored under :attr:`email_reconfirmation_cache_key` for
        the duration configured by ``EMAIL_RECONFIRMATION_TIMEOUT``.
        """
        cache.set(
            self.email_reconfirmation_cache_key,
            email,
            settings.EMAIL_RECONFIRMATION_TIMEOUT,
        )

    def get_email_for_reconfirmation(self):
        """
        Return the cached reconfirmation email address, if present.

        Returns:
            str | None: The pending reconfirmation email, or None if no value
            is cached.
        """
        return cache.get(self.email_reconfirmation_cache_key)

    def delete_email_for_reconfirmation(self):
        """
        Remove any cached reconfirmation email address for this user.
        """
        cache.delete(self.email_reconfirmation_cache_key)

    def get_email_reconfirmation_key(self):
        """
        Build a signed reconfirmation token for the cached email address.

        The token encodes the username and pending email address using
        Django's :mod:`signing` utilities.

        Returns:
            str: A signed string suitable for use in reconfirmation URLs.

        Raises:
            ValueError: If no email address has been cached for this user.
        """
        email = self.get_email_for_reconfirmation()
        if email:
            return signing.dumps(obj={"username": self.get_username(), "email": email})
        else:
            raise ValueError("No email cached for reconfirmation")

    def validate_reconfirmation_email(self, email):
        """
        Check whether the supplied email matches the cached reconfirmation one.

        Args:
            email (str): Email address to validate.

        Returns:
            bool: True if the email matches the cached value, otherwise False.
        """
        return email == self.get_email_for_reconfirmation()

    def review_incidents(self, recent_accepts, threshold=THRESHOLD):
        """
        Count review-rate incidents for this user within a queryset.

        An incident is counted when this user records ``threshold`` or more
        accepts within any rolling 60-second window among the provided
        ``recent_accepts`` queryset.

        Args:
            recent_accepts (QuerySet): Transcription queryset filtered to rows
                with non-null ``accepted`` timestamps.
            threshold (int): Minimum number of accepts in a 60-second window
                required to count as one incident.

        Returns:
            int: Number of detected review incidents.
        """
        accepts = recent_accepts.filter(reviewed_by=self).values_list(
            "accepted", flat=True
        )
        timestamps = list(accepts)
        timestamps.sort()
        incidents = 0
        for i in range(len(timestamps)):
            count = 1
            for j in range(i + 1, len(timestamps)):
                if (timestamps[j] - timestamps[i]).seconds <= 60:
                    count += 1
                    if count == threshold:
                        incidents += 1
                        break
                else:
                    break
        return incidents

    def transcribe_incidents(self, transcriptions):
        """
        Count transcription-speed incidents for this user.

        An incident is counted when the user submits more than one distinct
        asset's transcription within a 60-second window.

        Args:
            transcriptions (QuerySet): Transcription queryset to inspect. It
                should already be filtered to this user and the desired time
                range.

        Returns:
            int: Number of detected transcription incidents.
        """
        transcriptions = transcriptions.filter(user=self).order_by("submitted")
        incidents = 0
        for transcription in transcriptions:
            start = transcription.submitted
            end = transcription.submitted + datetime.timedelta(minutes=1)
            if (
                transcriptions.filter(submitted__lte=end, submitted__gt=start)
                .exclude(asset=transcription.asset)
                .count()
                > 0
            ):
                incidents += 1
        return incidents

    @property
    def transcription_accepted_cache_key(self):
        """
        Return the cache key used to track this user's recent accept timestamps.
        """
        return settings.TRANSCRIPTION_ACCEPTED_TRACKING_KEY.format(user_id=self.id)

    def check_and_track_accept_limit(self, transcription):
        """
        Enforce and update the per-minute accept-rate limit for this user.

        For non-superusers, this loads the recent acceptance timestamps from
        the cache, discards values older than one minute, and checks the
        resulting count against the ``review_rate_limit`` configuration
        value. If recording another acceptance would exceed that limit, a
        :class:`RateLimitExceededError` is raised. Otherwise, the current
        timestamp is appended and written back to the cache.

        Args:
            transcription (Transcription): The transcription being accepted.
                (The argument is not inspected, but kept for call-site
                clarity.)

        Raises:
            RateLimitExceededError: If the user would exceed the configured
                rate limit.
        """
        if not self.is_superuser:
            key = self.transcription_accepted_cache_key
            now = timezone.now()
            one_minute_ago = now - ONE_MINUTE

            timestamps = cache.get(key, [])
            valid_timestamps = [ts for ts in timestamps if ts >= one_minute_ago]

            if len(valid_timestamps) and len(valid_timestamps) >= configuration_value(
                "review_rate_limit"
            ):
                raise RateLimitExceededError()

            valid_timestamps.append(now)
            cache.set(key, valid_timestamps, 60)

    @property
    def is_locked(self):
        """
        Adds an is_locked property for the locked user.

        Args:
            user.pk (int).

        Returns:
            Return whether the account is locked.
        """
        return user_is_locked(self)

    def lock(self, reason=""):
        """
        Adds a lock(reason) method to set the fields to allow sessions to be purged.

        Args:
            reason (text).

        Returns:
            Lock the account with an admin-supplied reason.
        """
        UserLockStatus.objects.update_or_create(
            user_id=self.pk, defaults={"is_locked": True, "lock_reason": reason}
        )

    def unlock(self, reason=""):
        """
        Adds an unlock() method to set the user's lock field.

        Args:
            user.pk (int).
            reason (text).

        Returns:
            Unlock the account with an admin-supplied reason.
        """
        UserLockStatus.objects.update_or_create(
            user_id=self.pk, defaults={"is_locked": False, "unlock_reason": reason}
        )


class UserProfile(MetricsModelMixin("userprofile"), models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    transcribe_count = models.IntegerField(
        default=0, verbose_name="transcription save/submit count"
    )
    review_count = models.IntegerField(
        default=0, verbose_name="transcription review count"
    )


class UserLockStatus(models.Model):
    """
    OneToOneField model to add fields for Admins to lock users due to unwanted behavior.

    This avoids changing the base ``auth.User`` model while still adding
    fields for account administion.
    """

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="lock_status"
    )
    is_locked = models.BooleanField(default=False, db_index=True)
    locked_datetime = models.DateTimeField(null=True, blank=True)
    lock_reason = models.TextField(blank=True)
    session_version = models.PositiveIntegerField(default=0)
    unlock_reason = models.TextField(blank=True)
    unlocked_datetime = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "user lock statuses"

    def save(self, *args, **kwargs):
        was_locked = (
            not self._state.adding
            and UserLockStatus.objects.filter(pk=self.pk, is_locked=True).exists()
        )

        if self.is_locked and not was_locked:
            # Unlocked -> locked: start a new lock cycle and invalidate sessions.
            self.locked_datetime = timezone.now()
            self.unlocked_datetime = None
            self.unlock_reason = ""
            self.session_version += 1
        elif not self.is_locked and was_locked:
            # Locked -> unlocked: keep the lock details, record the unlock.
            self.unlocked_datetime = timezone.now()

        # update_or_create() passes update_fields; keep derived fields in it.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = {
                *update_fields,
                "locked_datetime",
                "unlocked_datetime",
                "unlock_reason",
                "session_version",
            }
        super().save(*args, **kwargs)


SESSION_VERSION_KEY = "account_session_version"


def user_session_version(user) -> int:
    status = getattr(user, "lock_status", None)  # missing row -> 0
    return status.session_version if status else 0


def user_is_locked(user) -> bool:
    status = getattr(user, "lock_status", None)  # missing row -> not locked
    return bool(status and status.is_locked)


class OverlayPosition(object):
    """
    Used in carousel slide content management
    """

    LEFT = "left"
    RIGHT = "right"

    CHOICES = ((LEFT, "Left"), (RIGHT, "Right"))
    CHOICE_MAP = dict(CHOICES)


class TranscriptionStatus(object):
    """
    Status values used for rollup summaries of an asset's transcription status
    to avoid needing to do nested queries in views
    """

    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    COMPLETED = "completed"

    CHOICES = (
        (NOT_STARTED, "Not Started"),
        (IN_PROGRESS, "In Progress"),
        (SUBMITTED, "Needs Review"),
        (COMPLETED, "Completed"),
    )
    CHOICE_MAP = dict(CHOICES)


STATUS_COUNT_KEYS = {
    status: f"{status}_count" for status in TranscriptionStatus.CHOICE_MAP
}


class MediaType:
    """
    Enumeration of supported asset media types.
    """

    IMAGE = "IMG"
    AUDIO = "AUD"
    VIDEO = "VID"

    CHOICES = ((IMAGE, "Image"), (AUDIO, "Audio"), (VIDEO, "Video"))


class PublicationQuerySet(models.QuerySet):
    def published(self):
        """
        Return queryset filtered to published objects.
        """
        return self.filter(published=True)

    def unpublished(self):
        """
        Return queryset filtered to unpublished objects.
        """
        return self.filter(published=False)


class UnlistedPublicationQuerySet(PublicationQuerySet):
    def annotated(self):
        """
        Return campaigns/topics annotated with asset counts and completion data.

        The returned queryset includes:

        - ``asset_count``: Number of published assets reachable through the
          associated projects and items.
        - Per-status counts based on :data:`STATUS_COUNT_KEYS`, such as
          ``completed_count`` and ``submitted_count``.
        - ``completed_percent`` and ``needs_review_percent``: Rounded
          percentages of assets in the completed or needs-review state,
          clamped so that 100 percent is only returned if all assets are in
          that state.
        """
        return (
            self.annotate(
                asset_count=Count(
                    "project__item__asset",
                    filter=Q(
                        project__published=True,
                        project__item__published=True,
                        project__item__asset__published=True,
                    ),
                )
            )
            .filter(asset_count__gt=0)
            .annotate(
                **{
                    v: Count(
                        "project__item__asset",
                        filter=Q(
                            project__published=True,
                            project__item__published=True,
                            project__item__asset__published=True,
                            project__item__asset__transcription_status=k,
                        ),
                    )
                    for k, v in STATUS_COUNT_KEYS.items()
                }
            )
            # PostgreSQL does integer division when given two integers, which results
            # in the decimal results being dropped. We implicitly cast one field to
            # be a float through multiplication in order to do floating point division
            .annotate(
                completed_raw_percent=ExpressionWrapper(
                    100 * F("completed_count") * 1.0 / F("asset_count"),
                    output_field=models.FloatField(),
                ),
                needs_review_raw_percent=ExpressionWrapper(
                    100 * F("submitted_count") * 1.0 / F("asset_count"),
                    output_field=models.FloatField(),
                ),
            )
            # Due to rounding issues, we explicitly only allow a 100% value if all
            # assets are in a particular status. Otherwise, we clamp to a maximum of
            # 99%
            .annotate(
                completed_percent=Case(
                    When(
                        completed_raw_percent__gte=99,
                        completed_raw_percent__lt=100,
                        then=Value(99),
                    ),
                    default=Round(F("completed_raw_percent")),
                    output_field=models.FloatField(),
                ),
                needs_review_percent=Case(
                    When(
                        needs_review_raw_percent__gte=99,
                        needs_review_raw_percent__lt=100,
                        then=Value(99),
                    ),
                    default=Round(F("needs_review_raw_percent")),
                    output_field=models.FloatField(),
                ),
            )
        )

    def listed(self):
        return self.filter(unlisted=False)

    def unlisted(self):
        return self.filter(unlisted=True)

    def active(self):
        return self.filter(status=Campaign.Status.ACTIVE)

    def completed(self):
        return self.filter(status=Campaign.Status.COMPLETED)

    def retired(self):
        return self.filter(status=Campaign.Status.RETIRED)

    def get_next_transcription_campaigns(self):
        return self.filter(next_transcription_campaign=True)

    def get_next_review_campaigns(self):
        return self.filter(next_review_campaign=True)


class Card(models.Model):
    image_alt_text = models.TextField(blank=True)
    image = models.ImageField(upload_to="card_images", blank=True, null=True)
    title = models.CharField(max_length=80)
    body_text = models.TextField(blank=True)
    created_on = models.DateTimeField(editable=False, auto_now_add=True)
    updated_on = models.DateTimeField(editable=False, auto_now=True, null=True)
    display_heading = models.CharField(max_length=80, blank=True, null=True)

    def __str__(self):
        return self.title

    class Meta:
        ordering = ("title",)


class CardFamily(models.Model):
    slug = models.SlugField(max_length=80, unique=True, allow_unicode=True)
    default = models.BooleanField(default=False)
    cards = models.ManyToManyField(Card, through="TutorialCard")

    class Meta:
        verbose_name_plural = "card families"

    def __str__(self):
        return self.slug


def on_cardfamily_save(sender, instance, **kwargs):
    # Only one tutorial/ list of cards should be marked as "default".
    # If the flag is set on a tutorial, it needs to be cleared from
    # any other existing tutorials.
    if instance.default:
        CardFamily.objects.filter(default=True).exclude(pk=instance.pk).update(
            default=False
        )


post_save.connect(on_cardfamily_save, sender=CardFamily)


class ResearchCenter(models.Model):
    title = models.CharField(max_length=80)

    def __str__(self):
        return self.title


class Campaign(MetricsModelMixin("campaign"), models.Model):
    class Status(models.IntegerChoices):
        ACTIVE = 1
        COMPLETED = 2
        RETIRED = 3

    objects = UnlistedPublicationQuerySet.as_manager()

    published = models.BooleanField(default=False, blank=True, db_index=True)
    unlisted = models.BooleanField(default=False, blank=True, db_index=True)
    status = models.IntegerField(choices=Status.choices, default=Status.ACTIVE)
    next_transcription_campaign = models.BooleanField(
        default=False, blank=True, db_index=True, verbose_name="Next-tran."
    )
    next_review_campaign = models.BooleanField(
        default=False, blank=True, db_index=True, verbose_name="Next-rev."
    )

    ordering = models.IntegerField(
        default=0, help_text="Sort order override: lower values will be listed first"
    )
    display_on_homepage = models.BooleanField(default=True, verbose_name="Homepage")

    title = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80, unique=True, allow_unicode=True)

    card_family = models.ForeignKey(
        CardFamily, on_delete=models.SET_NULL, blank=True, null=True
    )
    thumbnail_image = models.ImageField(
        upload_to="campaign-thumbnails", blank=True, null=True
    )
    image_alt_text = models.TextField(blank=True, null=True)

    launch_date = models.DateField(null=True, blank=True)
    completed_date = models.DateField(null=True, blank=True)

    description = models.TextField(blank=True)
    short_description = models.TextField(blank=True)

    metadata = JSONField(default=metadata_default, blank=True, null=True)

    disable_ocr = models.BooleanField(
        default=False, help_text="Turn OCR off for all assets of this campaign"
    )

    research_centers = models.ManyToManyField(ResearchCenter, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["published", "unlisted"]),
        ]
        permissions = [
            ("retire_campaign", "Can retire campaign"),
        ]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("transcriptions:campaign-detail", args=(self.slug,))


class Topic(models.Model):
    objects = UnlistedPublicationQuerySet.as_manager()

    published = models.BooleanField(default=False, blank=True, db_index=True)
    unlisted = models.BooleanField(default=False, blank=True, db_index=True)

    ordering = models.IntegerField(
        default=0, help_text="Sort order override: lower values will be listed first"
    )
    title = models.CharField(blank=False, max_length=255)
    slug = models.SlugField(blank=False, allow_unicode=True, max_length=80)
    description = models.TextField(blank=True)
    thumbnail_image = models.ImageField(
        upload_to="topic-thumbnails", blank=True, null=True
    )
    short_description = models.TextField(blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["published", "unlisted"]),
        ]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("topic-detail", kwargs={"slug": self.slug})


class HelpfulLinkTypeQuerySet(models.QuerySet):
    def related_links(self):
        return self.filter(link_type=HelpfulLink.HelpfulLinkType.RELATED_LINK)

    def completed_transcription_links(self):
        return self.filter(
            link_type=HelpfulLink.HelpfulLinkType.COMPLETED_TRANSCRIPTION_LINK
        )


class HelpfulLink(MetricsModelMixin("resource"), models.Model):
    """
    This model was previously known as `Resource`. It was renamed to avoid
    conflict with the same name being used on loc.gov.

    The original table and row names have been maintained.
    """

    class HelpfulLinkType(models.IntegerChoices):
        RELATED_LINK = 1
        COMPLETED_TRANSCRIPTION_LINK = 2

    objects = HelpfulLinkTypeQuerySet.as_manager()

    sequence = models.PositiveIntegerField(default=1)
    title = models.CharField(blank=False, max_length=255)
    link_type = models.IntegerField(
        choices=HelpfulLinkType.choices,
        default=HelpfulLinkType.RELATED_LINK,
        db_column="resource_type",
    )
    link_url = models.URLField(db_column="resource_url")

    campaign = models.ForeignKey(
        Campaign, on_delete=models.CASCADE, blank=True, null=True
    )
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, blank=True, null=True)

    class Meta:
        ordering = ("sequence",)
        db_table = "concordia_resource"

    def __str__(self):
        return self.title


class ConcordiaFile(models.Model):
    """
    This model was previously known as `ResourceFile`. I twas renamed to avoid
    conflict with the same name being used on loc.gov.

    The original table and row names have been maintained.
    """

    name = models.CharField(blank=False, max_length=255)
    path = models.CharField(blank=True, default="", max_length=255)
    uploaded_file = models.FileField(
        upload_to=resource_file_upload_path, db_column="resource"
    )
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        db_table = "concordia_resourcefile"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.id and not self.path:
            self.path = self.uploaded_file.name
            self.save()

    def delete(self, *args, **kwargs):
        storage = self.uploaded_file.storage

        if storage.exists(self.uploaded_file.name):
            self.uploaded_file.delete(save=False)

        super().delete(*args, **kwargs)


class Project(MetricsModelMixin("project"), models.Model):
    objects = PublicationQuerySet.as_manager()

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE)

    published = models.BooleanField(default=False, blank=True, db_index=True)
    ordering = models.IntegerField(
        default=0, help_text="Sort order override: lower values will be listed first"
    )
    title = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80, allow_unicode=True)
    thumbnail_image = models.ImageField(
        upload_to="project-thumbnails", blank=True, null=True
    )

    description = models.TextField(blank=True)
    metadata = JSONField(default=metadata_default, blank=True, null=True)

    topics = models.ManyToManyField("Topic", through="ProjectTopic")

    disable_ocr = models.BooleanField(
        default=False, help_text="Turn OCR off for all assets of this project"
    )

    class Meta:
        unique_together = (("slug", "campaign"),)
        ordering = ["title"]
        indexes = [
            models.Index(fields=["id", "campaign", "published"]),
            models.Index(fields=["published", "campaign", "title"]),
        ]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse(
            "transcriptions:project-detail",
            kwargs={"campaign_slug": self.campaign.slug, "slug": self.slug},
        )

    def turn_off_ocr(self):
        return self.disable_ocr or self.campaign.disable_ocr


class Item(MetricsModelMixin("item"), models.Model):
    objects = PublicationQuerySet.as_manager()

    project = models.ForeignKey(Project, on_delete=models.CASCADE)

    published = models.BooleanField(default=False, blank=True)

    title = models.CharField(max_length=1000)
    item_url = models.URLField(max_length=255)
    item_id = models.CharField(
        max_length=100, help_text="Unique item ID assigned by the upstream source"
    )
    description = models.TextField(blank=True)
    metadata = JSONField(
        default=metadata_default,
        blank=True,
        null=True,
        help_text="Raw metadata returned by the remote API",
    )
    thumbnail_url = models.URLField(max_length=255, blank=True, null=True)
    thumbnail_image = models.ImageField(
        upload_to="item-thumbnails", blank=True, null=True
    )

    disable_ocr = models.BooleanField(
        default=False, help_text="Turn OCR off for all assets of this item"
    )

    class Meta:
        unique_together = (("item_id", "project"),)
        indexes = [models.Index(fields=["project", "published"])]

    def __str__(self):
        return f"{self.item_id}: {self.title}"

    def get_absolute_url(self):
        return reverse(
            "transcriptions:item-detail",
            kwargs={
                "campaign_slug": self.project.campaign.slug,
                "project_slug": self.project.slug,
                "item_id": self.item_id,
            },
        )

    @property
    def thumbnail_link(self) -> str | None:
        """
        Return the preferred thumbnail URL.

        Prefers thumbnail_image if present and valid; otherwise falls back to
        thumbnail_url. Returns None if neither is available.

        TODO: Remove this when removing thumbnail_url and switch template
        to use thumbnail_image directly (transcriptions/project_detail.html)
        """
        if self.thumbnail_image:
            try:
                return self.thumbnail_image.url
            except ValueError:
                # File missing from storage, fall back to thumbnail_url
                # since we can for now
                pass
        return self.thumbnail_url or None

    def turn_off_ocr(self):
        return self.disable_ocr or self.project.turn_off_ocr()


class AssetQuerySet(PublicationQuerySet):
    def add_contribution_counts(self):
        """Add annotations for the number of transcriptions & users"""

        return self.annotate(
            transcription_count=Count("transcription", distinct=True),
            transcriber_count=Count("transcription__user", distinct=True),
            reviewer_count=Count("transcription__reviewed_by", distinct=True),
        )


class Asset(MetricsModelMixin("asset"), models.Model):
    def get_storage_path(self, filename):
        extension = os.path.splitext(filename)[1].lstrip(".").lower()
        if extension == "jpeg":
            extension = "jpg"
        return self.get_asset_image_filename(extension)

    objects = AssetQuerySet.as_manager()

    item = models.ForeignKey(Item, on_delete=models.CASCADE)
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE)

    published = models.BooleanField(default=False, blank=True, db_index=True)

    title = models.CharField(max_length=100)
    slug = models.SlugField(max_length=100, allow_unicode=True)

    description = models.TextField(blank=True)
    media_type = models.CharField(
        max_length=4, choices=MediaType.CHOICES, db_index=True
    )
    sequence = models.PositiveIntegerField(default=1)
    year = models.CharField(blank=True, max_length=50)

    # The original ID of the image resource on loc.gov
    resource_url = models.URLField(max_length=255, blank=True, null=True)
    # The URL used to download this image from loc.gov
    download_url = models.CharField(max_length=255, blank=True, null=True)

    metadata = JSONField(default=metadata_default, blank=True, null=True)

    # This is computed from the Transcription records and should never
    # be directly modified except by the Transcription signal handler:
    transcription_status = models.CharField(
        editable=False,
        max_length=20,
        default=TranscriptionStatus.NOT_STARTED,
        choices=TranscriptionStatus.CHOICES,
        db_index=True,
    )

    difficulty = models.PositiveIntegerField(default=0, blank=True, null=True)

    storage_image = models.ImageField(
        upload_to=get_storage_path, storage=ASSET_STORAGE, max_length=255
    )

    disable_ocr = models.BooleanField(
        default=False, help_text="Turn OCR off for this asset"
    )

    class Meta:
        unique_together = (("slug", "item"),)
        indexes = [
            models.Index(
                fields=["item", "published", "transcription_status", "sequence"]
            ),
            models.Index(
                fields=["published", "transcription_status", "item", "sequence"]
            ),
            models.Index(fields=["published", "transcription_status"]),
            models.Index(fields=["item", "sequence"]),
            models.Index(fields=["campaign", "sequence"]),
        ]
        permissions = [
            ("reopen_asset", "Can reopen asset"),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        try:
            self.campaign  # noqa: B018
        except ObjectDoesNotExist:
            self.campaign = self.item.project.campaign
        # This ensures all 'required' fields really are required
        # even when creating objects programmatically. Particularly,
        # we want to make sure we don't end up with an empty storage_image
        self.full_clean()
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse(
            "transcriptions:asset-detail",
            kwargs={
                "campaign_slug": self.item.project.campaign.slug,
                "project_slug": self.item.project.slug,
                "item_id": self.item.item_id,
                "slug": self.slug,
            },
        )

    @cached_property
    def logger(self):
        return structured_logger.bind(asset=self)

    def latest_transcription(self):
        return self.transcription_set.order_by("-pk").first()

    @staticmethod
    def get_asset_image_path(item):
        return os.path.join(item.project.campaign.slug, item.project.slug, item.item_id)

    def get_asset_image_filename(self, extension="jpg"):
        return os.path.join(
            self.get_asset_image_path(self.item), f"{self.sequence}.{extension}"
        )

    def get_existing_storage_image_filename(self):
        return os.path.basename(self.storage_image.name)

    def get_ocr_transcript(self, language=None):
        if language and language not in settings.PYTESSERACT_ALLOWED_LANGUAGES:
            logger.warning(
                "OCR language '%s' not in settings.PYTESSERACT_ALLOWED_LANGUAGES. "
                "Allowed languages: %s",
                language,
                settings.PYTESSERACT_ALLOWED_LANGUAGES,
            )
            structured_logger.warning(
                "OCR language not allowed; falling back to default.",
                event_code="ocr_language_not_allowed",
                reason="The requested OCR language is not in the allowed list.",
                reason_code="ocr_language_not_permitted",
                language=language,
                allowed_languages=settings.PYTESSERACT_ALLOWED_LANGUAGES,
            )
            language = None
        structured_logger.info(
            "Running OCR on asset image.",
            event_code="ocr_run_started",
            asset=self,
            language=language,
        )
        return pytesseract.image_to_string(
            Image.open(self.storage_image), lang=language
        )

    def get_contributor_count(self):
        transcriptions = Transcription.objects.filter(asset=self)
        reviewer_ids = (
            transcriptions.exclude(reviewed_by__isnull=True)
            .values_list("reviewed_by", flat=True)
            .distinct()
        )
        transcriber_ids = transcriptions.values_list("user", flat=True).distinct()
        user_ids = list(set(list(reviewer_ids) + list(transcriber_ids)))
        return len(user_ids)

    def turn_off_ocr(self):
        return self.disable_ocr or self.item.turn_off_ocr()

    def can_rollback(
        self,
    ) -> Tuple[bool, Union[str, "Transcription"], Optional["Transcription"]]:
        """
        Determine whether the latest transcription on this asset can be rolled back.

        This checks the transcription history for the most recent non-rolled-forward
        transcription that precedes the current latest transcription, excluding any
        transcriptions that are rollforwards or are sources of rollforwards.

        A rollback is only possible if:
        - There is more than one transcription.
        - There is a prior transcription that is not a rollforward or source of one.

        This method does not perform the rollback, only checks feasibility.

        Returns:
            result (tuple): A (bool, value, latest) tuple describing rollback
                possibility.

        Return Behavior:
            - If no transcriptions exist: returns (False, reason_string, None).
            - If no eligible rollback target exists: returns (False, reason_string,
              None).
            - If rollback is possible: returns (True, target_transcription,
              latest_transcription).
        """
        # original_latest_transcription holds the actual latest transcription
        # latest_transcription starts by holding the actual latest transcription,
        # but if it's a rolled forward or backward transcription, we use it to
        # find the most recent non-rolled transcription and store it instead
        original_latest_transcription = latest_transcription = (
            self.latest_transcription()
        )
        if original_latest_transcription is None:
            self.logger.debug(
                "No transcriptions exist for this asset.",
                event_code="rollback_check_failed",
                reason_code="no_transcriptions",
                reason="This asset has no transcriptions, so rollback is not possible.",
            )
            return (
                False,
                "Can not rollback transcription on an asset with no transcriptions",
                None,
            )

        # If the latest transcription has a source (i.e., is a rollback
        # or rollforward transcription), we want the original transcription
        # that it's based on, back to the original source
        while latest_transcription.source:
            latest_transcription = latest_transcription.source

        if original_latest_transcription.source:
            self.logger.debug(
                "Using source transcription as effective latest transcription "
                "for rollback.",
                event_code="rollback_resolve_source",
                original_transcription_id=original_latest_transcription.id,
                resolved_transcription_id=latest_transcription.id,
            )

        # We look back from the latest non-rolled transcription,
        # ignoring any rolled forward or sources of rolled forward
        # transcriptions
        transcription_to_rollback_to = (
            self.transcription_set.exclude(rolled_forward=True)
            .exclude(source_of__rolled_forward=True)
            .exclude(pk__gte=latest_transcription.pk)
            .order_by("-pk")
            .first()
        )
        if transcription_to_rollback_to is None:
            # We did not find one, which means there is no eligible
            # transcription to rollback to, because everything before
            # is either a rollforward or the source of a rollforward
            # (or there just is not an earlier transcription at all)
            self.logger.debug(
                "No eligible transcription found for rollback.",
                event_code="rollback_check_failed",
                reason_code="no_eligible_transcription",
                reason=(
                    "There are no earlier transcriptions that can be rolled back to. "
                    "All earlier transcriptions are rollforwards or sources of "
                    "rollforwards."
                ),
                latest_transcription_id=original_latest_transcription.id,
            )
            return (
                False,
                (
                    "Can not rollback transcription on an asset "
                    "with no non-rollforward older transcriptions"
                ),
                None,
            )

        self.logger.debug(
            "Eligible rollback target found.",
            event_code="rollback_check_passed",
            reason_code="rollback_target_identified",
            reason="Found older transcription not marked as rollforward.",
            target_transcription_id=transcription_to_rollback_to.id,
            latest_transcription_id=original_latest_transcription.id,
        )
        return True, transcription_to_rollback_to, original_latest_transcription

    def rollback_transcription(self, user: User) -> "Transcription":
        """
        Perform a rollback of the latest transcription on this asset.

        This creates a new transcription that copies the text of the most recent
        eligible prior transcription (as determined by ``can_rollback``) and marks
        it as rolled back. It also updates the original latest transcription to
        reflect that it has been superseded.

        If rollback is not possible, raises a ``ValueError``.

        The new transcription will:
            - Have ``rolled_back=True``.
            - Set its ``source`` to the transcription it is rolled back to.
            - Set ``supersedes`` to the current latest transcription.

        Args:
            user (User): The user performing the rollback.

        Returns:
            Transcription: The newly created rollback transcription.

        Raises:
            ValueError: If rollback is not possible due to invalid or missing
                history.
        """
        results = self.can_rollback()
        if results[0] is not True:
            self.logger.warning(
                "Rollback attempt failed: no valid rollback target.",
                event_code="rollback_attempt_failed",
                reason_code="no_valid_target",
                reason=results[1],
                user=user,
            )
            raise ValueError(results[1])

        transcription_to_rollback_to = results[1]
        original_latest_transcription = results[2]

        self.logger.debug(
            "Preparing rollback transcription.",
            event_code="rollback_prepare",
            user=user,
            source_transcription_id=transcription_to_rollback_to.id,
            superseded_transcription_id=original_latest_transcription.id,
        )

        kwargs = {
            "asset": self,
            "user": user,
            "supersedes": original_latest_transcription,
            "text": transcription_to_rollback_to.text,
            "rolled_back": True,
            "source": transcription_to_rollback_to,
        }
        new_transcription = Transcription(**kwargs)
        new_transcription.full_clean()
        new_transcription.save()

        self.logger.info(
            "Rollback successfully performed.",
            event_code="rollback_success",
            user=user,
            new_transcription_id=new_transcription.id,
            rolled_back_from_id=original_latest_transcription.id,
            rolled_back_to_id=transcription_to_rollback_to.id,
        )
        return new_transcription

    def can_rollforward(
        self,
    ) -> Tuple[bool, Union[str, "Transcription"], Optional["Transcription"]]:
        """
        Determine whether a previous rollback on this asset can be rolled forward.

        This checks whether the most recent transcription is a rollback transcription
        and whether the transcription it replaced (its ``supersedes``) can be
        restored.

        This method handles cases where multiple rollforwards were applied,
        walking backward through the transcription chain to find the appropriate
        rollback origin.

        A rollforward is only possible if:
        - The latest transcription is a rollback.
        - The rollback's superseded transcription still exists and can be
          restored.

        This method does not perform the rollforward, only checks feasibility.

        Returns:
            result (tuple): A (bool, value, latest) tuple describing rollforward
                possibility.

        Return Behavior:
            - If no transcriptions exist: returns (False, reason_string, None).
            - If rollforward is not possible: returns (False, reason_string, None).
            - If rollforward is possible: returns
              (True, transcription_to_rollforward, latest_transcription).
        """
        # original_latest_transcription holds the actual latest transcription
        # latest_transcription starts by holding the actual latest transcription,
        # but if it is a rolled forward transcription, we use it to find the most
        # recent non-rolled-forward transcription and store that in
        # latest_transcription
        original_latest_transcription = latest_transcription = (
            self.latest_transcription()
        )

        if original_latest_transcription is None:
            self.logger.debug(
                "No transcriptions exist for this asset.",
                event_code="rollforward_check_failed",
                reason_code="no_transcriptions",
                reason=(
                    "This asset has no transcriptions, "
                    "so rollforward is not possible."
                ),
            )
            return (
                False,
                (
                    "Can not rollforward transcription on an asset "
                    "with no transcriptions"
                ),
                None,
            )

        # Rollforwards can be chained through multiple rollback/forward cycles,
        # so we may need to walk back the supersedes chain to find the original.
        if latest_transcription.rolled_forward:
            # We need to find the latest transcription that was not rolled forward
            rolled_forward_count = 0
            try:
                while latest_transcription.rolled_forward:
                    latest_transcription = latest_transcription.supersedes
                    rolled_forward_count += 1
                self.logger.debug(
                    "Walking back through rolled_forward transcriptions.",
                    event_code="rollforward_resolve_chain",
                    reason_code="resolve_rolled_forward_chain",
                    reason=(
                        f"Resolved {rolled_forward_count} rolled_forward "
                        "transcription(s) before identifying rollback target."
                    ),
                    rolled_forward_count=rolled_forward_count,
                )
            except AttributeError:
                self.logger.warning(
                    (
                        "Rollforward failed: unable to resolve chain of "
                        "rolled_forward transcriptions."
                    ),
                    event_code="rollforward_check_failed",
                    reason_code="unresolvable_rolled_forward_chain",
                    reason=(
                        "Could not walk back through rolled_forward transcriptions "
                        "to find a valid rollback base. Possibly malformed "
                        "transcription history (missing supersedes)."
                    ),
                )
                return (
                    False,
                    (
                        "Can not rollforward transcription on an asset with no "
                        "non-rollforward transcriptions"
                    ),
                    None,
                )
            # latest_transcription is now the most recent non-rolled-forward
            # transcription, but we need to go back fruther based on the number
            # of rolled-forward transcriptions we have seen to get to the actual
            # rollback transcription we need to rollforward from
            try:
                while rolled_forward_count >= 1:
                    latest_transcription = latest_transcription.supersedes
                    if not latest_transcription:
                        # We do this here to handle the error rather than letting
                        # it be raised below when we try to process this
                        # non-existent transcription
                        raise AttributeError
                    rolled_forward_count -= 1
            except AttributeError:
                # This error is raised manually if latest_transcription ends up
                # being None at the end of the loop or automatically if it is None
                # when the loop continues
                # In either case, his should only happen if the transcription
                # history was manually edited.
                self.logger.warning(
                    (
                        "Corrupt transcription state: too "
                        "many rollforwards without originals."
                    ),
                    event_code="rollforward_check_failed",
                    reason_code="corrupt_state",
                    reason=(
                        "More rollforward transcriptions exist than "
                        "non-rollforward ones. This suggests a manually "
                        "corrupted transcription history."
                    ),
                    latest_transcription_id=original_latest_transcription.id,
                )
                return (
                    False,
                    (
                        "More rollforward transcription exist than non-roll-forward "
                        "transcriptions, which shouldn't be possible. Possibly "
                        "incorrectly modified transcriptions for this asset."
                    ),
                    None,
                )

        # If the latest_transcription we end up with is a rollback transcription,
        # we want to rollforward to the transcription it replaced. If not,
        # nothing can be rolled forward
        if latest_transcription.rolled_back:
            transcription_to_rollforward = latest_transcription.supersedes
        else:
            self.logger.debug(
                "Rollforward failed: latest transcription is not a rollback.",
                event_code="rollforward_check_failed",
                reason_code="not_a_rollback",
                reason=(
                    "Can not rollforward transcription on an asset if the latest "
                    "non-rollforward transcription is not a rollback transcription."
                ),
            )
            return (
                False,
                (
                    "Can not rollforward transcription on an asset if the latest "
                    "non-rollforward transcription is not a rollback transcription"
                ),
                None,
            )

        # If that replaced transcription does not exist, we cannot do anything
        # This should not be possible normally, but if a transcription history
        # is manually edited, you could end up in this state.
        if not transcription_to_rollforward:
            self.logger.debug(
                "Rollforward failed: rollback transcription has no superseded value.",
                event_code="rollforward_check_failed",
                reason_code="no_superseded_transcription",
                reason=(
                    "Can not rollforward transcription on an asset if the latest "
                    "rollback transcription did not supersede a previous "
                    "transcription."
                ),
            )
            return (
                False,
                (
                    "Can not rollforward transcription on an asset if the latest "
                    "rollback transcription did not supersede a previous "
                    "transcription"
                ),
                None,
            )

        self.logger.debug(
            "Eligible rollforward target found.",
            event_code="rollforward_check_passed",
            target_transcription_id=transcription_to_rollforward.id,
            latest_transcription_id=original_latest_transcription.id,
        )

        return True, transcription_to_rollforward, original_latest_transcription

    def rollforward_transcription(self, user: User) -> "Transcription":
        """
         Perform a rollforward of the most recent rollback transcription.

        This creates a new transcription that restores the text from the
        rollback's superseded transcription and marks it as a rollforward. A
        rollforward is only possible if the latest transcription is a rollback
        and the replaced transcription still exists.

        If rollforward is not possible, raises a ``ValueError``.

        The new transcription will:
            - Have ``rolled_forward=True``.
            - Set its ``source`` to the transcription being rolled forward to.
            - Set ``supersedes`` to the current latest transcription.

        Args:
            user (User): The user initiating the rollforward.

        Returns:
            Transcription: The newly created rollforward transcription.

        Raises:
            ValueError: If rollforward is not possible, such as when no rollback
                exists or the history is malformed.

        Return Behavior:
            - If rollforward is possible:
                - Creates a new transcription restoring the original text.
                - Marks it with ``rolled_forward=True``.
            - If rollforward is not possible:
                - Raises ``ValueError`` with a descriptive message.
        """
        results = self.can_rollforward()
        if results[0] is not True:
            self.logger.warning(
                "Rollforward attempt failed: no valid rollforward target.",
                event_code="rollforward_attempt_failed",
                reason_code="no_valid_target",
                reason=results[1],
                user=user,
            )
            raise ValueError(results[1])

        transcription_to_rollforward = results[1]
        original_latest_transcription = results[2]

        self.logger.debug(
            "Preparing rollforward transcription.",
            event_code="rollforward_prepare",
            user=user,
            source_transcription_id=transcription_to_rollforward.id,
            superseded_transcription_id=original_latest_transcription.id,
        )

        kwargs = {
            "asset": self,
            "user": user,
            "supersedes": original_latest_transcription,
            "text": transcription_to_rollforward.text,
            "rolled_forward": True,
            "source": transcription_to_rollforward,
        }
        new_transcription = Transcription(**kwargs)
        new_transcription.full_clean()
        new_transcription.save()

        self.logger.info(
            "Rollforward successfully performed.",
            event_code="rollforward_success",
            user=user,
            new_transcription_id=new_transcription.id,
            rolled_forward_from_id=original_latest_transcription.id,
            rolled_forward_to_id=transcription_to_rollforward.id,
        )
        return new_transcription


class Tag(MetricsModelMixin("tag"), models.Model):
    TAG_VALIDATOR = RegexValidator(r"^[- _À-ž'\w]{1,50}$")
    value = models.CharField(max_length=50, validators=[TAG_VALIDATOR])

    def __str__(self):
        return self.value


class UserAssetTagCollection(
    MetricsModelMixin("user_asset_tag_collection"), models.Model
):
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    tags = models.ManyToManyField(Tag, blank=True)
    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "{} - {}".format(self.asset, self.user)


class TranscriptionManager(models.Manager):
    def review_actions(self, start, end=None):
        q_accepted = Q(accepted__gte=start)
        q_rejected = Q(rejected__gte=start)
        if end is not None:
            q_accepted &= Q(accepted__lte=end)
            q_rejected &= Q(rejected__lte=end)
        return self.filter(q_accepted | q_rejected)

    def recent_review_actions(self, days=1):
        START = timezone.now() - datetime.timedelta(days=days)
        return self.review_actions(START)

    def review_incidents(self, start=ONE_DAY_AGO):
        user_incident_count = []
        recent_accepts = self.filter(
            accepted__gte=start,
            reviewed_by__is_superuser=False,
            reviewed_by__is_staff=False,
        )
        user_ids = set(
            recent_accepts.order_by("reviewed_by").values_list("reviewed_by", flat=True)
        )

        for user_id in user_ids:
            user = ConcordiaUser.objects.get(id=user_id)
            incident_count = user.review_incidents(recent_accepts)
            if incident_count > 0:
                accept_count = Transcription.objects.filter(
                    reviewed_by=user, accepted__isnull=False
                ).count()
                user_incident_count.append(
                    (user.id, user.username, incident_count, accept_count)
                )

        return user_incident_count

    def recent_transcriptions(self, start=ONE_DAY_AGO):
        return self.get_queryset().filter(
            submitted__gte=start, user__is_superuser=False, user__is_staff=False
        )

    def transcribe_incidents(self, start=ONE_DAY_AGO):
        user_incident_count = []
        transcriptions = self.recent_transcriptions(start)
        user_ids = (
            transcriptions.order_by("user")
            .distinct("user")
            .values_list("user", flat=True)
        )

        for user_id in user_ids:
            user = ConcordiaUser.objects.get(id=user_id)
            incident_count = user.transcribe_incidents(transcriptions)
            if incident_count > 0:
                transcribe_count = Transcription.objects.filter(user=user).count()
                user_incident_count.append(
                    (
                        user.id,
                        user.username,
                        incident_count,
                        transcribe_count,
                    )
                )

        return user_incident_count


class Transcription(MetricsModelMixin("transcription"), models.Model):
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    supersedes = models.ForeignKey(
        "self",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        help_text="A previous transcription record which is replaced by this one",
        related_name="superseded_by",
    )

    submitted = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Timestamp when the creator submitted this for review",
    )

    # Review tracking:
    accepted = models.DateTimeField(blank=True, null=True)
    rejected = models.DateTimeField(blank=True, null=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="transcription_reviewers",
    )

    text = models.TextField(blank=True)

    # ocr tracking
    ocr_generated = models.BooleanField(
        default=False,
        help_text="Flags transcription as generated directly by OCR",
    )
    ocr_originated = models.BooleanField(
        default=False,
        help_text="Flags transcription as originated from an OCR transcription",
    )

    rolled_back = models.BooleanField(
        default=False,
        help_text="Flags transcription as being the result of a rollback (undo)",
    )
    rolled_forward = models.BooleanField(
        default=False,
        help_text="Flags transcription as being the result of a rollforward (redo)",
    )
    source = models.ForeignKey(
        "self",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        help_text="The transcription source for the roll back or roll forward",
        related_name="source_of",
    )

    objects = TranscriptionManager()

    class Meta:
        indexes = [
            models.Index(fields=["asset", "user"]),
        ]

    def __str__(self):
        return f"Transcription #{self.pk}"

    def campaign_slug(self):
        return self.asset.item.project.campaign.slug

    def clean(self):
        if (
            self.user
            and self.reviewed_by
            and self.user == self.reviewed_by
            and self.accepted
        ):
            raise ValidationError("Transcriptions cannot be self-accepted")
        if self.accepted and self.rejected:
            raise ValidationError("Transcriptions cannot be both accepted and rejected")
        return super().clean()

    @property
    def status(self):
        if self.accepted:
            return TranscriptionStatus.CHOICE_MAP[TranscriptionStatus.COMPLETED]
        elif self.submitted and not self.rejected:
            return TranscriptionStatus.CHOICE_MAP[TranscriptionStatus.SUBMITTED]
        else:
            return TranscriptionStatus.CHOICE_MAP[TranscriptionStatus.IN_PROGRESS]


def update_userprofileactivity_table(user, campaign_id, field, increment=1):
    """
    Update per-user activity counters for a campaign and the user's profile.

    This function updates or creates a ``UserProfileActivity`` row for the given
    user and campaign, adjusts the requested counter field by ``increment``,
    and recalculates the number of distinct assets the user has contributed to
    in that campaign. It also updates the corresponding ``UserProfile`` record
    to keep global counters in sync.

    Args:
        user: The Django user whose activity should be updated.
        campaign_id: Primary key of the campaign to update activity for.
        field: Name of the integer field to increment (for example,
            ``"transcribe_count"`` or ``"review_count"``).
        increment: Amount to add to the chosen field. Defaults to ``1``.

    """
    structured_logger.info(
        "Updating user profile activity table.",
        event_code="userprofileactivity_update_start",
        user=user,
        campaign_id=campaign_id,
        activity_field=field,
        increment=increment,
    )
    user_profile_activity, created = UserProfileActivity.objects.get_or_create(
        user=user,
        campaign_id=campaign_id,
    )
    if created:
        value = increment
        structured_logger.info(
            "Created new UserProfileActivity object",
            event_code="userprofileactivity_created",
            user=user,
            campaign_id=campaign_id,
        )

    else:
        value = F(field) + increment
    setattr(user_profile_activity, field, value)
    q = Q(transcription__user=user) | Q(transcription__reviewed_by=user)
    user_profile_activity.asset_count = (
        Asset.objects.filter(q)
        .filter(item__project__campaign=campaign_id)
        .distinct()
        .count()
    )
    user_profile_activity.save()
    structured_logger.info(
        "Saved UserProfileActivity.",
        event_code="userprofileactivity_saved",
        user=user,
        campaign_id=campaign_id,
        updated_field=field,
    )
    if hasattr(user, "profile"):
        profile = user.profile
        value = F(field) + increment
    else:
        profile = UserProfile.objects.create(user=user)
        value = increment
        structured_logger.info(
            "Created new UserProfile OBJECT",
            event_code="userprofile_created",
            user=user,
        )

    setattr(profile, field, value)
    profile.save()
    structured_logger.info(
        "Saved UserProfile",
        event_code="userprofile_saved",
        user=user,
        updated_field=field,
    )


def _update_useractivity_cache(user_id, campaign_id, attr_name):
    """
    Update the in-memory cache of user activity for a campaign.

    The cache stores a mapping of ``user_id`` to a tuple
    ``(transcribe_count, review_count)`` for each campaign. This helper
    increments the requested attribute and persists the updated mapping.

    Args:
        user_id: ID of the user whose cached counters should be updated.
        campaign_id: ID of the related campaign.
        attr_name: Name of the activity type to increment, either
            ``"transcribe"`` or ``"review"``.
    """
    key = f"userprofileactivity_{campaign_id}"
    updates = cache.get(key, {})
    transcribe_count, review_count = updates.get(user_id, (0, 0))
    if attr_name == "transcribe":
        transcribe_count += 1
    else:
        review_count += 1
    updates[user_id] = (transcribe_count, review_count)
    cache.set(key, updates, timeout=None)
    structured_logger.info(
        "Updated user activity cache",
        event_code="useractivity_cache_updated",
        user_id=user_id,
        campaign_id=campaign_id,
        updated_field=attr_name,
        new_transcribe_count=transcribe_count,
        new_review_count=review_count,
    )


class AssetTranscriptionReservation(models.Model):
    """
    Record a user's reservation to transcribe a particular asset.

    The reservation token encodes both a short reservation identifier and the
    user information. Convenience methods slice the stored token to return
    each component.
    """

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)
    reservation_token = models.CharField(max_length=50)

    created_on = models.DateTimeField(editable=False, auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)
    tombstoned = models.BooleanField(default=False, blank=True, null=True)

    def get_token(self):
        return self.reservation_token[:44]

    def get_user(self):
        return self.reservation_token[44:]


class SimplePage(models.Model):
    """
    Simple, CMS-like content page addressable by a URL path.

    These records back lightweight informational pages that can be edited
    via the Django admin instead of being hard-coded in templates.
    """

    created_on = models.DateTimeField(editable=False, auto_now_add=True)
    updated_on = models.DateTimeField(editable=False, auto_now=True)

    path = models.CharField(
        max_length=255,
        help_text="URL path where this page will be accessible from",
        validators=[RegexValidator(r"^/.+/$")],
    )

    title = models.CharField(max_length=200)

    body = models.TextField(blank=True, null=True)

    def __str__(self):
        return f"SimplePage: {self.path}"


class Banner(models.Model):
    """
    Site-wide banner for alerts or announcements.

    Banners can link out to supporting pages and use a limited set of
    alert-style color classes.
    """

    created_on = models.DateTimeField(editable=False, auto_now_add=True)
    updated_on = models.DateTimeField(editable=False, auto_now=True)

    slug = models.SlugField(max_length=80, unique=True, allow_unicode=True)
    text = models.CharField(max_length=255)
    link = models.CharField(max_length=255, blank=True, null=True)
    open_in_new_window_tab = models.BooleanField(default=True, blank=True)
    active = models.BooleanField(default=False, blank=True)
    DANGER = "DANGER"
    INFO = "INFO"
    SUCCESS = "SUCCESS"
    WARN = "WARN"
    ALERT_STATUS_CHOICES = [
        ("DANGER", "Red"),
        ("INFO", "Blue"),
        ("SUCCESS", "Green"),
        ("WARNING", "Grey"),
    ]
    alert_status = models.CharField(
        max_length=7,
        choices=ALERT_STATUS_CHOICES,
        default=SUCCESS,
        verbose_name="Color",
    )

    def __str__(self):
        return f"Banner: {self.slug}"

    def alert_class(self):
        return "alert-" + self.alert_status.lower()

    def btn_class(self):
        return "btn-" + self.alert_status.lower()


class CarouselSlide(models.Model):
    """
    Configurable slide for the homepage carousel.

    Each slide can show an image, text overlay, and call-to-action URL, with
    simple ordering and publication controls.
    """

    objects = PublicationQuerySet.as_manager()

    created_on = models.DateTimeField(editable=False, auto_now_add=True)
    updated_on = models.DateTimeField(editable=False, auto_now=True)

    ordering = models.IntegerField(
        default=0, help_text="Sort order: lower values will be listed first"
    )
    published = models.BooleanField(default=False, blank=True)

    overlay_position = models.CharField(max_length=5, choices=OverlayPosition.CHOICES)

    headline = models.CharField(max_length=255, blank=False)
    body = models.TextField(blank=True)
    image_alt_text = models.TextField(blank=True)

    carousel_image = models.ImageField(
        upload_to="carousel-slides", blank=True, null=True
    )

    lets_go_url = models.CharField(max_length=255)

    def __str__(self):
        return f"CarouselSlide: {self.headline}"


class SiteReportManager(models.Manager):
    """
    Manager providing series-aware helpers for SiteReport.

    A "series" is the set of SiteReport rows that belong to the same logical
    reporting stream:

      - Site-wide TOTAL:          report_name=TOTAL, campaign=None, topic=None
      - Site-wide RETIRED_TOTAL:  report_name=RETIRED_TOTAL
      - Per-campaign:             campaign=<campaign>, topic=None
      - Per-topic:                topic=<topic>, campaign=None

    These helpers avoid duplicating series filtering logic in tasks.
    """

    def _series_filter(
        self,
        *,
        report_name: Optional[str] = None,
        campaign: Optional["Campaign"] = None,
        topic: Optional["Topic"] = None,
    ) -> Q:
        """
        Build a Q filter for a single SiteReport series based on the inputs.

        Args:
            report_name: One of the SiteReport.ReportName values for site-wide
                series (TOTAL, RETIRED_TOTAL). Ignored for per-campaign/topic.
            campaign: Campaign instance for per-campaign series.
            topic: Topic instance for per-topic series.

        Returns:
            Q: A Django Q object representing the series filter.
        """
        if campaign is not None:
            return Q(campaign=campaign, topic__isnull=True)
        if topic is not None:
            return Q(topic=topic, campaign__isnull=True)
        if report_name == SiteReport.ReportName.TOTAL:
            return Q(
                report_name=SiteReport.ReportName.TOTAL,
                campaign__isnull=True,
                topic__isnull=True,
            )
        if report_name == SiteReport.ReportName.RETIRED_TOTAL:
            return Q(report_name=SiteReport.ReportName.RETIRED_TOTAL)
        # Fallback: no rows (prevents accidental wide queries)
        return Q(pk__in=[])  # pragma: no cover

    def previous_in_series(
        self,
        *,
        report_name: Optional[str] = None,
        campaign: Optional["Campaign"] = None,
        topic: Optional["Topic"] = None,
        before: Optional[datetime.datetime] = None,
    ) -> Optional["SiteReport"]:
        """
        Return the latest SiteReport in the same series strictly before 'before'.

        Args:
            report_name: Series selector for site-wide reports (TOTAL/RETIRED_TOTAL).
            campaign: Series selector for per-campaign reports.
            topic: Series selector for per-topic reports.
            before: A timezone-aware datetime; defaults to now() if omitted.

        Returns:
            SiteReport or None: The most recent prior report in the series.
        """
        if before is None:
            before = timezone.now()
        q = self._series_filter(report_name=report_name, campaign=campaign, topic=topic)
        return (
            self.filter(q, created_on__lt=before).order_by("-created_on", "-pk").first()
        )

    def series_filter_for_instance(self, instance: "SiteReport") -> Q:
        """
        Build a Q filter that selects the same logical 'series' as the given
        SiteReport instance (site-wide TOTAL, RETIRED_TOTAL,
        per-campaign, or per-topic).
        """
        if instance.campaign_id is not None:
            return Q(campaign=instance.campaign, topic__isnull=True)
        if instance.topic_id is not None:
            return Q(topic=instance.topic, campaign__isnull=True)
        if instance.report_name == SiteReport.ReportName.TOTAL:
            return Q(
                report_name=SiteReport.ReportName.TOTAL,
                campaign__isnull=True,
                topic__isnull=True,
            )
        if instance.report_name == SiteReport.ReportName.RETIRED_TOTAL:
            return Q(report_name=SiteReport.ReportName.RETIRED_TOTAL)
        return Q(pk__in=[])

    def previous_for_instance(self, instance: "SiteReport") -> "SiteReport | None":
        """
        Return the previous SiteReport within the same series (strictly earlier).
        """
        q = self.series_filter_for_instance(instance)
        return (
            self.filter(q, created_on__lt=instance.created_on)
            .order_by("-created_on", "-pk")
            .first()
        )

    def next_for_instance(self, instance: "SiteReport") -> "SiteReport | None":
        """
        Return the next SiteReport within the same series (strictly later).
        """
        q = self.series_filter_for_instance(instance)
        return (
            self.filter(q, created_on__gt=instance.created_on)
            .order_by("created_on", "pk")
            .first()
        )

    def last_on_or_before_date_for_series(
        self,
        *,
        report_name: Optional[str] = None,
        campaign: Optional["Campaign"] = None,
        topic: Optional["Topic"] = None,
        on_or_before_date: datetime.date,
    ) -> Optional["SiteReport"]:
        """
        Return the latest SiteReport within the series with
        created_on.date() <= on_or_before_date.
        """
        q = self._series_filter(report_name=report_name, campaign=campaign, topic=topic)
        return (
            self.filter(q, created_on__date__lte=on_or_before_date)
            .order_by("-created_on", "-pk")
            .first()
        )

    def first_on_or_after_date_for_series(
        self,
        *,
        report_name: Optional[str] = None,
        campaign: Optional["Campaign"] = None,
        topic: Optional["Topic"] = None,
        on_or_after_date: datetime.date,
        on_or_before_date: Optional[datetime.date] = None,
    ) -> Optional["SiteReport"]:
        """
        Return the earliest SiteReport within the series with
        created_on.date() >= on_or_after_date (and optionally
        <= on_or_before_date).
        """
        q = self._series_filter(report_name=report_name, campaign=campaign, topic=topic)
        filters = {"created_on__date__gte": on_or_after_date}
        if on_or_before_date is not None:
            filters["created_on__date__lte"] = on_or_before_date
        return self.filter(q, **filters).order_by("created_on", "pk").first()

    def sum_assets_started_for_series_between_dates(
        self,
        *,
        report_name: str,
        start_date: datetime.date,
        end_date: datetime.date,
    ) -> int:
        """
        Sum `assets_started` for a site-wide series
        (TOTAL or RETIRED_TOTAL) inclusive of both dates.
        Treat NULLs as zeros.
        """
        agg = self.filter(
            report_name=report_name,
            campaign__isnull=True,
            topic__isnull=True,
            created_on__date__gte=start_date,
            created_on__date__lte=end_date,
        ).aggregate(total=Sum("assets_started"))
        return int(agg["total"] or 0)


class SiteReport(models.Model):
    class ReportName(models.TextChoices):
        TOTAL = "Active and completed campaigns", "Active and completed campaigns"
        RETIRED_TOTAL = "Retired campaigns", "Retired campaigns"

    created_on = models.DateTimeField(auto_now_add=True)
    report_name = models.CharField(
        max_length=80, blank=True, default="", choices=ReportName.choices
    )
    campaign = models.ForeignKey(
        Campaign, on_delete=models.SET_NULL, blank=True, null=True
    )
    topic = models.ForeignKey(Topic, on_delete=models.SET_NULL, blank=True, null=True)
    assets_total = models.IntegerField(blank=True, null=True)
    assets_published = models.IntegerField(blank=True, null=True)
    assets_not_started = models.IntegerField(blank=True, null=True)
    assets_in_progress = models.IntegerField(blank=True, null=True)
    assets_waiting_review = models.IntegerField(blank=True, null=True)
    assets_completed = models.IntegerField(blank=True, null=True)
    assets_unpublished = models.IntegerField(blank=True, null=True)
    assets_started = models.IntegerField(blank=True, null=True)
    items_published = models.IntegerField(blank=True, null=True)
    items_unpublished = models.IntegerField(blank=True, null=True)
    projects_published = models.IntegerField(blank=True, null=True)
    projects_unpublished = models.IntegerField(blank=True, null=True)
    anonymous_transcriptions = models.IntegerField(blank=True, null=True)
    transcriptions_saved = models.IntegerField(blank=True, null=True)
    daily_review_actions = models.IntegerField(blank=True, null=True)
    distinct_tags = models.IntegerField(blank=True, null=True)
    tag_uses = models.IntegerField(blank=True, null=True)
    campaigns_published = models.IntegerField(blank=True, null=True)
    campaigns_unpublished = models.IntegerField(blank=True, null=True)
    users_registered = models.IntegerField(blank=True, null=True)
    users_activated = models.IntegerField(blank=True, null=True)
    registered_contributors = models.IntegerField(blank=True, null=True)
    daily_active_users = models.IntegerField(blank=True, null=True)

    objects = SiteReportManager()

    class Meta:
        ordering = ("-created_on",)
        get_latest_by = "created_on"

    # We have several places where these are exported as CSV/Excel. By default
    # the ORM will be told to retrieve these fields & lookups:
    DEFAULT_EXPORT_FIELDNAMES = [
        "created_on",
        "report_name",
        "campaign__title",
        "topic__title",
        "assets_total",
        "assets_published",
        "assets_not_started",
        "assets_in_progress",
        "assets_waiting_review",
        "assets_completed",
        "assets_unpublished",
        "assets_started",
        "items_published",
        "items_unpublished",
        "projects_published",
        "projects_unpublished",
        "anonymous_transcriptions",
        "transcriptions_saved",
        "daily_review_actions",
        "distinct_tags",
        "tag_uses",
        "campaigns_published",
        "campaigns_unpublished",
        "users_registered",
        "users_activated",
        "registered_contributors",
        "daily_active_users",
    ]

    @staticmethod
    def calculate_assets_started(
        *,
        previous_assets_total: Optional[int],
        previous_assets_not_started: Optional[int],
        current_assets_total: Optional[int],
        current_assets_not_started: Optional[int],
    ) -> int:
        """
        Calculate the daily "assets started" value between two reports.

        Let, for each snapshot:
            total_prev = previous_assets_total
            ns_prev    = previous_assets_not_started
            total_cur  = current_assets_total
            ns_cur     = current_assets_not_started
            started_prev = max(0, total_prev - ns_prev)
            started_cur  = max(0, total_cur - ns_cur)

        Then:
            assets_started = max(0, started_cur - started_prev)

        This treats "started" as any asset that is in progress, waiting review,
        or completed, regardless of published/unpublished status. Using
        assets_total and assets_not_started makes the metric insensitive to
        publish/unpublish changes: moving assets between published and
        unpublished does not affect assets_started as long as their not-started
        status and total count remain consistent.

        All None inputs are treated as zero. The final result is floored at
        zero to avoid negative values that can arise from administrative
        actions such as deleting assets that were already started.
        """
        total_prev = int(previous_assets_total or 0)
        ns_prev = int(previous_assets_not_started or 0)
        total_cur = int(current_assets_total or 0)
        ns_cur = int(current_assets_not_started or 0)

        started_prev = max(0, total_prev - ns_prev)
        started_cur = max(0, total_cur - ns_cur)

        return max(0, started_cur - started_prev)

    def previous_in_series(self) -> "SiteReport | None":
        """
        Return the previous SiteReport within this object's series.
        """
        return SiteReport.objects.previous_for_instance(self)

    def next_in_series(self) -> "SiteReport | None":
        """
        Return the next SiteReport within this object's series.
        """
        return SiteReport.objects.next_for_instance(self)

    def to_debug_dict(self) -> dict:
        """
        Return a JSON-serializable dictionary of this site report suitable for
        copy/paste debugging. Includes core identifiers, related object info
        (if available), and all numeric counters.

        Related objects are expanded into small dicts with common attributes
        when present (id, title, slug, status). Missing attributes are omitted.
        """
        data: dict = {
            "id": self.id,
            "created_on": self.created_on,
            "report_name": self.report_name,
        }

        if self.campaign_id:
            campaign_info = {"id": self.campaign_id}
            for attr in ("title", "slug", "status"):
                value = getattr(self.campaign, attr, None)
                if value is not None:
                    campaign_info[attr] = value
            data["campaign"] = campaign_info

        if self.topic_id:
            topic_info = {"id": self.topic_id}
            for attr in ("title", "slug"):
                value = getattr(self.topic, attr, None)
                if value is not None:
                    topic_info[attr] = value
            data["topic"] = topic_info

        # Numeric counters (explicit list to keep ordering predictable)
        counters = {
            "assets_total": self.assets_total,
            "assets_published": self.assets_published,
            "assets_not_started": self.assets_not_started,
            "assets_in_progress": self.assets_in_progress,
            "assets_waiting_review": self.assets_waiting_review,
            "assets_completed": self.assets_completed,
            "assets_unpublished": self.assets_unpublished,
            "assets_started": self.assets_started,
            "items_published": self.items_published,
            "items_unpublished": self.items_unpublished,
            "projects_published": self.projects_published,
            "projects_unpublished": self.projects_unpublished,
            "anonymous_transcriptions": self.anonymous_transcriptions,
            "transcriptions_saved": self.transcriptions_saved,
            "daily_review_actions": self.daily_review_actions,
            "distinct_tags": self.distinct_tags,
            "tag_uses": self.tag_uses,
            "campaigns_published": self.campaigns_published,
            "campaigns_unpublished": self.campaigns_unpublished,
            "users_registered": self.users_registered,
            "users_activated": self.users_activated,
            "registered_contributors": self.registered_contributors,
            "daily_active_users": self.daily_active_users,
        }
        data["counters"] = counters
        return data

    def to_debug_json(self) -> str:
        """
        Return a pretty-printed JSON string of `to_debug_dict()` with ISO
        datetimes.
        """
        return json.dumps(
            self.to_debug_dict(), cls=DjangoJSONEncoder, indent=2, sort_keys=True
        )


class KeyMetricsReport(models.Model):
    """
    Site-wide Key Metrics report persisted for three period types:

    - MONTHLY: per calendar month (with special handling for the very first
      month)
    - QUARTERLY: fiscal quarter rollup (Q1=Oct-Dec, Q2=Jan-Mar, Q3=Apr-Jun,
      Q4=Jul-Sep)
    - FISCAL_YEAR: fiscal year rollup (Oct 1 - Sep 30)

    Monthly numbers are computed from SiteReport as follows:

    - For cumulative counters (for example, assets_published, assets_completed,
      transcriptions_saved, users_activated, anonymous_transcriptions,
      tag_uses): the monthly value is the non-negative difference between the
      combined site-wide TOTAL + RETIRED_TOTAL values at the end of the month
      and the baseline snapshot. Baseline is the latest snapshot strictly
      before the first day of the month; if none exists, baseline is the first
      snapshot within the month (yielding the delta within that month).
    - For assets_started: the monthly value is the sum of the daily
      ``assets_started`` field across the month for the TOTAL and
      RETIRED_TOTAL site-wide series.

    Quarterly and fiscal-year numbers are rollups from the monthly rows:

    - For count metrics: sum of the months in the period.
    - For avg_visit_seconds: arithmetic mean of the months that have a value.
      If no month has a value, the rollup is NULL.

    Manual fields are stored here too so CMs can edit them in the admin and
    have them included when exporting CSVs. If unset they remain NULL and are
    rendered as empty strings in exports. Manual fields only roll up if at
    least one of the rolled up reports' value is not NULL, so manual values in
    "higher" reports will not be set to NULL if none of the "lower" reports
    have values. This allows manual values to be set only in quarterly and/or
    yearly reports instead of every month.
    """

    class PeriodType(models.TextChoices):
        MONTHLY = "MONTHLY", "Monthly"
        QUARTERLY = "QUARTERLY", "Quarterly"
        FISCAL_YEAR = "FISCAL_YEAR", "Fiscal year"

    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    period_type = models.CharField(max_length=20, choices=PeriodType.choices)
    period_start = models.DateField()  # inclusive
    period_end = models.DateField()  # inclusive

    fiscal_year = models.IntegerField()
    fiscal_quarter = models.IntegerField(blank=True, null=True)  # 1..4 for quarters
    month = models.IntegerField(blank=True, null=True)  # 1..12 for monthly

    # Derived from SiteReport metrics
    assets_published = models.IntegerField(blank=True, null=True)
    assets_started = models.IntegerField(blank=True, null=True)
    assets_completed = models.IntegerField(blank=True, null=True)
    users_activated = models.IntegerField(blank=True, null=True)
    anonymous_transcriptions = models.IntegerField(blank=True, null=True)
    transcriptions_saved = models.IntegerField(blank=True, null=True)
    tag_uses = models.IntegerField(blank=True, null=True)

    # Manual metrics
    crowd_emails_and_libanswers_sent = models.IntegerField(blank=True, null=True)
    crowd_visits = models.IntegerField(blank=True, null=True)
    crowd_page_views = models.IntegerField(blank=True, null=True)
    crowd_unique_visitors = models.IntegerField(blank=True, null=True)
    avg_visit_seconds = models.DecimalField(
        max_digits=8, decimal_places=2, blank=True, null=True
    )
    transcriptions_added_to_loc_gov = models.IntegerField(blank=True, null=True)
    datasets_added_to_loc_gov = models.IntegerField(blank=True, null=True)

    class Meta:
        indexes = [
            models.Index(fields=["period_type", "period_start", "period_end"]),
            models.Index(fields=["period_type", "fiscal_year"]),
            models.Index(fields=["period_type", "fiscal_year", "fiscal_quarter"]),
            models.Index(fields=["period_type", "fiscal_year", "month"]),
        ]
        unique_together = (("period_type", "period_start", "period_end"),)
        ordering = ("period_start", "period_end", "period_type")

    CSV_METRIC_COLUMNS: tuple[tuple[str, str], ...] = (
        # Derived metrics (from SiteReport)
        ("assets_published", "Assets published"),
        ("assets_started", "Assets started"),
        ("assets_completed", "Assets completed"),
        ("users_activated", "User accounts activated"),
        ("anonymous_transcriptions", "Anonymous transcriptions"),
        ("transcriptions_saved", "Transcriptions saved"),
        ("tag_uses", "Tag uses"),
        # Manual metrics
        ("crowd_emails_and_libanswers_sent", "Crowd emails & LibAnswers sent"),
        ("crowd_visits", "Crowd.loc.gov visits"),
        ("crowd_page_views", "Crowd.loc.gov page views"),
        ("crowd_unique_visitors", "Crowd.loc.gov unique visitors"),
        ("avg_visit_seconds", "Avg. crowd.loc.gov visit (in seconds)"),
        ("transcriptions_added_to_loc_gov", "Transcriptions added to loc.gov"),
        ("datasets_added_to_loc_gov", "Datasets added to loc.gov"),
    )

    MANUAL_FIELDS: tuple[str, ...] = (
        "crowd_emails_and_libanswers_sent",
        "crowd_visits",
        "crowd_page_views",
        "crowd_unique_visitors",
        "avg_visit_seconds",
        "transcriptions_added_to_loc_gov",
        "datasets_added_to_loc_gov",
    )

    CALCULATED_FIELDS: tuple[str, ...] = (
        "assets_published",
        "assets_started",
        "assets_completed",
        "users_activated",
        "anonymous_transcriptions",
        "transcriptions_saved",
        "tag_uses",
    )

    def __str__(self) -> str:
        """
        Return a human-friendly name for the report.

        Formats:
        - Fiscal year: ``"FY2024 Report"``
        - Quarter: ``"FY2023 Q2 Report"``
        - Monthly: ``"FY2022M06 Report (June 2022)"``
        """
        if self.period_type == self.PeriodType.FISCAL_YEAR:
            return f"FY{self.fiscal_year} Report"

        if self.period_type == self.PeriodType.QUARTERLY and self.fiscal_quarter:
            return f"FY{self.fiscal_year} Q{self.fiscal_quarter} Report"

        if self.period_type == self.PeriodType.MONTHLY and self.month:
            # Calendar year for this month within the fiscal year
            calendar_year = (
                self.fiscal_year - 1 if self.month >= 10 else self.fiscal_year
            )
            month_name = calendar.month_name[self.month]
            return (
                f"FY{self.fiscal_year}M{self.month:02d} Report "
                f"({month_name} {calendar_year})"
            )

        # Fallback if fields are incomplete
        return (
            "KeyMetricsReport "
            f"{self.period_type} {self.period_start}-{self.period_end}"
        )

    @staticmethod
    def get_fiscal_year_for_date(d: datetime.date) -> int:
        """Return the fiscal year for a date (Oct 1-Sep 30)."""
        return d.year + 1 if d.month >= 10 else d.year

    @staticmethod
    def get_fiscal_quarter_for_date(d: datetime.date) -> int:
        """Return the fiscal quarter for a date (Q1=Oct-Dec, ..., Q4=Jul-Sep)."""
        if 10 <= d.month <= 12:
            return 1
        if 1 <= d.month <= 3:
            return 2
        if 4 <= d.month <= 6:
            return 3
        return 4

    @staticmethod
    def month_bounds(d: datetime.date) -> tuple[datetime.date, datetime.date]:
        """Return (first_day, last_day) for the month containing d, in local time."""
        first = d.replace(day=1)
        if first.month == 12:
            next_month_first = first.replace(year=first.year + 1, month=1, day=1)
        else:
            next_month_first = first.replace(month=first.month + 1, day=1)
        last = next_month_first - datetime.timedelta(days=1)
        return first, last

    @classmethod
    def _monthly_from_sitereports(
        cls, *, month_start: datetime.date, month_end: datetime.date
    ) -> dict[str, int | Decimal | None]:
        """
        Compute monthly site-wide metrics from SiteReport.

        The month is defined by [month_start, month_end]. Snapshot-delta
        metrics are computed as the non-negative difference between:

        ``(total_eom + retired_eom)`` and
        ``(total_baseline + retired_baseline)``

        where baseline is the latest snapshot strictly before month_start. If
        none exists, baseline is the first snapshot within the month.

        assets_started is computed as the sum of daily ``assets_started``
        across the month for TOTAL + RETIRED_TOTAL.
        """
        # Identify the current (EOM) snapshots by series
        total_eom = SiteReport.objects.last_on_or_before_date_for_series(
            report_name=SiteReport.ReportName.TOTAL,
            on_or_before_date=month_end,
        )
        retired_eom = SiteReport.objects.last_on_or_before_date_for_series(
            report_name=SiteReport.ReportName.RETIRED_TOTAL,
            on_or_before_date=month_end,
        )

        # If there is literally no snapshot by month_end for both series,
        # we cannot produce a month.
        if total_eom is None and retired_eom is None:
            return {}

        # Find baselines (strictly before the month start). If missing, fall back
        # to the first snapshot within the month.
        total_baseline = SiteReport.objects.previous_in_series(
            report_name=SiteReport.ReportName.TOTAL,
            before=datetime.datetime.combine(
                month_start, datetime.time.min, tzinfo=timezone.get_current_timezone()
            ),
        )
        if total_baseline is None and total_eom is not None:
            total_baseline = SiteReport.objects.first_on_or_after_date_for_series(
                report_name=SiteReport.ReportName.TOTAL,
                on_or_after_date=month_start,
                on_or_before_date=month_end,
            )

        retired_baseline = SiteReport.objects.previous_in_series(
            report_name=SiteReport.ReportName.RETIRED_TOTAL,
            before=datetime.datetime.combine(
                month_start, datetime.time.min, tzinfo=timezone.get_current_timezone()
            ),
        )
        if retired_baseline is None and retired_eom is not None:
            retired_baseline = SiteReport.objects.first_on_or_after_date_for_series(
                report_name=SiteReport.ReportName.RETIRED_TOTAL,
                on_or_after_date=month_start,
                on_or_before_date=month_end,
            )

        def val(obj: Optional[SiteReport], field: str) -> int:
            """
            Safely extract an integer field from a SiteReport.

            Missing objects or missing fields are treated as zero.
            """
            if obj is None:
                return 0
            return int(getattr(obj, field, 0) or 0)

        def delta(field: str) -> int:
            cur_total = val(total_eom, field) + val(retired_eom, field)
            base_total = val(total_baseline, field) + val(retired_baseline, field)
            return max(0, cur_total - base_total)

        # Snapshot-delta fields
        assets_published = delta("assets_published")
        assets_completed = delta("assets_completed")
        users_activated = delta("users_activated")
        anonymous_transcriptions = delta("anonymous_transcriptions")
        transcriptions_saved = delta("transcriptions_saved")
        tag_uses = delta("tag_uses")

        # assets_started is the sum across the month for TOTAL and RETIRED_TOTAL
        total_started = SiteReport.objects.sum_assets_started_for_series_between_dates(
            report_name=SiteReport.ReportName.TOTAL,
            start_date=month_start,
            end_date=month_end,
        )
        retired_started = (
            SiteReport.objects.sum_assets_started_for_series_between_dates(
                report_name=SiteReport.ReportName.RETIRED_TOTAL,
                start_date=month_start,
                end_date=month_end,
            )
        )
        assets_started = int(total_started + retired_started)

        return {
            "assets_published": assets_published,
            "assets_started": assets_started,
            "assets_completed": assets_completed,
            "users_activated": users_activated,
            "anonymous_transcriptions": anonymous_transcriptions,
            "transcriptions_saved": transcriptions_saved,
            "tag_uses": tag_uses,
        }

    @classmethod
    def upsert_month(cls, *, year: int, month: int) -> Optional["KeyMetricsReport"]:
        """
        Create or update the MONTHLY report for the given (year, month).

        Returns the saved instance, or None if the month cannot be computed
        (no end-of-month snapshots exist in either series).
        """
        month_start = datetime.date(year, month, 1)
        _, month_end = cls.month_bounds(month_start)

        values = cls._monthly_from_sitereports(
            month_start=month_start, month_end=month_end
        )
        if not values:
            return None  # Nothing computable for this month.

        fiscal_year = cls.get_fiscal_year_for_date(month_end)
        obj, _ = cls.objects.get_or_create(
            period_type=cls.PeriodType.MONTHLY,
            period_start=month_start,
            period_end=month_end,
            defaults={
                "fiscal_year": fiscal_year,
                "fiscal_quarter": cls.get_fiscal_quarter_for_date(month_end),
                "month": month,
            },
        )
        # Update derived fields; keep manual fields as-is.
        for key, value in values.items():
            setattr(obj, key, value)
        obj.fiscal_year = fiscal_year
        obj.fiscal_quarter = cls.get_fiscal_quarter_for_date(month_end)
        obj.month = month
        obj.save()
        return obj

    @classmethod
    def upsert_quarter(
        cls, *, fiscal_year: int, fiscal_quarter: int
    ) -> Optional["KeyMetricsReport"]:
        """
        Create or update the QUARTERLY report by rolling up existing monthly rows.

        If no monthly rows exist for the quarter, returns None. We sum all
        monthly rows present in the quarter; partial quarters are allowed (for
        example, at the very beginning of history).
        """
        if fiscal_quarter not in (1, 2, 3, 4):
            raise ValueError("fiscal_quarter must be 1..4")

        # Determine the calendar months for the fiscal quarter
        if fiscal_quarter == 1:
            month_specs = [
                (fiscal_year - 1, 10),
                (fiscal_year - 1, 11),
                (fiscal_year - 1, 12),
            ]
        elif fiscal_quarter == 2:
            month_specs = [(fiscal_year, 1), (fiscal_year, 2), (fiscal_year, 3)]
        elif fiscal_quarter == 3:
            month_specs = [(fiscal_year, 4), (fiscal_year, 5), (fiscal_year, 6)]
        else:
            month_specs = [(fiscal_year, 7), (fiscal_year, 8), (fiscal_year, 9)]

        monthly_queryset = cls.objects.filter(
            period_type=cls.PeriodType.MONTHLY,
            fiscal_year=fiscal_year,
            month__in=[m for (_, m) in month_specs],
        )
        if not monthly_queryset.exists():
            return None

        rollup_sums = monthly_queryset.aggregate(
            # Derived (always recompute)
            assets_published=Sum("assets_published"),
            assets_started=Sum("assets_started"),
            assets_completed=Sum("assets_completed"),
            users_activated=Sum("users_activated"),
            anonymous_transcriptions=Sum("anonymous_transcriptions"),
            transcriptions_saved=Sum("transcriptions_saved"),
            tag_uses=Sum("tag_uses"),
            # Manual (only set if aggregate is not None)
            crowd_emails_and_libanswers_sent=Sum("crowd_emails_and_libanswers_sent"),
            crowd_visits=Sum("crowd_visits"),
            crowd_page_views=Sum("crowd_page_views"),
            crowd_unique_visitors=Sum("crowd_unique_visitors"),
            datasets_added_to_loc_gov=Sum("datasets_added_to_loc_gov"),
        )
        avg_series = monthly_queryset.exclude(avg_visit_seconds__isnull=True).aggregate(
            avg=Avg("avg_visit_seconds")
        )
        average_visit_seconds = avg_series["avg"]

        # Quarter bounds (full quarter)
        quarter_start = datetime.date(month_specs[0][0], month_specs[0][1], 1)
        _, quarter_end = cls.month_bounds(
            datetime.date(month_specs[-1][0], month_specs[-1][1], 1)
        )

        report, _ = cls.objects.get_or_create(
            period_type=cls.PeriodType.QUARTERLY,
            period_start=quarter_start,
            period_end=quarter_end,
            defaults={
                "fiscal_year": fiscal_year,
                "fiscal_quarter": fiscal_quarter,
            },
        )

        derived_fields = (
            "assets_published",
            "assets_started",
            "assets_completed",
            "users_activated",
            "anonymous_transcriptions",
            "transcriptions_saved",
            "tag_uses",
        )
        for field_name in derived_fields:
            setattr(report, field_name, int(rollup_sums[field_name] or 0))

        manual_fields = (
            "crowd_emails_and_libanswers_sent",
            "crowd_visits",
            "crowd_page_views",
            "crowd_unique_visitors",
            "datasets_added_to_loc_gov",
        )
        for field_name in manual_fields:
            if rollup_sums[field_name] is not None:
                setattr(report, field_name, int(rollup_sums[field_name]))

        if average_visit_seconds is not None:
            report.avg_visit_seconds = average_visit_seconds

        report.fiscal_year = fiscal_year
        report.fiscal_quarter = fiscal_quarter
        report.month = None
        report.save()
        return report

    @classmethod
    def upsert_fiscal_year(cls, *, fiscal_year: int) -> Optional["KeyMetricsReport"]:
        """
        Create or update the FISCAL_YEAR report by rolling up monthly rows.

        Returns None if no monthly rows exist for the fiscal year.
        """
        monthly_qs = cls.objects.filter(
            period_type=cls.PeriodType.MONTHLY, fiscal_year=fiscal_year
        )
        if not monthly_qs.exists():
            return None

        sums = monthly_qs.aggregate(
            # Derived (always recompute)
            assets_published=Sum("assets_published"),
            assets_started=Sum("assets_started"),
            assets_completed=Sum("assets_completed"),
            users_activated=Sum("users_activated"),
            anonymous_transcriptions=Sum("anonymous_transcriptions"),
            transcriptions_saved=Sum("transcriptions_saved"),
            tag_uses=Sum("tag_uses"),
            # Manual (only set if aggregate is not None)
            crowd_emails_and_libanswers_sent=Sum("crowd_emails_and_libanswers_sent"),
            crowd_visits=Sum("crowd_visits"),
            crowd_page_views=Sum("crowd_page_views"),
            crowd_unique_visitors=Sum("crowd_unique_visitors"),
            datasets_added_to_loc_gov=Sum("datasets_added_to_loc_gov"),
        )
        avg_series = monthly_qs.exclude(avg_visit_seconds__isnull=True).aggregate(
            avg=Avg("avg_visit_seconds")
        )
        avg_visit_seconds = avg_series["avg"]

        # FY period bounds: Oct 1 .. Sep 30
        start = datetime.date(fiscal_year - 1, 10, 1)
        end = datetime.date(fiscal_year, 9, 30)

        obj, _ = cls.objects.get_or_create(
            period_type=cls.PeriodType.FISCAL_YEAR,
            period_start=start,
            period_end=end,
            defaults={"fiscal_year": fiscal_year},
        )

        derived_fields = (
            "assets_published",
            "assets_started",
            "assets_completed",
            "users_activated",
            "anonymous_transcriptions",
            "transcriptions_saved",
            "tag_uses",
        )
        for field in derived_fields:
            setattr(obj, field, int(sums[field] or 0))

        manual_fields = (
            "crowd_emails_and_libanswers_sent",
            "crowd_visits",
            "crowd_page_views",
            "crowd_unique_visitors",
            "datasets_added_to_loc_gov",
        )
        for field in manual_fields:
            if sums[field] is not None:
                setattr(obj, field, int(sums[field]))

        if avg_visit_seconds is not None:
            obj.avg_visit_seconds = avg_visit_seconds

        obj.fiscal_year = fiscal_year
        obj.fiscal_quarter = None
        obj.month = None
        obj.save()
        return obj

    def csv_filename(self) -> str:
        """
        Build a descriptive filename for this report CSV.
        """
        if self.period_type == self.PeriodType.MONTHLY:
            return (
                f"key_metrics_monthly_fy{self.fiscal_year}_"
                f"m{self.month:02d}_{self.period_start}_{self.period_end}.csv"
            )
        if self.period_type == self.PeriodType.QUARTERLY:
            return (
                f"key_metrics_quarterly_fy{self.fiscal_year}_"
                f"q{self.fiscal_quarter}_{self.period_start}_{self.period_end}.csv"
            )
        # FISCAL_YEAR
        return (
            f"key_metrics_fiscal_year_fy{self.fiscal_year}_"
            f"{self.period_start}_{self.period_end}.csv"
        )

    def _format_value_for_csv(self, field_name: str, value) -> str | int | float:
        """
        Convert model values to CSV-friendly outputs.

        Rules:
        - Calculated numeric fields: default to 0 if NULL.
        - Manual fields: default to empty string if NULL.
        - avg_visit_seconds (Decimal) renders as a string with up to 2 decimals;
          empty string if NULL.
        """
        if field_name in self.MANUAL_FIELDS:
            if value is None:
                return ""
            if field_name == "avg_visit_seconds":
                if isinstance(value, Decimal):
                    quantized = value.quantize(Decimal("0.01"))
                    return f"{quantized}"
                return f"{value}"
            return int(value)
        if field_name in self.CALCULATED_FIELDS:
            return int(value or 0)
        # Should not be reached (we only export metrics), but be safe.
        return "" if value is None else value

    def _calendar_year_for_month_in_fy(self, month: int, fiscal_year: int) -> int:
        """
        Return the calendar year for a month number interpreted in FY context.
        """
        return fiscal_year - 1 if 10 <= month <= 12 else fiscal_year

    def _fy_abbrev(self, fiscal_year: int) -> str:
        """
        Return an "FY##" abbreviation for a fiscal year number.

        Example:
            2024 -> "FY24".
        """
        return f"FY{fiscal_year % 100:02d}"

    def _month_label(self, fiscal_year: int, month: int) -> str:
        """
        Return the month name label (for example, "June").
        """
        return calendar.month_name[month]

    def _format_cell(self, field_name: str, value):
        """
        Format a single cell for CSV using the existing per-field rules.
        """
        return self._format_value_for_csv(field_name, value)

    def _csv_matrix_monthly(self) -> tuple[list[str], list[list[str | int | float]]]:
        """
        Build the CSV header and rows for a MONTHLY report.

        MONTHLY CSV:
        - Headers: ``["Metric", "<Month>"]`` (month name only)
        - Rows: one per metric.
        """
        headers = ["Metric", self._month_label(self.fiscal_year, int(self.month))]

        rows: list[list[str | int | float]] = []
        for field_name, label in self.CSV_METRIC_COLUMNS:
            value = getattr(self, field_name)
            rows.append([label, self._format_cell(field_name, value)])
        return headers, rows

    def _quarter_month_specs(self) -> list[tuple[int, int]]:
        """
        Return [(year, month), ...] for months in this object's quarter.

        Months are interpreted in the fiscal-year (FY) context.
        """
        fy = int(self.fiscal_year)
        fq = int(self.fiscal_quarter)
        if fq == 1:
            return [(fy - 1, 10), (fy - 1, 11), (fy - 1, 12)]
        if fq == 2:
            return [(fy, 1), (fy, 2), (fy, 3)]
        if fq == 3:
            return [(fy, 4), (fy, 5), (fy, 6)]
        return [(fy, 7), (fy, 8), (fy, 9)]

    def _csv_matrix_quarterly(self) -> tuple[list[str], list[list[str | int | float]]]:
        """
        Build the CSV header and rows for a QUARTERLY report.

        QUARTERLY CSV:

        Headers:
            ["Metric", "<M1>", "<M2>", "<M3>", "FY## Q# totals",
             "FY## Lifetime totals"]

        - Month columns include only months that have MONTHLY rows.
        - Month labels are month names only ("June", "September", ...).

        Lifetime for a quarter:
            sum(all prior fiscal-year reports) + sum(quarters in current FY with
            quarter < current quarter). Manual fields are blank if all inputs
            are blank.
        """
        # Which months exist for this quarter?
        specs = self._quarter_month_specs()
        months_in_quarter = [m for (_y, m) in specs]
        monthly_rows = (
            KeyMetricsReport.objects.filter(
                period_type=self.PeriodType.MONTHLY,
                fiscal_year=self.fiscal_year,
                month__in=months_in_quarter,
            )
            .only("fiscal_year", "month", *[f for f, _ in self.CSV_METRIC_COLUMNS])
            .order_by("month")
        )
        month_map: dict[int, KeyMetricsReport] = {r.month: r for r in monthly_rows}
        present_months = [m for m in months_in_quarter if m in month_map]
        month_headers = [self._month_label(self.fiscal_year, m) for m in present_months]

        fy_abbrev = self._fy_abbrev(self.fiscal_year)
        quarter_totals_label = f"{fy_abbrev} Q{int(self.fiscal_quarter)} totals"
        lifetime_totals_label = f"{fy_abbrev} Lifetime totals"

        headers = [
            "Metric",
            *month_headers,
            quarter_totals_label,
            lifetime_totals_label,
        ]

        # Pre-fetch prior FY rows and prior quarters in current FY for lifetime calc
        prior_fy_rows = KeyMetricsReport.objects.filter(
            period_type=self.PeriodType.FISCAL_YEAR,
            fiscal_year__lt=self.fiscal_year,
        ).only(*[f for f, _ in self.CSV_METRIC_COLUMNS])

        prior_quarter_rows = KeyMetricsReport.objects.filter(
            period_type=self.PeriodType.QUARTERLY,
            fiscal_year=self.fiscal_year,
            fiscal_quarter__lt=self.fiscal_quarter,
        ).only(*[f for f, _ in self.CSV_METRIC_COLUMNS])

        rows: list[list[str | int | float]] = []
        for field_name, label in self.CSV_METRIC_COLUMNS:
            # Month cells
            per_month_values: list[str | int | float] = []
            quarter_numeric_sum = 0
            saw_manual_value_in_quarter = False

            for m in present_months:
                mv = getattr(month_map[m], field_name, None)
                cell = self._format_cell(field_name, mv)
                per_month_values.append(cell)

                if field_name in self.CALCULATED_FIELDS:
                    quarter_numeric_sum += int(mv or 0)
                else:
                    if mv is not None:
                        saw_manual_value_in_quarter = True
                        quarter_numeric_sum += int(mv)

            if field_name in self.CALCULATED_FIELDS:
                quarter_total_cell: str | int = int(quarter_numeric_sum)
            else:
                quarter_total_cell = (
                    int(quarter_numeric_sum) if saw_manual_value_in_quarter else ""
                )

            # Lifetime = prior FY totals + prior quarters this FY
            lifetime_numeric_sum = 0
            saw_manual_value_lifetime = False

            # Prior FY rows
            for fy_row in prior_fy_rows:
                v = getattr(fy_row, field_name, None)
                if field_name in self.CALCULATED_FIELDS:
                    lifetime_numeric_sum += int(v or 0)
                else:
                    if v is not None:
                        saw_manual_value_lifetime = True
                        lifetime_numeric_sum += int(v)

            # Prior quarters in current FY
            for q_row in prior_quarter_rows:
                v = getattr(q_row, field_name, None)
                if field_name in self.CALCULATED_FIELDS:
                    lifetime_numeric_sum += int(v or 0)
                else:
                    if v is not None:
                        saw_manual_value_lifetime = True
                        lifetime_numeric_sum += int(v)

            if field_name in self.CALCULATED_FIELDS:
                lifetime_total_cell: str | int = int(lifetime_numeric_sum)
            else:
                lifetime_total_cell = (
                    int(lifetime_numeric_sum) if saw_manual_value_lifetime else ""
                )

            rows.append(
                [label, *per_month_values, quarter_total_cell, lifetime_total_cell]
            )

        return headers, rows

    def _csv_matrix_fiscal_year(
        self,
    ) -> tuple[list[str], list[list[str | int | float]]]:
        """
        Build the CSV header and rows for a FISCAL_YEAR report.

        Headers:

        - "Metric"
        - "FY## Q1 totals" (if Q1 present)
        - "Q2 totals" (if present)
        - "Q3 totals" (if present)
        - "Q4 totals" (if present)
        - "FY## totals"
        - "FY## Lifetime totals"

        Lifetime for a fiscal year:
            sum of all FY rows up to and including this FY. Manual fields are
            blank if all inputs are blank.
        """
        # Quarter rows present in this FY
        quarter_rows = (
            KeyMetricsReport.objects.filter(
                period_type=self.PeriodType.QUARTERLY,
                fiscal_year=self.fiscal_year,
            )
            .only("fiscal_quarter", *[f for f, _ in self.CSV_METRIC_COLUMNS])
            .order_by("fiscal_quarter")
        )
        quarter_map: dict[int, KeyMetricsReport] = {
            r.fiscal_quarter: r for r in quarter_rows
        }
        present_quarters = [q for q in (1, 2, 3, 4) if q in quarter_map]

        # Build quarter headers per spec
        headers = ["Metric"]
        if 1 in present_quarters:
            headers.append(f"{self._fy_abbrev(self.fiscal_year)} Q1 totals")
        for quarter_number in (2, 3, 4):
            if quarter_number in present_quarters:
                headers.append(f"Q{quarter_number} totals")

        fiscal_year_abbrev = self._fy_abbrev(self.fiscal_year)
        headers.extend(
            [f"{fiscal_year_abbrev} totals", f"{fiscal_year_abbrev} Lifetime totals"]
        )

        # Order quarters to match headers
        header_quarter_order: list[int] = []
        if 1 in present_quarters:
            header_quarter_order.append(1)
        for quarter_number in (2, 3, 4):
            if quarter_number in present_quarters:
                header_quarter_order.append(quarter_number)

        # Lifetime basis: all FY rows <= this FY
        lifetime_fy_rows = KeyMetricsReport.objects.filter(
            period_type=self.PeriodType.FISCAL_YEAR,
            fiscal_year__lte=self.fiscal_year,
        ).only(*[f for f, _ in self.CSV_METRIC_COLUMNS])

        rows: list[list[str | int | float]] = []
        for field_name, label in self.CSV_METRIC_COLUMNS:
            per_quarter_values: list[str | int | float] = []
            year_numeric_sum = 0
            saw_manual_value_in_year = False

            for q in header_quarter_order:
                q_value = getattr(quarter_map[q], field_name, None)
                cell = self._format_cell(field_name, q_value)
                per_quarter_values.append(cell)

                if field_name in self.CALCULATED_FIELDS:
                    year_numeric_sum += int(q_value or 0)
                else:
                    if q_value is not None:
                        saw_manual_value_in_year = True
                        year_numeric_sum += int(q_value)

            if field_name in self.CALCULATED_FIELDS:
                year_total_cell: str | int = int(year_numeric_sum)
            else:
                year_total_cell = (
                    int(year_numeric_sum) if saw_manual_value_in_year else ""
                )

            # Lifetime across FY rows <= current FY
            lifetime_numeric_sum = 0
            saw_manual_value_in_lifetime = False
            for fy_row in lifetime_fy_rows:
                v = getattr(fy_row, field_name, None)
                if field_name in self.CALCULATED_FIELDS:
                    lifetime_numeric_sum += int(v or 0)
                else:
                    if v is not None:
                        saw_manual_value_in_lifetime = True
                        lifetime_numeric_sum += int(v)

            if field_name in self.CALCULATED_FIELDS:
                lifetime_total_cell: str | int = int(lifetime_numeric_sum)
            else:
                lifetime_total_cell = (
                    int(lifetime_numeric_sum) if saw_manual_value_in_lifetime else ""
                )

            rows.append(
                [label, *per_quarter_values, year_total_cell, lifetime_total_cell]
            )

        return headers, rows

    def render_csv(self) -> bytes:
        """
        Render this report as a CSV pivot.

        Rows:
            Metrics in CSV_METRIC_COLUMNS order.

        Columns:
            - MONTHLY:     Metric | <Month>
            - QUARTERLY:   Metric | months present | FY## Q# totals |
                            FY## Lifetime totals
            - FISCAL_YEAR: Metric | ("FY## Q1 totals" if present) | Q2 totals |
                            Q3 totals | Q4 totals | FY## totals |
                            FY## Lifetime totals
        """
        if self.period_type == self.PeriodType.MONTHLY:
            headers, rows = self._csv_matrix_monthly()
        elif self.period_type == self.PeriodType.QUARTERLY:
            headers, rows = self._csv_matrix_quarterly()
        else:
            headers, rows = self._csv_matrix_fiscal_year()

        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(headers)
        writer.writerows(rows)
        return buffer.getvalue().encode("utf-8")


class UserProfileActivity(models.Model):
    """
    Per-campaign activity summary for a single user.

    This model stores campaign-scoped counts such as how many assets a user
    has touched and how many transcriptions or reviews they have performed.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, verbose_name="User Id")
    campaign = models.ForeignKey(
        Campaign, on_delete=models.CASCADE, verbose_name="Campaign Id"
    )
    asset_count = models.IntegerField(default=0)
    asset_tag_count = models.IntegerField(default=0)
    transcribe_count = models.IntegerField(
        default=0, verbose_name="transcription save/submit count"
    )
    review_count = models.IntegerField(
        default=0, verbose_name="transcription review count"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "campaign"], name="user_campaign_count"
            )
        ]
        verbose_name_plural = "User profile activities"

    def __str__(self):
        return f"{self.user} - {self.campaign}"

    def get_status(self):
        display = [None, "Active", "Completed", "Retired"]
        return display[self.campaign.status]

    def total_actions(self):
        transcribe_count = self.transcribe_count or 0
        review_count = self.review_count or 0
        return transcribe_count + review_count


class CampaignRetirementProgress(models.Model):
    """
    Track progress while retiring a campaign and deleting related content.

    This model stores counts of projects, items, and assets processed for a
    retiring campaign, along with a log of removal operations.
    """

    campaign = models.OneToOneField(Campaign, on_delete=models.CASCADE)
    project_total = models.IntegerField(default=0)
    projects_removed = models.IntegerField(default=0)
    item_total = models.IntegerField(default=0)
    items_removed = models.IntegerField(default=0)
    asset_total = models.IntegerField(default=0)
    assets_removed = models.IntegerField(default=0)
    complete = models.BooleanField(default=False)
    started_on = models.DateTimeField(auto_now_add=True)
    completed_on = models.DateTimeField(null=True)
    removal_log = models.JSONField(default=list)

    def __str__(self):
        return f"Removal progress for {self.campaign}"

    class Meta:
        verbose_name_plural = "campaign retirement progress"


class TutorialCard(models.Model):
    """
    Through model for ordering cards within a CardFamily tutorial.
    """

    card = models.ForeignKey(Card, on_delete=models.PROTECT)
    tutorial = models.ForeignKey(CardFamily, on_delete=models.CASCADE)
    order = models.IntegerField(default=0)

    def __str__(self):
        return f"{self.tutorial} / {self.card} (order {self.order})"

    class Meta:
        verbose_name = "card placement"
        verbose_name_plural = "card placements"


class Guide(models.Model):
    """
    Guide entry grouping SimplePage or link-based content.

    Guides back the sidebar and inline help sections that surface how-to
    documentation for contributors.
    """

    title = models.CharField(max_length=80)
    page = models.ForeignKey(
        SimplePage, on_delete=models.SET_NULL, blank=True, null=True
    )
    body = models.TextField(blank=True)
    order = models.IntegerField(default=1)
    link_text = models.CharField(max_length=80, blank=True, null=True)
    link_url = models.CharField(max_length=255, blank=True, null=True)

    def __str__(self):
        return self.title


def validated_get_or_create(klass, **kwargs):
    """
    Create or return an object using full model validation.

    This works like ``QuerySet.get_or_create()``, but always constructs the
    object via attribute assignment and ``full_clean()`` before saving.

    This is helpful for models with validation that is not fully enforced at
    the database level, or when using integrations like django-model-translation
    where fields must be set through normal attribute access.

    Args:
        klass: The model class to query or create.
        **kwargs: Lookup fields, plus optional ``defaults`` dict, as in
            ``get_or_create()``.

    Returns:
        tuple[Model, bool]: A ``(obj, created)`` tuple like
        ``get_or_create()``.
    """
    defaults = kwargs.pop("defaults", {})

    try:
        obj = klass.objects.get(**kwargs)
        return obj, False
    except klass.DoesNotExist:
        obj = klass()

        for k, v in chain(kwargs.items(), defaults.items()):
            setattr(obj, k, v)

        obj.full_clean()
        obj.save()
        return obj, True


class NextAsset(models.Model):
    """
    Abstract base class for "next asset" queues.

    These lightweight records cache the next transcribable or reviewable
    assets selected for a campaign or topic, so they can be fetched quickly
    without recomputing complex queries.
    """

    id = models.UUIDField(  # noqa: A003
        primary_key=True, default=uuid.uuid4, editable=False
    )
    item = models.ForeignKey(Item, on_delete=models.CASCADE)
    item_item_id = models.CharField(max_length=100)
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    project_slug = models.SlugField(max_length=80, allow_unicode=True)
    sequence = models.PositiveIntegerField(default=1)
    created_on = models.DateTimeField(editable=False, auto_now_add=True)

    class Meta:
        abstract = True

    def __str__(self):
        return self.asset.title


class NextTranscribableAsset(NextAsset):
    """
    Abstract base for cached transcribable asset queues.
    """

    transcription_status = models.CharField(
        editable=False,
        max_length=20,
        default=TranscriptionStatus.NOT_STARTED,
        choices=TranscriptionStatus.CHOICES,
        db_index=True,
    )

    class Meta:
        abstract = True


class NextReviewableAsset(NextAsset):
    """
    Abstract base for cached reviewable asset queues.

    Stores the IDs of prior transcribers to help avoid assigning reviewers
    to assets they have already worked on.
    """

    transcriber_ids = ArrayField(
        base_field=models.IntegerField(),
        blank=True,
        default=list,
    )

    class Meta:
        abstract = True


class NextCampaignAssetManager(models.Manager):
    """
    Base manager for "next asset" campaign queues.

    Subclasses should set ``target_count`` to control how many entries
    should be prepopulated per campaign.
    """

    target_count = None  # Override in subclass

    def needed_for_campaign(self, campaign_id, target_count=None):
        """
        Return how many additional entries are needed for a campaign.

        Args:
            campaign_id: The campaign primary key.
            target_count: Optional override for the per-campaign queue size.
                If omitted, ``self.target_count`` is used.

        Returns:
            int: Number of additional entries required to reach the target.
        """
        if target_count is None:
            if self.target_count is None:
                raise NotImplementedError(
                    "You must define `target_count` in the subclass "
                    "or pass `target_count` explicitly."
                )
            target_count = self.target_count

        current_count = self.filter(campaign_id=campaign_id).count()
        return max(target_count - current_count, 0)


class NextTopicAssetManager(models.Manager):
    """
    Base manager for "next asset" topic queues.

    Subclasses should set ``target_count`` to control how many entries
    should be prepopulated per topic.
    """

    target_count = None  # Override in subclass

    def needed_for_topic(self, topic_id, target_count=None):
        """
        Return how many additional entries are needed for a topic.

        Args:
            topic_id: The topic primary key.
            target_count: Optional override for the per-topic queue size.
                If omitted, ``self.target_count`` is used.

        Returns:
            int: Number of additional entries required to reach the target.
        """
        if target_count is None:
            if self.target_count is None:
                raise NotImplementedError(
                    "You must define `target_count` in the subclass "
                    "or pass `target_count` explicitly."
                )
            target_count = self.target_count

        current_count = self.filter(topic_id=topic_id).count()
        return max(target_count - current_count, 0)


class NextTranscribableCampaignAssetManager(NextCampaignAssetManager):
    target_count = getattr(settings, "NEXT_TRANSCRIBABLE_ASSET_COUNT", 100)


class NextTranscribableTopicAssetManager(NextTopicAssetManager):
    target_count = getattr(settings, "NEXT_TRANSCRIBABLE_ASSET_COUNT", 100)


class NextReviewableCampaignAssetManager(NextCampaignAssetManager):
    target_count = getattr(settings, "NEXT_REVIEWABLE_ASSET_COUNT", 100)


class NextReviewableTopicAssetManager(NextTopicAssetManager):
    target_count = getattr(settings, "NEXT_REVIEWABLE_ASSET_COUNT", 100)


class NextTranscribableCampaignAsset(NextTranscribableAsset):
    """
    Cached transcribable asset entry for a campaign-wide queue.
    """

    asset = models.OneToOneField(Asset, on_delete=models.CASCADE)
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE)

    objects = NextTranscribableCampaignAssetManager()

    class Meta:
        ordering = ("created_on",)
        get_latest_by = "created_on"


class NextTranscribableTopicAsset(NextTranscribableAsset):
    """
    Cached transcribable asset entry for a topic-scoped queue.
    """

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE)

    objects = NextTranscribableTopicAssetManager()

    class Meta:
        ordering = ("created_on",)
        get_latest_by = "created_on"
        unique_together = ("asset", "topic")


class NextReviewableCampaignAsset(NextReviewableAsset):
    """
    Cached reviewable asset entry for a campaign-wide queue.
    """

    asset = models.OneToOneField(Asset, on_delete=models.CASCADE)
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE)

    objects = NextReviewableCampaignAssetManager()

    class Meta:
        ordering = ("created_on",)
        get_latest_by = "created_on"
        indexes = [
            GinIndex(fields=["transcriber_ids"]),
        ]


class NextReviewableTopicAsset(NextReviewableAsset):
    """
    Cached reviewable asset entry for a topic-scoped queue.
    """

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE)

    objects = NextReviewableTopicAssetManager()

    class Meta:
        ordering = ("created_on",)
        get_latest_by = "created_on"
        unique_together = ("asset", "topic")
        indexes = [
            GinIndex(fields=["transcriber_ids"]),
        ]


class ProjectTopic(models.Model):
    """
    Link table connecting projects and topics with optional status filtering.

    url_filter can be used to restrict which asset transcription status is
    shown when browsing the project through a given topic.
    """

    project = models.ForeignKey("Project", on_delete=models.CASCADE)
    topic = models.ForeignKey("Topic", on_delete=models.CASCADE)

    url_filter = models.CharField(
        max_length=20,
        choices=TranscriptionStatus.CHOICES,
        blank=True,
        null=True,
        help_text="Optional filter on the status for this project-topic link",
    )
    ordering = models.IntegerField(
        default=0, help_text="Sort order override: lower values will be listed first"
    )

    class Meta:
        db_table = (
            "concordia_project_topics"  # pre-existing table, so we reuse the name
        )
        unique_together = ("project", "topic")
        ordering = ("ordering",)
        indexes = [
            models.Index(fields=["topic", "project"]),
            models.Index(fields=["topic", "ordering"]),
            models.Index(fields=["topic", "url_filter"]),
        ]
