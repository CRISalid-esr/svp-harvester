"""Tests for the external endpoint failure decorator."""

import pytest

from app.harvesters.exceptions.external_endpoint_failure import (
    ExternalEndpointFailure,
    handle_external_endpoint_failure,
)


@pytest.mark.parametrize("message", ["timed out", "unexpected {payload} %s"])
async def test_coroutine_error_is_converted(message: str, caplog):
    """Any error raised by a decorated coroutine becomes an ExternalEndpointFailure."""
    original_error = TimeoutError(message)

    @handle_external_endpoint_failure("some source")
    async def failing_call():
        raise original_error

    with pytest.raises(ExternalEndpointFailure, match="some source failure") as error:
        await failing_call()
    assert error.value.__cause__ is original_error
    assert f"some source failure: {message}" in caplog.text


async def test_async_generator_error_is_converted():
    """Errors raised by a decorated async generator are converted after yielded items."""
    original_error = TimeoutError("timed out")

    @handle_external_endpoint_failure("some source")
    async def failing_generator():
        yield "item"
        raise original_error

    items = []
    with pytest.raises(ExternalEndpointFailure, match="some source failure") as error:
        async for item in failing_generator():
            items.append(item)
    assert items == ["item"]
    assert error.value.__cause__ is original_error
