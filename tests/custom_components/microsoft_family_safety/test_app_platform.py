"""A plain block or unblock names the platform the app runs on."""

import pytest
from pyfamilysafety import application

from custom_components.microsoft_family_safety._pyfamilysafety_compat import (
    _patch_app_platform,
)
from custom_components.microsoft_family_safety.app_pause import app_platform


@pytest.mark.parametrize(
    ("app_id", "platform"),
    [
        ("win32:chat.exe_abc", "WINDOWS"),
        ("appx:paint", "WINDOWS"),
        ("x:windowsplt:9d25dcaf21137d59", "WINDOWS"),
        ("x:racing", "XBOX"),
        ("a:com.example.game", "MOBILE"),
    ],
)
def test_the_library_and_the_integration_agree(app_id, platform):
    _patch_app_platform()
    assert application.get_platform(app_id) == platform
    assert app_platform(app_id) == platform.lower()
