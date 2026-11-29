"""OpenAIFormatter is the real name; OpenAIFOrmatter is a deprecated alias."""

import warnings

import pytest

from haikeilabs.agentware import toolformat
from haikeilabs.agentware.toolformat import OpenAIFormatter, get_formatter
from haikeilabs.agentware.toolformat import formatter as formatter_module


@pytest.mark.parametrize("model", ["gpt-4o", "o1-mini", "o3-preview", "GPT-4-turbo"])
def test_get_formatter_returns_openai_formatter(model: str) -> None:
    fmt = get_formatter(model)
    assert type(fmt) is OpenAIFormatter
    assert type(fmt).__name__ == "OpenAIFormatter"


@pytest.mark.parametrize("module", [toolformat, formatter_module])
def test_old_name_is_a_deprecated_alias(module: object) -> None:
    with pytest.warns(DeprecationWarning, match="OpenAIFormatter"):
        old = getattr(module, "OpenAIFOrmatter")
    assert old is OpenAIFormatter
    assert isinstance(get_formatter("gpt-4o"), old)
    assert old().model_family() == "openai"


def test_old_name_import_warns() -> None:
    with pytest.warns(DeprecationWarning):
        from haikeilabs.agentware.toolformat import OpenAIFOrmatter  # noqa: F401


def test_new_name_does_not_warn() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        from haikeilabs.agentware.toolformat import OpenAIFormatter as Renamed

        Renamed()
        get_formatter("gpt-4o")


def test_unknown_attribute_still_raises() -> None:
    with pytest.raises(AttributeError):
        getattr(toolformat, "NoSuchFormatter")
