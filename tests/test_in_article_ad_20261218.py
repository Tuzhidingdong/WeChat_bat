from __future__ import annotations

from scripts import native_collection_assigner as nca


class _FakeKeyboard:
    def __init__(self):
        self.pressed: list[str] = []

    def press(self, key: str):
        self.pressed.append(key)


class _FakeAdPage:
    def __init__(self, initial_status: str = "DISABLED", chips=None, *, fail_open: bool = False, fail_wait: bool = False):
        self.status = initial_status
        self.chips = chips if chips is not None else [
            {"label": "电商服务", "selected": False},
            {"label": "教育", "selected": False},
            {"label": "通讯和IT服务", "selected": True},
            {"label": "游戏", "selected": False},
            {"label": "数字传媒内容", "selected": False},
            {"label": "图书音像", "selected": False},
        ]
        self.fail_open = fail_open
        self.fail_wait = fail_wait
        self.clicked_labels: list[str] = []
        self.closed_dialog = False
        self.eval_calls = 0
        self.keyboard = _FakeKeyboard()

    def evaluate(self, script: str, arg=None):
        self.eval_calls += 1
        if "auto_insert_count_tips" in script and "ENABLED" in script:
            return self.status
        if "scrollIntoView" in script and "不开启文中广告" in script:
            return not self.fail_open
        if ".weui-desktop-dialog" in script and "some((el)" in script:
            return not (self.fail_open or self.fail_wait)
        if "SMART_INSERT_NOT_FOUND" in script:
            return "OK"
        if "isGreen" in script:
            return list(self.chips)
        if "labelsToClick" in script:
            labels = arg.get("labelsToClick") if isinstance(arg, dict) else (arg or [])
            self.clicked_labels.extend(labels)
            return len(labels)
        if "确认" in script and "btns[0].click()" in script:
            self.status = "ENABLED"
            return True
        if "cancelBtn" in script:
            self.closed_dialog = True
            return True
        return None

    def wait_for_function(self, script: str, arg=None, timeout: int = 6000):
        if self.fail_open or self.fail_wait:
            raise TimeoutError("modal did not open")
        return True

    def wait_for_timeout(self, ms: int):
        pass


def test_choose_ad_categories_exact_and_similar_fallback():
    full = [
        "电商服务", "婚恋", "教育", "金融", "通讯和IT服务", "软件工具",
        "游戏", "数字传媒内容", "数字媒体平台", "图书音像", "文娱用品",
    ]
    assert nca._choose_ad_categories(full) == [
        "教育", "通讯和IT服务", "游戏", "数字传媒内容", "图书音像",
    ]

    # When 2 preferred tags are missing, fill with similar ones (not 婚恋/金融)
    partial = ["电商服务", "婚恋", "教育", "金融", "软件工具", "数字媒体平台", "游戏", "文娱用品"]
    chosen = nca._choose_ad_categories(partial)
    assert len(chosen) == 5
    assert "教育" in chosen and "游戏" in chosen
    assert "软件工具" in chosen and "数字媒体平台" in chosen
    assert "婚恋" not in chosen and "金融" not in chosen

    # Renamed tags fall back to keyword match
    renamed = ["餐饮", "酒类", "在线教育课程", "云计算与科技", "手机游戏"]
    chosen_renamed = nca._choose_ad_categories(renamed)
    assert set(chosen_renamed) == {"在线教育课程", "云计算与科技", "手机游戏"}

    # No matching tags -> returns empty without raising
    assert nca._choose_ad_categories(["餐饮", "酒类", "婚恋"]) == []
    assert nca._choose_ad_categories(["全部类目"]) == []


def test_only_research_subscription_configures_ad():
    page = _FakeAdPage("DISABLED")
    res = nca._configure_in_article_ad_on_current_article(page, "guoke_lowcarbon", {"slot": 1})
    assert res["status"] == "SKIPPED_ACCOUNT"
    assert page.eval_calls == 0


def test_enables_ad_for_all_slots_skips_already_selected_and_stays_idempotent():
    for slot in (1, 2, 3, 4):
        page = _FakeAdPage("DISABLED")
        res = nca._configure_in_article_ad_on_current_article(page, "research_subscription", {"slot": slot})
        assert res["status"] == "ENABLED_SMART_INSERT"
        assert "通讯和IT服务" not in page.clicked_labels  # already selected -> don't toggle off
        assert set(page.clicked_labels) == {"教育", "游戏", "数字传媒内容", "图书音像"}
        assert not page.closed_dialog

        # Second call is idempotent
        res2 = nca._configure_in_article_ad_on_current_article(page, "research_subscription", {"slot": slot})
        assert res2["status"] == "ALREADY_ENABLED"


def test_unavailable_or_failed_ad_ui_is_non_blocking():
    page = _FakeAdPage("UNAVAILABLE")
    assert nca._configure_in_article_ad_on_current_article(page, "research_subscription", {"slot": 1})["status"] == "UNAVAILABLE"

    page2 = _FakeAdPage("DISABLED", fail_open=True)
    assert nca._configure_in_article_ad_on_current_article(page2, "research_subscription", {"slot": 1})["status"] == "TRIGGER_NOT_FOUND"

    # When trigger click succeeded but dialog/iframe never appeared, any lingering dialog must be closed
    page3 = _FakeAdPage("DISABLED", fail_wait=True)
    res3 = nca._configure_in_article_ad_on_current_article(page3, "research_subscription", {"slot": 2})
    assert res3["status"] == "DIALOG_NOT_FOUND"
    assert page3.closed_dialog is True


def test_ad_dialog_inside_child_iframe():
    class _FakeChildFrame:
        url = "https://mp.weixin.qq.com/promotion/in_article_ad"

        def __init__(self, parent):
            self.parent = parent
            self.clicked = []

        def is_detached(self):
            return False

        def evaluate(self, script: str, arg=None):
            if "document.body?.innerText" in script and "智能插入" in script:
                return True
            if "SMART_INSERT_NOT_FOUND" in script:
                assert arg is True  # isIframe=True
                return "OK"
            if "isGreen" in script:
                return [
                    {"label": "教育", "selected": False},
                    {"label": "游戏", "selected": False},
                ]
            if "labelsToClick" in script:
                self.clicked.extend(arg["labelsToClick"])
                return len(arg["labelsToClick"])
            if "确认" in script and "btns[0].click()" in script:
                self.parent.status = "ENABLED"
                return True
            return None

    page = _FakeAdPage("DISABLED", fail_wait=True)  # main frame has only title, not form body
    child = _FakeChildFrame(page)
    page.frames = [child]
    res = nca._configure_in_article_ad_on_current_article(page, "research_subscription", {"slot": 2})
    assert res["status"] == "ENABLED_SMART_INSERT"
    assert set(child.clicked) == {"教育", "游戏"}


def test_dismiss_education_dialog_handles_outer_wrapper():
    class _FakeEduPage:
        def __init__(self):
            self.waited = 0

        def evaluate(self, script: str, arg=None):
            if ".education-dialog" in script and "weui-desktop-dialog__close-btn" in script:
                return True
            return False

        def wait_for_timeout(self, ms: int):
            self.waited += ms

    edu_page = _FakeEduPage()
    assert nca._dismiss_education_dialog(edu_page) is True
    assert edu_page.waited == 400
