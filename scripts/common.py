from __future__ import annotations
import hashlib, json, os, re, tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
ROOT = Path(__file__).resolve().parents[1]
def read_json(path: str | Path, default: Any = None) -> Any:
    target=Path(path)
    if not target.exists():
        if default is not None: return default
        raise FileNotFoundError(target)
    with target.open("r",encoding="utf-8") as handle: return json.load(handle)
def write_json(path: str | Path, data: Any) -> None:
    target=Path(path);target.parent.mkdir(parents=True,exist_ok=True)
    fd,temporary=tempfile.mkstemp(prefix=target.name+".",suffix=".tmp",dir=target.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8",newline="\n") as handle:
            json.dump(data,handle,ensure_ascii=False,indent=2);handle.write("\n")
        os.replace(temporary,target)
    except Exception:
        try: os.unlink(temporary)
        except OSError: pass
        raise
def sha256_text(value:str)->str: return hashlib.sha256(value.encode("utf-8")).hexdigest()
def normalize_url(url:str)->str:
    parts=urlsplit((url or "").strip())
    if not parts.scheme or not parts.netloc: return (url or "").strip()
    tracking={"utm_source","utm_medium","utm_campaign","utm_term","utm_content","fbclid","gclid","ref","source"}
    query=[pair for pair in parts.query.split("&") if pair and pair.split("=",1)[0].lower() not in tracking]
    return urlunsplit((parts.scheme.lower(),parts.netloc.lower(),parts.path.rstrip("/"),"&".join(query),""))
def normalize_title(value:str)->str:
    value=re.sub(r"\s+"," ",(value or "").strip().lower())
    return re.sub(r"[\W_]+","",value,flags=re.UNICODE)
class _TextExtractor(HTMLParser):
    SKIP={"script","style","noscript","svg"}
    def __init__(self): super().__init__(convert_charrefs=True);self.parts=[];self.skip_depth=0
    def handle_starttag(self,tag,attrs):
        if tag.lower() in self.SKIP:self.skip_depth+=1
    def handle_endtag(self,tag):
        if tag.lower() in self.SKIP and self.skip_depth:self.skip_depth-=1
        elif tag.lower() in {"p","div","br","li","h1","h2","h3","tr"}:self.parts.append(" ")
    def handle_data(self,data):
        if not self.skip_depth:self.parts.append(data)
def html_to_text(value:str)->str:
    parser=_TextExtractor()
    try:parser.feed(value or "");result=" ".join(parser.parts)
    except Exception:result=re.sub(r"<[^>]+>"," ",value or "")
    return re.sub(r"\s+"," ",result).strip()
def parse_datetime(value:str|None)->datetime|None:
    if not value:return None
    value=value.strip()
    try:dt=datetime.fromisoformat(value.replace("Z","+00:00"))
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            dt=parsedate_to_datetime(value)
        except (TypeError,ValueError,OverflowError):return None
    if dt.tzinfo is None:dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
def now_utc_iso()->str:return datetime.now(timezone.utc).isoformat(timespec="seconds")
def resolve_run_dir(value:str|Path|None=None)->Path:
    if value:return Path(value).expanduser().resolve()
    return (ROOT/"work"/datetime.now().astimezone().strftime("%Y-%m-%d")).resolve()
def safe_slug(value:str,max_len:int=56)->str:
    slug=re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+","-",value.lower()).strip("-")
    return (slug or "article")[:max_len].rstrip("-")
