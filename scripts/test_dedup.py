import sys, os
sys.path.insert(0, os.path.abspath("."))
from scripts.dedup_checker import check_duplicate

def test():
    # 1. Exact DOI test
    art1 = {"title": "完全不同的新标题", "html_body": "这是一篇引用了 10.1038/s41563-023-01792-x 的文章"}
    dup, reason = check_duplicate(art1, "guoke_lowcarbon")
    print("Test 1 (Exact DOI):", dup, "|", reason)
    assert dup == True

    # 2. Variant title test
    art2 = {"title": "全固态电池硅负极力-化学失效机理全景深度解构", "html_body": "一些不相干的正文"}
    dup, reason = check_duplicate(art2, "research_subscription")
    print("Test 2 (Title variant):", dup, "|", reason)
    assert dup == True

    # 3. Completely fresh paper test
    art3 = {"title": "Science 顶刊 ｜ 界面电荷超快跃迁机制探索", "html_body": "全新完全不重复的文献内容，DOI: 10.1126/science.abc1234"}
    dup, reason = check_duplicate(art3, "guoke_lowcarbon")
    print("Test 3 (Fresh paper):", dup, "|", reason)
    assert dup == False
    print("\n[+] All dedup tests passed successfully!")

if __name__ == "__main__":
    test()
