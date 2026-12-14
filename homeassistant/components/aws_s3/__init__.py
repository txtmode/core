"""The AWS S3 integration."""

import logging
from typing import Any, cast

from aiobotocore.config import AioConfig
from aiobotocore.session import AioSession
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionError,
    CredentialRetrievalError,
    NoCredentialsError,
    NoRegionError,
    ParamValidationError,
    PartialCredentialsError,
)

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from .const import (
    CONF_ACCESS_KEY_ID,
    CONF_BUCKET,
    CONF_ENDPOINT_URL,
    CONF_SECRET_ACCESS_KEY,
    DATA_BACKUP_AGENT_LISTENERS,
    DOMAIN,
)
from .coordinator import S3ConfigEntry, S3DataUpdateCoordinator
from .helpers import is_transient_error, region_from_endpoint, use_default_credentials

_PLATFORMS = (Platform.SENSOR,)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: S3ConfigEntry) -> None:
    """Set up S3 from a config entry."""

    data = cast(dict, entry.data)
    default_credentials = use_default_credentials(data)
    try:
        session = AioSession()
        client_kwargs: dict[str, Any] = {
            "endpoint_url": data.get(CONF_ENDPOINT_URL),
            "config": AioConfig(warm_up_loader_caches=True),
        }
        # The endpoint normally names the region, so no metadata lookup is
        # needed to sign the requests
        if region := region_from_endpoint(data.get(CONF_ENDPOINT_URL)):
            client_kwargs["region_name"] = region
        # Passing no keys lets botocore resolve the credentials itself
        if not default_credentials:
            client_kwargs["aws_secret_access_key"] = data[CONF_SECRET_ACCESS_KEY]
            client_kwargs["aws_access_key_id"] = data[CONF_ACCESS_KEY_ID]
        # pylint: disable-next=unnecessary-dunder-call
        client = await session.create_client("s3", **client_kwargs).__aenter__()

        async def _async_close_client() -> None:
            await client.__aexit__(None, None, None)

        # Registered before the bucket check: Home Assistant processes the
        # unload callbacks of a setup that fails, so the session is released
        # both on unload and on any error below
        entry.async_on_unload(_async_close_client)

        await client.head_bucket(Bucket=data[CONF_BUCKET])
    except ClientError as err:
        if is_transient_error(err):
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_credentials",
        ) from err
    except NoCredentialsError as err:
        if default_credentials:
            # An empty chain in this mode usually means a metadata endpoint
            # that is temporarily unreachable, so retry rather than give up
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="credentials_unavailable",
            ) from err
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_credentials",
        ) from err
    except PartialCredentialsError as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_credentials",
        ) from err
    except CredentialRetrievalError as err:
        # The credential source (IMDS, ECS endpoint, ...) is failing, retry later
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="credentials_unavailable",
        ) from err
    except ParamValidationError as err:
        if "Invalid bucket name" in str(err):
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="invalid_bucket_name",
            ) from err
        raise
    except NoRegionError as err:
        # No region in the endpoint URL, the environment or the metadata
        # service: the requests cannot be signed and nothing about it is
        # temporary, so retrying setup would never succeed
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_endpoint_url",
        ) from err
    except ValueError as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_endpoint_url",
        ) from err
    except ConnectionError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
        ) from err
    except BotoCoreError as err:
        # Anything else botocore raises while building the client is a
        # connection or provider problem, not a reason to disable the agent
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
        ) from err

    coordinator = S3DataUpdateCoordinator(
        hass,
        entry=entry,
        client=client,
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    def notify_backup_listeners() -> None:
        for listener in hass.data.get(DATA_BACKUP_AGENT_LISTENERS, []):
            listener()

    entry.async_on_unload(entry.async_on_state_change(notify_backup_listeners))

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: S3ConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, _PLATFORMS)
