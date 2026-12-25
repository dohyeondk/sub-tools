"""
Tests for ISO 639-1, ISO 639-3, and BCP-47 language name lookup.
"""

import pytest

from sub_tools.system.language import get_language_name


class TestGetLanguageName:
    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("en", "English"),
            ("ES", "Spanish"),
            ("ko", "Korean"),
            (" en ", "English"),
        ],
    )
    def test_iso_639_1_codes(self, code: str, expected: str):
        assert get_language_name(code) == expected

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("kor", "Korean"),
            ("eng", "English"),
            ("ZHO", "Chinese"),
            ("chi", "Chinese"),
            ("fra", "French"),
            ("fre", "French"),
            ("fil", "Filipino"),
        ],
    )
    def test_iso_639_3_and_bibliographic_codes(self, code: str, expected: str):
        assert get_language_name(code) == expected

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("pt-BR", "Portuguese (Brazil)"),
            ("pt_br", "Portuguese (Brazil)"),
            ("en_US", "English (United States)"),
            ("en-GB", "English (United Kingdom)"),
            ("zh-Hans", "Chinese (Simplified)"),
            ("zh-Hant", "Chinese (Traditional)"),
            ("zh-Hans-CN", "Chinese (Simplified, China)"),
            ("zh-Hant-TW", "Chinese (Traditional, Taiwan)"),
            ("zh_hant_hk", "Chinese (Traditional, Hong Kong)"),
            ("sr-Latn", "Serbian (Latin)"),
            ("sr-Cyrl-RS", "Serbian (Cyrillic, Serbia)"),
            ("es-419", "Spanish (419)"),
            ("eng-US", "English (United States)"),
        ],
    )
    def test_bcp47_tags(self, code: str, expected: str):
        assert get_language_name(code) == expected

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("en-x-fr", "English"),
            ("en-US-x-twain", "English (United States)"),
            ("en-ZZ", "English"),
            ("de-CH-1996", "German (Switzerland)"),
        ],
    )
    def test_private_use_and_unrecognized_subtags(self, code: str, expected: str):
        assert get_language_name(code) == expected

    @pytest.mark.parametrize(
        "code",
        [
            "",
            "   ",
            "x",
            "xx",
            "xyz",
            "xx-YY",
            "invalid-tag",
        ],
    )
    def test_unknown_and_empty_codes_return_input(self, code: str):
        assert get_language_name(code) == code
