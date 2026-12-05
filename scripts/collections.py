from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from .common import ROOT, read_json
except ImportError:
    from common import ROOT, read_json


DEFAULT_CONFIG = ROOT / "config" / "collections.json"
PROFILE_CARD_CLASS = "mp_profile_iframe_wrp"


class CollectionConfigError(ValueError):
    pass


def load_collection_config(config_path: str | Path | None = None) -> dict:
    path = Path(config_path) if config_path else DEFAULT_CONFIG
    if not path.is_absolute():
        path = ROOT / path
    data = read_json(path)
    if not isinstance(data.get("accounts"), dict):
        raise CollectionConfigError("collections config must contain an accounts object")
    return data


def resolve_collection(account_key: str, pillar_id: str,
                       config_path: str | Path | None = None,
                       strategy_plan_path: str | Path | None = None) -> tuple[dict, dict, dict]:
    config = load_collection_config(config_path)
    account = config["accounts"].get(account_key)
    if not account:
        raise CollectionConfigError(f"Unknown collection account key: {account_key}")

    if str(pillar_id).startswith("custom:"):
        try:
            from .weekly_topic_plan import WEEKLY_TOPIC_PLAN_PATH, load_effective_strategy
        except ImportError:
            from weekly_topic_plan import WEEKLY_TOPIC_PLAN_PATH, load_effective_strategy
        plan_file = Path(strategy_plan_path) if strategy_plan_path else WEEKLY_TOPIC_PLAN_PATH
        strat = load_effective_strategy(account_key, plan_path=plan_file)
        matched = next((ct for ct in strat.get("custom_topics", []) if ct.get("topic_id") == pillar_id), None)
        if not matched or not isinstance(matched.get("collection"), dict):
            raise CollectionConfigError(
                f"No collection mapping for account={account_key!r}, pillar_id={pillar_id!r}"
            )
        collection = dict(matched["collection"])
        if collection.get("footer_enabled", True):
            url = collection.get("url", "")
            parts = urlsplit(url)
            query = parse_qs(parts.query)
            if (parts.scheme != "https" or parts.hostname != "mp.weixin.qq.com" or
                    parts.path != "/mp/appmsgalbum" or not query.get("__biz") or
                    not query.get("album_id")):
                raise CollectionConfigError(
                    f"Collection URL is not a valid public WeChat album URL: {pillar_id}"
                )
            if query["__biz"][0] != account.get("biz_id"):
                raise CollectionConfigError(
                    f"Collection belongs to a different Official Account: {account_key}/{pillar_id}"
                )
            if "token" in query or "access_token" in query:
                raise CollectionConfigError("Collection URLs must not contain access tokens")
        return config, account, collection

    collection = account.get("collections", {}).get(pillar_id)
    if not collection:
        raise CollectionConfigError(
            f"No collection mapping for account={account_key!r}, pillar_id={pillar_id!r}"
        )
    url = collection.get("url", "")
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if (parts.scheme != "https" or parts.hostname != "mp.weixin.qq.com" or
            parts.path != "/mp/appmsgalbum" or not query.get("__biz") or
            not query.get("album_id")):
        raise CollectionConfigError(
            f"Collection URL is not a valid public WeChat album URL: {pillar_id}"
        )
    if query["__biz"][0] != account.get("biz_id"):
        raise CollectionConfigError(
            f"Collection belongs to a different Official Account: {account_key}/{pillar_id}"
        )
    if "token" in query or "access_token" in query:
        raise CollectionConfigError("Collection URLs must not contain access tokens")
    return config, account, collection


def resolve_profile_card_path(account_key: str,
                              config_path: str | Path | None = None) -> Path:
    config = load_collection_config(config_path)
    account = config["accounts"].get(account_key)
    if not account:
        raise CollectionConfigError(f"Unknown collection account key: {account_key}")
    relative = Path(account.get("profile_card_template", ""))
    if not relative.parts or relative.is_absolute():
        raise CollectionConfigError(f"Invalid profile-card template path for {account_key}")
    target = (ROOT / relative).resolve()
    data_root = (ROOT / "data").resolve()
    if not target.is_relative_to(data_root):
        raise CollectionConfigError("Profile-card template must be saved under the gitignored data/ directory")
    return target


def build_collection_link_footer(account_key: str, pillar_id: str,
                                 config_path: str | Path | None = None,
                                 strategy_plan_path: str | Path | None = None) -> tuple[str, dict]:
    _, account, collection = resolve_collection(account_key, pillar_id, config_path, strategy_plan_path=strategy_plan_path)
    if collection.get("footer_enabled") is False:
        return "", {
            "account_key": account_key,
            "account_display_name": account.get("display_name"),
            "pillar_id": pillar_id,
            "collection_name": collection["name"],
            "collection_url": collection.get("url", ""),
            "account_biz_id": account["biz_id"],
            "native_album_membership": "NOT_PERFORMED",
            "collection_link_only": False,
            "footer_enabled": False,
        }
    album_url = html.escape(collection["url"], quote=True)
    collection_name = html.escape(collection["name"])
    link_label = html.escape(collection["footer_text"]) if collection.get("footer_text") else f"查看「{collection_name}」合集 →"
    footer = (
        '<section data-wechat-collection-footer="1" style="margin:30px 0 18px;padding:16px 14px;'
        'border-top:1px solid #e6ebe8;border-bottom:1px solid #e6ebe8;'
        'text-align:center;line-height:1.8;">'
        '<p style="margin:0 0 6px;color:#68736e;font-size:13px;">继续阅读本专题</p>'
        f'<p style="margin:0;"><a href="{album_url}" '
        'style="color:#18785f;text-decoration:none;font-size:15px;font-weight:600;">'
        f'{link_label}</a></p>'
        '</section>'
    )
    return footer, {
        "account_key": account_key,
        "account_display_name": account.get("display_name"),
        "pillar_id": pillar_id,
        "collection_name": collection["name"],
        "collection_url": collection["url"],
        "account_biz_id": account["biz_id"],
        "native_album_membership": "NOT_PERFORMED",
        "collection_link_only": True,
    }


def load_native_profile_card(account_key: str,
                             config_path: str | Path | None = None) -> tuple[str, Path]:
    card_path = resolve_profile_card_path(account_key, config_path)
    if not card_path.is_file():
        raise CollectionConfigError(
            f"Native profile card has not been captured for account {account_key}; "
            f"run browser_control.py extract-profile-card --account {account_key}"
        )
    card_html = card_path.read_text(encoding="utf-8").strip()
    if card_html.count(PROFILE_CARD_CLASS) != 1:
        raise CollectionConfigError(
            f"Saved native profile card must contain exactly one .{PROFILE_CARD_CLASS} wrapper"
        )
    if re.search(r"<\s*script|\son[a-z]+\s*=|javascript:", card_html, flags=re.IGNORECASE):
        raise CollectionConfigError("Profile-card template contains active script/event markup")
    return card_html, card_path


def build_publication_footer(account_key: str, pillar_id: str,
                             config_path: str | Path | None = None) -> tuple[str, dict]:
    link_html, details = build_collection_link_footer(account_key, pillar_id, config_path)
    card_path = resolve_profile_card_path(account_key, config_path)
    card_present = card_path.is_file()
    if card_present:
        card_html, _ = load_native_profile_card(account_key, config_path)
    else:
        card_html = ""
    details["profile_card_present"] = card_present
    details["profile_card_path"] = str(card_path)
    return link_html + card_html, details


def ensure_publication_footer(article_html: str, account_key: str, pillar_id: str,
                              config_path: str | Path | None = None) -> tuple[str, dict]:
    """Add the account-specific reading link/profile card; this does NOT add native album membership."""
    link_html, details = build_collection_link_footer(account_key, pillar_id, config_path)
    card_html, card_path = load_native_profile_card(account_key, config_path)
    _, account, collection = resolve_collection(account_key, pillar_id, config_path)
    album_match = re.search(r"[?&]album_id=([^&#]+)", collection["url"])
    album_id = album_match.group(1) if album_match else ""
    if not album_id:
        raise CollectionConfigError(f"No album_id in collection mapping: {account_key}/{pillar_id}")

    album_count = article_html.count(album_id)
    expected_album_href = html.escape(collection["url"], quote=True)
    card_count = article_html.count(PROFILE_CARD_CLASS)
    if album_count > 1 or card_count > 1:
        raise CollectionConfigError("Article contains duplicate collection URLs or native profile cards")

    if album_count == 1 and expected_album_href not in article_html:
        raise CollectionConfigError("Existing album URL does not exactly match the selected account and collection")
    if card_count == 1 and card_html not in article_html:
        raise CollectionConfigError("Existing native profile card does not match the selected account template")

    if album_count == 0 and card_count == 0:
        footer_to_insert = link_html + card_html
        closing_section = re.search(r"</section\s*>$", article_html.rstrip(), flags=re.IGNORECASE)
        closing_body = re.search(r"</body\s*>", article_html, flags=re.IGNORECASE)
        if closing_body:
            article_html = article_html[:closing_body.start()] + footer_to_insert + article_html[closing_body.start():]
        elif closing_section:
            idx = article_html.rstrip().rfind("</section>")
            article_html = article_html[:idx] + footer_to_insert + article_html[idx:]
        else:
            article_html = article_html.rstrip() + footer_to_insert
    elif album_count == 0 and card_count == 1:
        card_idx = article_html.find(PROFILE_CARD_CLASS)
        tag_start = article_html.rfind("<", 0, card_idx)
        article_html = article_html[:tag_start] + link_html + article_html[tag_start:]
    elif album_count == 1 and card_count == 0:
        footer_marker = 'data-wechat-collection-footer="1"'
        if footer_marker in article_html:
            marker_idx = article_html.find(footer_marker)
            end_sec = article_html.find("</section>", marker_idx)
            if end_sec != -1:
                insert_idx = end_sec + len("</section>")
                article_html = article_html[:insert_idx] + card_html + article_html[insert_idx:]
            else:
                closing_section = re.search(r"</section\s*>$", article_html.rstrip(), flags=re.IGNORECASE)
                if closing_section:
                    idx = article_html.rstrip().rfind("</section>")
                    article_html = article_html[:idx] + card_html + article_html[idx:]
                else:
                    article_html = article_html.rstrip() + card_html
        else:
            closing_section = re.search(r"</section\s*>$", article_html.rstrip(), flags=re.IGNORECASE)
            closing_body = re.search(r"</body\s*>", article_html, flags=re.IGNORECASE)
            if closing_body:
                article_html = article_html[:closing_body.start()] + card_html + article_html[closing_body.start():]
            elif closing_section:
                idx = article_html.rstrip().rfind("</section>")
                article_html = article_html[:idx] + card_html + article_html[idx:]
            else:
                article_html = article_html.rstrip() + card_html

    details.update({
        "profile_card_present": True,
        "profile_card_path": str(card_path),
        "album_link_present_before": album_count == 1,
        "profile_card_present_before": card_count == 1,
        "footer_completed": True,
        "collection_link_footer_completed": True,
        "native_album_membership": "NOT_PERFORMED",
        "collection_link_only": True,
    })
    return article_html, details
