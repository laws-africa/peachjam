from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files import File
from django.core.files.storage import FileSystemStorage, default_storage
from django.db import models
from django.db.models.fields.files import FieldFile, FileDescriptor
from django.utils.functional import cached_property
from django.utils.module_loading import import_string
from storages.backends.s3boto3 import S3Boto3Storage
from storages.utils import clean_name

""" Support for storing file fields in different storages. This lets us store and work with content
in different S3 buckets.

The filename stored in the database includes the name of a storage mechanism and extra storage
data (eg. the S3 bucket name), if any. For example:

  s3:my-bucket:path/to/object.pdf

Django storages doesn't make this easy. When the field is declared, django expects to be able
to load one storage for all objects using that field. Instead, we intervene at two points to
customise the storage being loaded: when first accessing the file backing the field, and when
saving the field to the database.

In both instances, the prefix information is stripped and a suitable storage constructed from it.
When the file is saved to the db, the prefix information is re-added.
"""


def get_dynamic_storage(field, model_instance, name=None):
    """Return an instance of a storage class for this field and model."""
    # only use if configured
    if not getattr(settings, "DYNAMIC_STORAGE", None):
        return default_storage

    # the 'name or' protects against infinite recursion, because we can't get the data field
    # off the model_instance without it creating an instance of the FieldFile class, which will
    # call this again, etc.
    name = name or getattr(model_instance, field.attname).name
    assert name

    if ":" not in name:
        name = get_default_storage_prefix(field, model_instance, name) + name

    prefix, _ = name.split(":", 1)
    config = settings.DYNAMIC_STORAGE["PREFIXES"].get(prefix)
    if not config:
        raise ValueError(
            f"No configuration for prefix {prefix} in settings.DYNAMIC_STORAGE['PREFIXES']"
        )

    klass = import_string(config["storage"])
    kwargs = config.get("storage_kwargs", {})
    return klass(name=name, **kwargs)


def get_default_storage_prefix(field, model_instance, name):
    """Get the prefix to use by default when one hasn't been specified. This is done by looking up
    the prefix to use in settings.DYNAMIC_STORAGE["DEFAULTS"] using the fully-qualified class name
    of the model instance. If none is specified it falls back to looking up the default for
    the empty string.
    """
    prefix = settings.DYNAMIC_STORAGE["DEFAULTS"][""]
    klass = model_instance.__class__
    lookup = klass.__module__ + "." + klass.__qualname__
    return settings.DYNAMIC_STORAGE["DEFAULTS"].get(lookup, prefix)


class DynamicStorageFieldFile(FieldFile):
    """File matching the dynamic file field below, which dynamically configures its own storage."""

    def __init__(self, instance, field, name):
        super().__init__(instance, field, name)

        if getattr(field, "get_storage", None):
            self.storage = field.get_storage(instance, name)
            if hasattr(self.storage, "unformat_name"):
                # the storage has extracted all that it needs, we can strip the metadata
                self.name = self.storage.unformat_name(name)

    def get_raw_value(self):
        """Get the raw value of this file's path in the database."""
        assert self.instance.pk
        return self.instance.__class__.objects.filter(pk=self.instance.pk).values_list(
            self.field.name, flat=True
        )[0]

    def set_raw_value(self, value):
        """Set the raw value of this file's path in the database."""
        assert self.instance.pk
        self.instance.__class__.objects.filter(pk=self.instance.pk).update(
            **{self.field.name: value}
        )


class DynamicStorageFileDescriptor(FileDescriptor):
    """Strips colons from newly assigned file names, since a colon marks the storage prefix."""

    def __set__(self, instance, value):
        if isinstance(value, File) and not isinstance(value, FieldFile) and value.name:
            value.name = clean_filename(value.name)
        super().__set__(instance, value)


class DynamicStorageFileField(models.FileField):
    """File field for models that dynamically looks up the storage to use for the field."""

    attr_class = DynamicStorageFieldFile
    descriptor_class = DynamicStorageFileDescriptor
    get_storage = get_dynamic_storage

    def __init__(self, *args, **kwargs):
        if kwargs.get("get_storage"):
            self.get_storage = kwargs["get_storage"]
        super().__init__(*args, **kwargs)

    def pre_save(self, model_instance, add):
        if self.get_storage:
            self.storage = self.get_storage(model_instance)
        return super().pre_save(model_instance, add)


class DynamicStorageMixin:
    """Mixin for make a storage dynamic. Ensures that the storage is used for its configured prefix, and adds/removes
    the prefix information from the file name when necessary.
    """

    prefix = None

    def __init__(self, name, *args, **kwargs):
        prefix, rest = name.split(":", 1)
        assert prefix == self.prefix
        config = self.get_dynamic_storage_config(rest, *args, **kwargs)
        kwargs.update(config)
        super().__init__(*args, **kwargs)

    def get_dynamic_storage_config(self, name, *args, **kwargs):
        return {}

    def _save(self, name, content):
        # after saving, format the name so it has all the details
        return self.format_name(super()._save(name, content))

    def format_name(self, name):
        """Add prefix information to the name."""
        if not name.startswith(self.prefix + ":"):
            return f"{self.prefix}:{name}"

    def unformat_name(self, name):
        """Remove prefix information from the name."""
        if name.startswith(self.prefix + ":"):
            return name.split(":", 1)[-1]
        return name


class DynamicFileSystemStorage(DynamicStorageMixin, FileSystemStorage):
    prefix = "file"


class S3Storage(S3Boto3Storage):
    """Keep file operations on S3, optionally signing download URLs for an R2 mirror."""

    @cached_property
    def r2_download_storage(self):
        bucket = settings.R2_DOWNLOAD_BUCKETS.get(self.bucket_name)
        if not bucket or not settings.R2_ENDPOINT_URL:
            return None
        if not settings.R2_ACCESS_KEY_ID or not settings.R2_SECRET_ACCESS_KEY:
            raise ImproperlyConfigured(
                "R2 downloads require R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY."
            )
        # This backend is used only for .url(), never for opening or saving files.
        return S3Boto3Storage(
            bucket_name=bucket,
            endpoint_url=settings.R2_ENDPOINT_URL,
            access_key=settings.R2_ACCESS_KEY_ID,
            secret_key=settings.R2_SECRET_ACCESS_KEY,
            security_token=None,
            session_profile=None,
            region_name="auto",
            signature_version="s3v4",
            addressing_style="path",
            custom_domain=None,
            querystring_auth=True,
            querystring_expire=self.querystring_expire,
            location=self.location,
        )

    def url(self, name, parameters=None, expire=None, http_method=None):
        storage = self.r2_download_storage
        if storage is None:
            return super().url(name, parameters, expire, http_method)
        return storage.url(name, parameters, expire, http_method)


class DynamicS3Boto3Storage(DynamicStorageMixin, S3Storage):
    """S3 storage that knows how to add and strip the bucket prefix from the filename.

    Additionally, if silent_readonly is set, then this storage will silently discard
    write operations.
    """

    prefix = "s3"

    def get_dynamic_storage_config(self, info, *args, **kwargs):
        bucket = info.split(":", 1)[0]
        config = super().get_dynamic_storage_config(info, *args, **kwargs)
        config.update(
            settings.DYNAMIC_STORAGE["PREFIXES"][self.prefix]
            .get("buckets", {})
            .get(bucket, {})
        )
        config["bucket_name"] = bucket
        self.silent_readonly = config.pop("silent_readonly", False)
        return config

    def _save(self, name, content):
        if self.silent_readonly:
            # no-op if readonly
            return self.format_name(clean_name(name))
        return super()._save(name, content)

    def delete(self, name):
        # no-op if readonly
        if not self.silent_readonly:
            super().delete(name)

    def format_name(self, name):
        if not name.startswith(self.prefix + ":"):
            return f"{self.prefix}:{self.bucket_name}:{name}"

    def unformat_name(self, name):
        if name.startswith(self.prefix + ":"):
            return name.split(":", 2)[-1]
        return name


def clean_filename(filename):
    return filename.replace(":", "")
