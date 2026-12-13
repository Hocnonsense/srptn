import pytest
from streamlit.testing.v1 import AppTest

_SCRIPT = (
    "import streamlit as st\n"
    "from srptn.common.components.forms import category_editor\n"
    'category_editor("test")\n'
)


def test_initial_state():
    key = "test"
    at = AppTest.from_string(_SCRIPT).run()
    assert at.text_input(f"{key}-category-0").value == ""


def test_add_and_remove_category():
    key = "test"
    at = AppTest.from_string(_SCRIPT).run()
    at.text_input(f"{key}-category-0").set_value("test").run()
    assert at.text_input(f"{key}-category-0").value == "test"
    assert f"{key}-category-1" in at.session_state
    at.text_input(f"{key}-category-0").set_value("").run()
    at.run()
    assert f"{key}-category-1" not in at.session_state


def test_add_subcategories():
    key = "test"
    at = AppTest.from_string(_SCRIPT).run()
    at.text_input(f"{key}-category-0").set_value("test").run()
    at.text_input(f"{key}-category-1").set_value("test").run()
    assert f"{key}-category-2" in at.session_state


def test_remove_intermediate_subcategory():
    key = "test"
    at = AppTest.from_string(_SCRIPT).run()
    at.text_input(f"{key}-category-0").set_value("test1").run()
    at.text_input(f"{key}-category-1").set_value("test2").run()
    at.text_input(f"{key}-category-2").set_value("test3").run()
    at.text_input(f"{key}-category-1").set_value("").run()
    assert "test2" not in at.session_state["test-categories"]
    assert "test3" in at.session_state["test-categories"]


@pytest.mark.parametrize("value", [".", "..", "a/../b", "a/./b", "a/..", r"a\..\b"])
def test_rejects_dot_path_components(value):
    at = AppTest.from_string(
        "import streamlit as st\n"
        "from srptn.common.components.forms import category_editor\n"
        'st.text(repr(category_editor("test")))\n'
    ).run()
    at.text_input("test-category-0").set_value(value).run()
    assert not at.exception
    assert len(at.error) == 1
    assert not at.text
    at.text_input("test-category-0").set_value("valid").run()
    assert not at.error
    assert at.text[0].value == "['valid']"


@pytest.mark.parametrize("value", ["sample.v1", "a..b", "a/b", "...", ".hidden"])
def test_allows_other_category_names(value):
    at = AppTest.from_string(_SCRIPT).run()
    at.text_input("test-category-0").set_value(value).run()
    assert not at.error
    assert not at.exception
