"""Tests for deletions when IdRef secondary sources are failing."""

from types import SimpleNamespace
from unittest import mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.daos.harvesting_dao import HarvestingDAO
from app.db.references.references_recorder import ReferencesRecorder
from app.harvesters.idref.idref_harvester import IdrefHarvester
from app.harvesters.idref.idref_references_converter import IdrefReferencesConverter
from app.harvesters.idref.idref_sparql_client import IdrefSparqlClient
from app.harvesters.idref.rdf_resolver import RdfResolver
from app.harvesters.idref.resolver_http_client import ResolverHTTPClient
from app.http.aio_http_client_manager import AioHttpClientManager

SUDOC_URIS = [f"http://www.sudoc.fr/00000000{i}/id" for i in range(1, 4)]
PERSEE_URI = "http://data.persee.fr/doc/some_doc#Web"
REMOVED_URI = "http://www.sudoc.fr/999999999/id"
REMOVED_REFERENCE_ID = 999


@pytest.fixture(name="fake_rdf_resolver_fixture", autouse=True)
def fixture_fake_rdf_resolver_fixture():
    """Use the real RDF resolver: HTTP calls are mocked at a lower level."""
    return RdfResolver().fetch


@pytest.fixture(name="unreachable_source")
def fixture_unreachable_source():
    """Secondary sources time out."""
    with mock.patch.object(
        AioHttpClientManager, "get_session", side_effect=TimeoutError("timed out")
    ):
        yield


@pytest.fixture(name="malformed_source")
def fixture_malformed_source():
    """Secondary sources return unusable RDF."""
    with mock.patch.object(ResolverHTTPClient, "get", return_value="<not-rdf"):
        yield


@pytest.mark.parametrize("failure", ["unreachable_source", "malformed_source"])
@pytest.mark.parametrize(
    "sudoc_enabled, source, uris",
    [
        pytest.param(True, "sudoc", SUDOC_URIS[:1], id="remaining-queries"),
        pytest.param(True, "sudoc", SUDOC_URIS, id="full-sudoc-batch"),
        pytest.param(False, "persee", [PERSEE_URI], id="sudoc-disabled"),
    ],
)
async def test_failing_records_are_not_deleted(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    failure: str,
    sudoc_enabled: bool,
    source: str,
    uris: list[str],
    request: pytest.FixtureRequest,
    harvesting_db_model_for_person_with_idref,
    async_session: AsyncSession,
):
    """
    GIVEN references known from a previous harvesting
    WHEN IdRef still lists some of them but their secondary source fails
    THEN only the reference that IdRef no longer lists is deleted
    """
    request.getfixturevalue(failure)
    harvesting = harvesting_db_model_for_person_with_idref
    async_session.add(harvesting)
    await async_session.commit()
    harvesting_id = harvesting.id

    async def fetch_publications(*_):
        for uri in uris:
            yield {"uri": uri, "secondary_source": source}

    harvester = IdrefHarvester(converter=IdrefReferencesConverter(name="idref"))
    harvester.set_harvesting_id(harvesting_id)
    harvester.set_event_types(["created", "updated", "deleted"])
    await harvester.set_entity_id(harvesting.retrieval.entity_id)

    with (
        mock.patch.object(IdrefHarvester, "SUDOC_ENABLED", sudoc_enabled),
        mock.patch.object(IdrefSparqlClient, "fetch_publications", fetch_publications),
        mock.patch.object(
            ReferencesRecorder,
            "get_matching_references_before_harvesting",
            return_value=[
                *enumerate(uris, start=1),
                (REMOVED_REFERENCE_ID, REMOVED_URI),
            ],
        ),
        mock.patch.object(
            ReferencesRecorder,
            "register_deletion",
            return_value=SimpleNamespace(id=1),
        ) as register_deletion,
    ):
        await harvester.run()

    register_deletion.assert_called_once_with(old_ref_id=REMOVED_REFERENCE_ID)
    async_session.expire_all()
    result = await HarvestingDAO(async_session).get_harvesting_extended_info_by_id(
        harvesting_id
    )
    assert result.state == "completed"
    assert len(result.error) == len(uris)
