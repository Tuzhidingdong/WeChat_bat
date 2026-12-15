from __future__ import annotations

from scripts import native_collection_assigner as nca


class _FakeOriginalPage:
    def __init__(self, initial_status: str = "UNDECLARED"):
        self.status = initial_status
        self.eval_calls = 0
        self.waits = 0

    def evaluate(self, script: str, arg=None):
        self.eval_calls += 1
        if "赞赏" in script and "未声明" in script:
            return self.status
        if "scrollIntoView" in script and "未声明" in script:
            return True
        if "READY_TO_CONFIRM" in script:
            return "READY_TO_CONFIRM"
        if "确定" in script and "btns[0].click()" in script:
            self.status = "DECLARED"
            return True
        return None

    def wait_for_function(self, script: str, arg=None, timeout: int = 8000):
        self.waits += 1
        return True

    def wait_for_timeout(self, ms: int):
        self.waits += 1


def test_slot1_never_declares_original():
    page = _FakeOriginalPage("UNDECLARED")
    res = nca._declare_original_on_current_article(page, {"slot": 1, "title": "文献翻译"})
    assert res == "SKIPPED_SLOT1"
    assert page.eval_calls == 0
    assert page.status == "UNDECLARED"


def test_slots_2_to_4_declare_text_original_and_stay_idempotent():
    for slot in (2, 3, 4):
        page = _FakeOriginalPage("UNDECLARED")
        res = nca._declare_original_on_current_article(page, {"slot": slot, "title": f"原创文章{slot}"})
        assert res == "DECLARED_TEXT_ORIGINAL"
        assert page.status == "DECLARED"

        # Second call is idempotent
        res2 = nca._declare_original_on_current_article(page, {"slot": slot, "title": f"原创文章{slot}"})
        assert res2 == "ALREADY_DECLARED"


def test_unavailable_original_ui_is_non_blocking():
    page = _FakeOriginalPage("UNAVAILABLE")
    res = nca._declare_original_on_current_article(page, {"slot": 2, "title": "原创文章2"})
    assert res == "UNAVAILABLE"
