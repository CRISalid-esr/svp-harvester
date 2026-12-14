from unittest import mock

import aiosparql.client
import pytest

from app.harvesters.idref.idref_sparql_client import IdrefSparqlClient


@pytest.fixture(name="idref_sparql_endpoint_client_mock_with_doi_not_on_first_row")
def fixture_idref_sparql_endpoint_client_mock_with_doi_not_on_first_row(
    idref_sparql_endpoint_results_with_doi_not_on_first_row: dict,
):
    """Mock of the Idref SPARQL endpoint returning several rows for one publication"""
    with mock.patch.object(
        aiosparql.client.SPARQLClient, "query"
    ) as aiosparql_client_query:
        aiosparql_client_query.return_value = (
            idref_sparql_endpoint_results_with_doi_not_on_first_row
        )
        yield aiosparql_client_query


async def test_fetch_publications_keeps_doi_not_on_first_row(
    idref_sparql_endpoint_client_mock_with_doi_not_on_first_row,  # pylint: disable=unused-argument
):
    """
    GIVEN an Idref SPARQL response with several rows for the same publication,
          the first one without DOI
    WHEN fetch_publications is called
    THEN the publication should carry the first non-empty DOI found
    """
    publications = [
        publication
        async for publication in IdrefSparqlClient().fetch_publications("query")
    ]

    assert len(publications) == 1
    assert publications[0]["doi"] == "10.1234/second.row"
