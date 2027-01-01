import asyncio
import gc
import traceback
from abc import ABC, abstractmethod
from asyncio import Queue
from typing import Optional, AsyncGenerator, List, Tuple

from asyncpg import PostgresConnectionError
from loguru import logger
from semver import Version, VersionInfo
from sqlalchemy.exc import TimeoutError as SqlTimeoutError

from app.api.dependencies.event_types import event_types_or_default
from app.db.daos.entity_dao import EntityDAO
from app.db.daos.harvesting_dao import HarvestingDAO
from app.db.daos.harvesting_error_dao import HarvestingErrorDAO
from app.db.models.entity import Entity as DbEntity
from app.db.models.harvesting import Harvesting
from app.db.models.reference import Reference
from app.db.models.reference_event import ReferenceEvent
from app.db.references.references_recorder import ReferencesRecorder
from app.db.session import async_session
from app.harvesters.abstract_harvester_raw_result import AbstractHarvesterRawResult
from app.harvesters.abstract_references_converter import AbstractReferencesConverter
from app.harvesters.exceptions.external_endpoint_failure import ExternalEndpointFailure
from app.harvesters.exceptions.unexpected_format_exception import (
    UnexpectedFormatException,
)


class AbstractHarvester(ABC):  # pylint: disable=too-many-instance-attributes
    """ "
    Abstract mother class for harvesters
    """

    VERSION: Version | None = None
    IDENTIFIERS_BY_ENTITIES: dict = {}

    def __init__(self, converter: AbstractReferencesConverter):
        self.converter = converter
        self.result_queue: Optional[Queue] = None
        self.harvesting_id: Optional[int] = None
        self.harvesting: Optional[Harvesting] = None
        self.entity_id: Optional[int] = None
        self.entity: Optional[DbEntity] = None
        self.entity_identifier_used: Optional[tuple[str, str]] = None
        self.event_types: list[ReferenceEvent.Type] = []
        self.fetch_enhancements: bool = True
        # Source identifiers of records still listed by the platform
        # but whose content could not be fetched: they must not be seen as deleted
        self.failed_source_identifiers: set[str] = set()

    def set_result_queue(self, result_queue: Queue):
        """
        Set the result queue to allow the harvester to push the results back to the caller
        :param result_queue: The queue to push the results to
        :return: None
        """
        self.result_queue = result_queue

    async def set_entity_id(self, entity_id: int) -> None:
        """
        Set the entity for which to harvest references, then select and persist
        the identifier that will be used for this harvesting.
        :param entity_id: The entity for which to harvest references, person or organisation
        :return: None
        """
        self.entity_id = entity_id
        await self._select_entity_identifier_used()

    def set_harvesting_id(self, harvesting_id: int):
        """
        Set the id of the harvesting db entry representing the harvesting operation
        :param harvesting_id: The id of the harvesting
        :return: None
        """
        self.harvesting_id = harvesting_id

    def set_event_types(self, event_types: list[ReferenceEvent.Type]):
        """
        Set the event types for which to harvest references
        :param event_types: The event types for which to harvest references
        :return: None
        """
        self.event_types = event_types

    def set_fetch_enhancements(self, fetch_enhancements: bool):
        """
        Set if the harvesting should include enhancements
        :param fetch_enhancements: True if the harvesting should include enhancements
        :return: None
        """
        self.fetch_enhancements = fetch_enhancements

    @property
    def supported_identifier_types(self) -> list[str]:
        """Return identifier types supported by this harvester,
        derived from IDENTIFIERS_BY_ENTITIES."""
        return [
            identifier_key
            for entries in self.IDENTIFIERS_BY_ENTITIES.values()
            for identifier_key, _ in entries
        ]

    def is_relevant(self) -> bool:
        """
        Return True if an identifier was selected for this harvester.
        Requires set_entity_id() to have been awaited first.
        """
        return self.entity_identifier_used is not None

    async def _select_entity_identifier_used(self) -> None:
        """
        Find the first matching identifier from IDENTIFIERS_BY_ENTITIES for the entity's class,
        store it as entity_identifier_used, and persist it to the DB harvesting record.
        If no matching identifier is found, entity_identifier_used remains None.
        """
        if not self.IDENTIFIERS_BY_ENTITIES:
            return
        entity = await self._get_entity()
        identifier_entries = self.IDENTIFIERS_BY_ENTITIES.get(entity.__class__.__name__)
        if not identifier_entries:
            return
        for identifier_key, _ in identifier_entries:
            identifier_value = entity.get_identifier(identifier_key)
            if identifier_value is not None:
                self.entity_identifier_used = (identifier_key, identifier_value)
                break
        if self.entity_identifier_used is not None and self.harvesting_id is not None:
            async with async_session() as session:
                async with session.begin():
                    await HarvestingDAO(session).update_harvesting_identifier(
                        self.harvesting_id,
                        self.entity_identifier_used[0],
                        self.entity_identifier_used[1],
                    )

    @abstractmethod
    async def fetch_results(
        self,
    ) -> AsyncGenerator[AbstractHarvesterRawResult, None]:
        """
        Fetch the results from the external API
        :return: A generator of results
        """

    # pylint: disable=too-many-branches,too-many-statements
    async def run(self) -> None:
        """
        Run the harvester asynchronously
        :return: None
        """
        await self._update_harvesting_state(Harvesting.State.RUNNING)
        await self._notify_harvesting_state()
        references_recorder = ReferencesRecorder(
            harvesting=(await self.get_harvesting())
        )
        previous_reference_ids_and_source_ids: List[Tuple[int, str]] = (
            await references_recorder.get_matching_references_before_harvesting(
                entity_id=self.entity_id
            )
            or []
        )
        existing_reference_identifiers: list[str] = []
        try:
            raw_data: AbstractHarvesterRawResult
            async for raw_data in self.fetch_results():
                old_ref: Optional[Reference] = None
                if raw_data in (None, "end"):
                    break
                try:
                    new_ref = self.converter.build(
                        raw_data=raw_data, harvester_version=self.get_version()
                    )
                    if new_ref is None:
                        continue
                    old_ref = await references_recorder.exists(new_ref=new_ref)
                    comparaison_hash = new_ref.hash
                    new_ref_is_enhanced = False
                    if old_ref is not None:
                        existing_reference_identifiers.append(old_ref.source_identifier)
                        new_ref_is_enhanced = VersionInfo.parse(
                            new_ref.harvester_version
                        ) > VersionInfo.parse(old_ref.harvester_version)
                        if new_ref_is_enhanced:
                            # If the version of the harvester has changed, we need to use a
                            # comparaison hash computed with the old version of the harvester
                            # to track changes
                            comparaison_hash = self.converter.compute_hash(
                                raw_data=raw_data,
                                harvester_version=VersionInfo.parse(
                                    old_ref.harvester_version
                                ),
                            )

                    assert old_ref is None or comparaison_hash is not None
                    # Compute the new reference fields only
                    # 1. if the reference is new,
                    # or 2. if source data have changed
                    # or 3. if the harvester version has changed and fetch enhancements is True
                    if (
                        (old_ref is None)
                        or (comparaison_hash != old_ref.hash)
                        or (new_ref_is_enhanced and self.fetch_enhancements)
                    ):
                        await self.converter.convert(raw_data=raw_data, new_ref=new_ref)
                    reference_event_id_and_type: Optional[Tuple[int, str]] = (
                        await self._handle_converted_result(
                            new_ref=new_ref,
                            old_ref=old_ref,
                            comparaison_hash=comparaison_hash,
                            references_recorder=references_recorder,
                        )
                    )
                    if reference_event_id_and_type is not None:
                        await self._put_in_queue(
                            {
                                "type": "ReferenceEvent",
                                "id": reference_event_id_and_type[0],
                                "change": reference_event_id_and_type[1],
                            }
                        )
                except UnexpectedFormatException as error:
                    # If an UnexpectedFormatException bubbles up to this point
                    # it means that one of the references could not be converted
                    # but the harvester can continue to deliver results
                    # so we handle and continue
                    await self.handle_error(error, with_stack=True)
                    continue
                finally:
                    # Free memory before next iteration
                    del new_ref, raw_data
                    if old_ref is not None:
                        del old_ref
                    await asyncio.sleep(0)
                    gc.collect()
            await self._register_deleted_references(
                existing_reference_identifiers=existing_reference_identifiers,
                previous_reference_ids_and_source_ids=previous_reference_ids_and_source_ids,
                references_recorder=references_recorder,
            )
            await self._update_harvesting_state(Harvesting.State.COMPLETED)
            await self._notify_harvesting_state()
        # main point to handle all errors related to external endpoints unavailability
        # harvester should let external ExternalEndpointFailure bubble up to this point
        # because the harvesting cant recover from them
        except ExternalEndpointFailure as error:
            await self.handle_error(error, with_stack=True)
        # if an UnexpectedFormatException bubbles up to this point
        # it means that the harvester prefers to stop delivering results
        # but results may have been delivered before the exception
        # An harvester could decide to handle this exception on a lower level
        # and continue to deliver results
        except UnexpectedFormatException as error:
            await self.handle_error(error, with_stack=True)
        # Database failure
        except (ConnectionError, PostgresConnectionError) as connection_error:
            await self.handle_error(connection_error, with_stack=True)
        except SqlTimeoutError as connection_error:
            await self.handle_error(connection_error, with_stack=True)
        # this is for debugging purpose only
        # as no other exception types are expected during normal execution
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error(f"Unexpected exception during harvester run : {e}")
            await self.handle_error(e, with_stack=True)

    async def skip(self):
        """
        Skip the harvester execution
        :return: None
        """
        await self._update_harvesting_state(Harvesting.State.NOT_APPLICABLE)
        await self._notify_harvesting_state()

    async def _handle_converted_result(
        self,
        new_ref: Reference,
        old_ref: Reference,
        comparaison_hash: str,
        references_recorder: ReferencesRecorder,
    ) -> Optional[Tuple[int, str]]:
        reference_event: Optional[ReferenceEvent] = None

        if old_ref is not None:
            enhanced = new_ref.harvester_version > old_ref.harvester_version
            # If the reference has been enhanced, and the harvester is configured
            # to fetch enhancements, we will return an event even
            # if the event type is not among the requested ones
            return_anyway = enhanced and self.fetch_enhancements
            if comparaison_hash != old_ref.hash and (
                ReferenceEvent.Type.UPDATED.value
                in event_types_or_default(self.event_types)
                or return_anyway
            ):
                reference_event = await references_recorder.register_update(
                    new_ref=new_ref,
                    old_ref=old_ref,
                    enhanced=enhanced,
                )
            if comparaison_hash == old_ref.hash and (
                ReferenceEvent.Type.UNCHANGED.value
                in event_types_or_default(self.event_types)
                or return_anyway
            ):
                reference_event = await references_recorder.register_unchanged(
                    old_ref=old_ref,
                    new_ref=new_ref if enhanced else None,
                    enhanced=enhanced,
                )
        # a created reference cannot be enhanced
        # as there is no previous version to compare with
        if (
            old_ref is None
            and ReferenceEvent.Type.CREATED.value
            in event_types_or_default(self.event_types)
        ):
            reference_event = await references_recorder.register_creation(
                new_ref=new_ref,
            )
        if reference_event is None:
            return None
        return reference_event.id, reference_event.type

    async def _register_deleted_references(
        self,
        existing_reference_identifiers: List[str],
        previous_reference_ids_and_source_ids: List[Tuple[int, str]],
        references_recorder: ReferencesRecorder,
    ):
        if ReferenceEvent.Type.DELETED.value not in self.event_types:
            return
        deleted_references_ids = [
            ref_id
            for ref_id, source_id in previous_reference_ids_and_source_ids
            if source_id not in existing_reference_identifiers
            and source_id not in self.failed_source_identifiers
        ]
        for reference_id in deleted_references_ids:
            reference_event = await references_recorder.register_deletion(
                old_ref_id=reference_id
            )
            await self._put_in_queue(
                {
                    "type": "ReferenceEvent",
                    "id": reference_event.id,
                    "change": ReferenceEvent.Type.DELETED.value,
                }
            )

    async def _notify_harvesting_state(self):
        await self._put_in_queue(
            {
                "type": "Harvesting",
                "id": self.harvesting_id,
                "state": (await self.get_harvesting(refresh=True)).state,
            }
        )

    async def _update_harvesting_state(self, state: Harvesting.State):
        async with async_session() as session:
            async with session.begin():
                await HarvestingDAO(session).update_harvesting_state(
                    self.harvesting_id, state
                )

    async def _add_error_to_harvesting(self, error: Exception):
        async with async_session() as session:
            async with session.begin():
                await HarvestingErrorDAO(session).add_harvesting_error(
                    self.harvesting_id, error
                )

    async def handle_error(self, error: Exception, with_stack: bool = True) -> None:
        """
        Persist and notify an error occurred during the harvesting
        :param error: The error object
        :return: None
        """
        logger.error(error)
        if with_stack:
            logger.error(traceback.format_exc())
        await self._update_harvesting_state(Harvesting.State.FAILED)
        await self._add_error_to_harvesting(error)
        await self._put_in_queue(
            {
                "type": "Harvesting",
                "id": self.harvesting_id,
                "status": (await self.get_harvesting()).state,
                "message": str(error),
            }
        )

    async def _put_in_queue(self, message: dict) -> None:
        """
        Put a message in the result queue if it exists
        :param message: The message to put in the queue
        :return: None
        """
        if self.result_queue is None:
            return
        await self.result_queue.put(message)
        await asyncio.sleep(0)  # force context switch

    async def _get_entity(self) -> DbEntity:
        """
        Retrieve the entity for which to harvest references
        from the database if not already done
        :return: The entity for which to harvest references
        """
        if self.entity is None:
            async with async_session() as session:
                self.entity = await EntityDAO(session).get_entity_by_id(self.entity_id)
        return self.entity

    async def _get_entity_class_name(self) -> str:
        """
        Retrieve the entity class name for which to harvest references
        from the database if not already done
        :return: The entity class name for which to harvest references
        """
        entity = await self._get_entity()
        return entity.__class__.__name__

    async def get_harvesting(self, refresh=False) -> Harvesting:
        """
        Retrieve the harvesting db entry representing the harvesting operation
        from the database if not already done
        :return: The harvesting db entry representing the harvesting operation
        """
        if self.harvesting is None or refresh:
            async with async_session() as session:
                self.harvesting = await HarvestingDAO(session).get_harvesting_by_id(
                    self.harvesting_id
                )
        return self.harvesting

    @classmethod
    def get_version(cls) -> Version:
        """
        Retrieve the version of the harvester
        :return: The version of the harvester
        """
        assert cls.VERSION is not None, "Harvester must have a VERSION attribute"
        return cls.VERSION
