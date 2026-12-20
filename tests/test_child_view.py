"""Вид экрана настраивается на ребёнка: одним сервисом пользуются 7 и 11 лет."""

import pytest

from app.errors import Invalid
from app.profile.store import set_child_view, view_classes


def _child(grade=5, ui_profile="auto", text_scale="normal", high_contrast=0, reduce_motion=0):
    return {
        "grade": grade,
        "ui_profile": ui_profile,
        "text_scale": text_scale,
        "high_contrast": high_contrast,
        "reduce_motion": reduce_motion,
    }


def test_profile_follows_the_school_grade_by_default():
    assert view_classes(_child(grade=1)) == "view-junior"
    assert view_classes(_child(grade=5)) == "view-senior"


def test_parent_choice_wins_over_the_grade():
    """Возраст — только подсказка: читают дети по-разному."""
    assert view_classes(_child(grade=1, ui_profile="senior")) == "view-senior"


def test_accessibility_settings_add_their_own_classes():
    classes = view_classes(
        _child(grade=5, text_scale="large", high_contrast=1, reduce_motion=1)
    )

    assert classes.split() == ["view-senior", "text-large", "contrast-high", "motion-calm"]


def test_unknown_profile_is_refused(client, conn_factory):
    with conn_factory() as conn, pytest.raises(Invalid):
        set_child_view(
            conn,
            1,
            ui_profile="взрослый",
            text_scale="normal",
            high_contrast=False,
            reduce_motion=False,
        )


def test_child_card_is_rendered_in_the_chosen_view(client, parent_login):
    parent_login()
    client.post(
        "/parent/children/view",
        data={"child_id": "1", "ui_profile": "junior", "text_scale": "large"},
    )

    page = client.get("/child/1")

    assert "view-junior" in page.text
    assert "text-large" in page.text


def test_settings_survive_and_are_shown_to_parent(client, parent_login):
    parent_login()
    client.post(
        "/parent/children/view",
        data={"child_id": "1", "ui_profile": "junior", "high_contrast": "true"},
    )

    # Настройки ученика живут на его собственном экране, а не в общем списке.
    page = client.get("/parent/child/1")

    assert 'value="junior" selected' in page.text
    assert 'name="high_contrast" value="true" checked' in page.text
