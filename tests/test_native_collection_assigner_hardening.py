import unittest
from unittest.mock import patch

from scripts import native_collection_assigner as nca


class _FakeElement:
    def __init__(self, text="", visible=True, on_click=None, on_fill=None, on_type=None):
        self.text = text
        self._visible = visible
        self.clicked = 0
        self.filled = []
        self.typed = []
        self._on_click = on_click
        self._on_fill = on_fill
        self._on_type = on_type

    def is_visible(self):
        return self._visible

    def is_enabled(self):
        return True

    def inner_text(self):
        return self.text

    def evaluate(self, fn):
        return self.text

    def click(self, timeout=None):
        self.clicked += 1
        if self._on_click:
            self._on_click()

    def fill(self, value, timeout=None):
        self.filled.append(value)
        if self._on_fill:
            self._on_fill(value)

    def type(self, value, delay=0):
        self.typed.append(value)
        if self._on_type:
            self._on_type(value)


class _FakeLocator:
    def __init__(self, items_fn):
        self._items_fn = items_fn

    def filter(self, has_text=None):
        return _FakeLocator(lambda: [x for x in self._items_fn() if has_text in x.text])

    def all(self):
        return list(self._items_fn())

    def count(self):
        return len(self._items_fn())

    def nth(self, idx):
        return self._items_fn()[idx]

    def is_visible(self):
        return self.first.is_visible()

    def is_enabled(self):
        return self.first.is_enabled()

    def inner_text(self):
        return self.first.inner_text()

    def evaluate(self, fn):
        return self.first.evaluate(fn)

    def click(self, timeout=None):
        return self.first.click(timeout=timeout)

    def fill(self, value, timeout=None):
        return self.first.fill(value, timeout=timeout)

    def type(self, value, delay=0):
        return self.first.type(value, delay=delay)

    def wait_for(self, state=None, timeout=None):
        return None

    @property
    def first(self):
        items = self.all()
        if not items:
            raise AssertionError("first() called on empty locator")
        return items[0]


class _FakePage:
    def __init__(self, mapping):
        self._mapping = mapping
        self.waits = []

    def locator(self, selector):
        return _FakeLocator(lambda: self._mapping[selector]())

    def wait_for_timeout(self, ms):
        self.waits.append(ms)

    def wait_for_function(self, fn, arg=None, timeout=None):
        return None


class NativeCollectionAssignerHardeningTests(unittest.TestCase):
    def test_select_skips_hidden_first_dom_option_and_clicks_visible_match(self) -> None:
        state = {"selected": "未加入合集"}
        hidden_first = _FakeElement("前沿科研速递", visible=False)
        visible_second = _FakeElement(
            "前沿科研速递",
            visible=True,
            on_click=lambda: None,
        )
        confirm_btn = _FakeElement("确定", visible=True, on_click=lambda: state.__setitem__("selected", "前沿科研速递"))
        search_box = _FakeElement("", visible=True)
        open_btn = _FakeElement("选择合集", visible=True)
        selected_el = _FakeElement("未加入合集", visible=True)

        def get_selected():
            selected_el.text = state["selected"]
            return [selected_el]

        page = _FakePage({
            "sel_selected": get_selected,
            "sel_open": lambda: [open_btn],
            "sel_search": lambda: [search_box],
            "sel_option": lambda: [hidden_first, visible_second],
            "sel_confirm": lambda: [confirm_btn],
        })
        selectors = {
            "collection_selected": "sel_selected",
            "collection_open": "sel_open",
            "collection_search": "sel_search",
            "collection_option": "sel_option",
            "collection_confirm": "sel_confirm",
        }
        nca._select_one_collection(page, selectors, {"slot": 1, "collection_name": "前沿科研速递"}, "未加入合集")
        self.assertEqual(hidden_first.clicked, 0)
        self.assertEqual(visible_second.clicked, 1)
        self.assertEqual(confirm_btn.clicked, 1)

    def test_select_retriggers_search_with_type_when_fill_leaves_options_hidden(self) -> None:
        state = {"selected": "未加入合集", "option_visible": False}
        option_el = _FakeElement("深度综述", visible=False)

        def on_type(val):
            if val == "深度综述":
                option_el._visible = True

        search_box = _FakeElement("", visible=True, on_type=on_type)
        open_btn = _FakeElement("选择合集", visible=True)
        confirm_btn = _FakeElement("确定", visible=True, on_click=lambda: state.__setitem__("selected", "深度综述"))
        selected_el = _FakeElement("未加入合集", visible=True)

        def get_selected():
            selected_el.text = state["selected"]
            return [selected_el]

        page = _FakePage({
            "sel_selected": get_selected,
            "sel_open": lambda: [open_btn],
            "sel_search": lambda: [search_box],
            "sel_option": lambda: [option_el],
            "sel_confirm": lambda: [confirm_btn],
        })
        selectors = {
            "collection_selected": "sel_selected",
            "collection_open": "sel_open",
            "collection_search": "sel_search",
            "collection_option": "sel_option",
            "collection_confirm": "sel_confirm",
        }
        # Speed up the first poll timeout inside the unit test
        orig_find = nca._find_visible_collection_matches
        with patch.object(
            nca,
            "_find_visible_collection_matches",
            side_effect=lambda p, sel, exp, timeout_ms=6000: orig_find(p, sel, exp, timeout_ms=50),
        ):
            nca._select_one_collection(page, selectors, {"slot": 1, "collection_name": "深度综述"}, "未加入合集")

        self.assertEqual(search_box.typed, ["深度综述"])
        self.assertEqual(option_el.clicked, 1)
        self.assertEqual(confirm_btn.clicked, 1)

    def test_select_refuses_when_different_collection_already_selected(self) -> None:
        selected_el = _FakeElement("其他合集", visible=True)
        page = _FakePage({"sel_selected": lambda: [selected_el]})
        with self.assertRaises(nca.NativeCollectionAssignmentError):
            nca._select_one_collection(
                page,
                {"collection_selected": "sel_selected"},
                {"slot": 1, "collection_name": "前沿科研速递"},
                "未加入合集",
            )

    def test_find_visible_matches_waits_for_transient_duplicate_dropdown_to_settle(self) -> None:
        polls = {"count": 0}
        el1 = _FakeElement("深度综述", visible=True)
        el2 = _FakeElement("深度综述", visible=True)

        def get_options():
            polls["count"] += 1
            return [el1, el2] if polls["count"] == 1 else [el1]

        page = _FakePage({"sel_option": get_options})
        matches = nca._find_visible_collection_matches(page, "sel_option", "深度综述", timeout_ms=500)
        self.assertEqual(len(matches), 1)
        self.assertGreaterEqual(polls["count"], 2)

    def test_find_visible_matches_returns_persistent_duplicates_for_fail_closed(self) -> None:
        el1 = _FakeElement("深度综述", visible=True)
        el2 = _FakeElement("深度综述", visible=True)
        page = _FakePage({"sel_option": lambda: [el1, el2]})
        matches = nca._find_visible_collection_matches(page, "sel_option", "深度综述", timeout_ms=200)
        self.assertEqual(len(matches), 2)


if __name__ == "__main__":
    unittest.main()
