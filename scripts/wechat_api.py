from __future__ import annotations
import argparse,hashlib,json,os,subprocess,sys,time,urllib.error,urllib.parse,urllib.request,uuid
from datetime import datetime,timezone
from pathlib import Path
from typing import Any
try:from .common import ROOT,read_json,write_json
except ImportError:from common import ROOT,read_json,write_json
API_ROOT="https://api.weixin.qq.com"
class WeChatError(RuntimeError):
    def __init__(self,message:str,errcode:int|None=None,ambiguous:bool=False):
        super().__init__(message);self.errcode=errcode;self.ambiguous=ambiguous
def _safe_error(data:dict[str,Any])->str:return f"WeChat API error {data.get('errcode')}: {data.get('errmsg','unknown error')}"
class WeChatClient:
    def __init__(self,app_id:str,app_secret:str,account_key:str,timeout:int=30):
        if not app_id or not app_secret:raise WeChatError("Missing AppID/AppSecret environment variables")
        self.app_id=app_id;self.app_secret=app_secret;self.account_key=account_key;self.timeout=timeout
        self.cache_path=ROOT/"data"/"token-cache"/(account_key+".json")
    def _http(self,method:str,path:str,*,query:dict|None=None,body:bytes|None=None,headers:dict|None=None,retry_safe:bool=False)->dict[str,Any]:
        params=dict(query or {});url=API_ROOT+path
        if params:url+="?"+urllib.parse.urlencode(params)
        req=urllib.request.Request(url,data=body,headers=headers or {},method=method);attempts=2 if retry_safe else 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req,timeout=self.timeout) as response:raw=response.read(4*1024*1024+1)
                if len(raw)>4*1024*1024:raise WeChatError("API response exceeds 4 MiB safety limit")
                data=json.loads(raw.decode("utf-8-sig")) if raw else {}
                if not isinstance(data,dict):raise WeChatError("Unexpected non-object API response")
                code=data.get("errcode",0)
                if code not in (0,None):raise WeChatError(_safe_error(data),int(code))
                return data
            except urllib.error.HTTPError as exc:
                detail=exc.read(1000).decode("utf-8","replace")
                raise WeChatError(f"HTTP {exc.code} from WeChat API: {detail[:300]}") from exc
            except (urllib.error.URLError,TimeoutError,OSError) as exc:
                if attempt+1<attempts:time.sleep(1.0)
                else:raise WeChatError(f"Network error; request outcome may be unknown: {exc}",ambiguous=not retry_safe) from exc
        raise WeChatError("Request failed")
    def token(self,force:bool=False)->str:
        self.cache_path.parent.mkdir(parents=True,exist_ok=True)
        if not force and self.cache_path.exists():
            try:
                cached=read_json(self.cache_path)
                if cached.get("account_key")==self.account_key and float(cached.get("expires_at",0))>time.time()+180:return str(cached["access_token"])
            except Exception:pass
        payload=json.dumps({"grant_type":"client_credential","appid":self.app_id,"secret":self.app_secret,"force_refresh":bool(force)}).encode()
        data=self._http("POST","/cgi-bin/stable_token",body=payload,headers={"Content-Type":"application/json"},retry_safe=True)
        token=data.get("access_token");expires=int(data.get("expires_in",7200))
        if not token:raise WeChatError("stable_token response has no access_token")
        write_json(self.cache_path,{"account_key":self.account_key,"access_token":token,"expires_at":time.time()+expires,"cached_at":time.time()})
        try:os.chmod(self.cache_path,0o600)
        except OSError:pass
        return str(token)
    def call_json(self,path:str,body:dict[str,Any]|None=None,method:str="POST")->dict[str,Any]:
        raw=json.dumps(body or {},ensure_ascii=False).encode("utf-8")
        return self._http(method,path,query={"access_token":self.token()},body=raw,headers={"Content-Type":"application/json; charset=utf-8"})
    def upload(self,path:str,file_path:Path,params:dict[str,str]|None=None)->dict[str,Any]:
        boundary="----WeChatControl"+uuid.uuid4().hex;content=file_path.read_bytes();filename=file_path.name.replace('"','_')
        body=(f"--{boundary}\r\nContent-Disposition: form-data; name=\"media\"; filename=\"{filename}\"\r\nContent-Type: {mimetype(file_path)}\r\n\r\n".encode()+content+f"\r\n--{boundary}--\r\n".encode())
        return self._http("POST",path,query={"access_token":self.token(),**(params or {})},body=body,headers={"Content-Type":f"multipart/form-data; boundary={boundary}"})
def mimetype(path:Path)->str:return {".jpg":"image/jpeg",".jpeg":"image/jpeg",".png":"image/png",".gif":"image/gif",".bmp":"image/bmp"}.get(path.suffix.lower(),"application/octet-stream")
def load_account(key:str,config_path:Path|None=None)->dict[str,Any]:
    cfg=read_json(config_path or ROOT/"config/accounts.json");account=cfg.get("accounts",{}).get(key)
    if not account:raise WeChatError(f"Account key not found: {key}")
    app_id=os.getenv(account.get("app_id_env","WECHAT_DEFAULT_APP_ID"),"")
    secret=os.getenv(account.get("app_secret_env","WECHAT_DEFAULT_APP_SECRET"),"")
    return {**account,"key":key,"app_id":app_id,"app_secret":secret}
def record_path(account:str,media_id:str)->Path:
    safe=hashlib.sha256((account+":"+media_id).encode()).hexdigest()[:24]
    return ROOT/"data"/"publication-ledger"/(safe+".json")
def draft_attempt_path(account:str,draft_key:str)->Path:
    safe=hashlib.sha256((account+":"+draft_key).encode()).hexdigest()[:24]
    return ROOT/"data"/"publication-ledger"/("draft-"+safe+".json")
def ensure_draft_not_attempted(path:Path)->None:
    if not path.exists():return
    previous=read_json(path);status=previous.get("status")
    if status in {"submitting","draft_created","outcome_unknown"}:
        raise WeChatError(f"Draft creation already attempted ({status}); inspect the draft box and ledger before retry: {path}")
def ensure_not_submitted(account:str,media_id:str)->None:
    path=record_path(account,media_id)
    if path.exists():
        old=read_json(path)
        if old.get("status") in {"submit_accepted","published","mass_send_accepted","mass_send_complete","outcome_unknown"}:
            raise WeChatError(f"This media_id already has a submission record ({old.get('status')}); inspect the ledger before retry: {path}")
def ensure_explicit(action:str,account:dict[str,Any],expected_account:str|None,confirmed:bool,scheduled:bool)->None:
    if expected_account!=account["key"]:raise WeChatError(f"--expected-account must exactly equal {account['key']!r}")
    if not confirmed:raise WeChatError(f"{action} requires its explicit confirmation flag")
    if scheduled:raise WeChatError("Scheduled publication and mass-send are blocked in Phase 1; one-run approval artifacts and scheduler integration are not implemented yet")
    if action=="publish":
        if not account.get("allow_api_publish",False):raise WeChatError("Account config does not allow API publication")
        if account.get("publish_mode")!="publish":raise WeChatError("Account publish_mode is not 'publish'")
        if scheduled and not account.get("allow_scheduled_publish",False):raise WeChatError("Scheduled publication is disabled for this account")
    if action=="mass-send":
        if not account.get("allow_api_mass_send",False):raise WeChatError("Account config does not allow API mass-send")
        if account.get("publish_mode")!="mass_send":raise WeChatError("Account publish_mode is not 'mass_send'")
        if scheduled and not account.get("allow_scheduled_mass_send",False):raise WeChatError("Scheduled mass-send is disabled for this account")
def command_doctor(args)->int:
    account=load_account(args.account,Path(args.accounts_config) if args.accounts_config else None)
    if not account["app_id"] or not account["app_secret"]:raise WeChatError("Credentials missing; verify environment variables named in accounts.json")
    client=WeChatClient(account["app_id"],account["app_secret"],account["key"]);client.token(force=args.refresh_token)
    result={"account":account["key"],"credentials":"present","stable_token":"ok","platform_capabilities":"not inferred from token; verify in Official Account backend",
      "configured_mode":account.get("publish_mode"),"allow_api_draft":account.get("allow_api_draft",True),"allow_api_publish":account.get("allow_api_publish",False),
      "allow_api_mass_send":account.get("allow_api_mass_send",False),"scheduled_mass_send":account.get("allow_scheduled_mass_send",False)}
    print(json.dumps(result,ensure_ascii=False,indent=2));return 0
def command_draft(args)->int:
    account=load_account(args.account,Path(args.accounts_config) if args.accounts_config else None)
    if not account.get("allow_api_draft",True):raise WeChatError("Draft creation disabled in account configuration")
    client=WeChatClient(account["app_id"],account["app_secret"],account["key"]);html_file=Path(args.article).resolve()
    html_text=html_file.read_text(encoding="utf-8");metadata_path=Path(args.metadata).resolve() if args.metadata else html_file.with_name("metadata.json")
    meta=read_json(metadata_path,default={})
    validator=subprocess.run([sys.executable,str(ROOT/"scripts"/"preflight.py"),str(html_file),"--metadata",str(metadata_path),"--account",args.account],capture_output=True,text=True)
    if validator.returncode!=0:raise WeChatError("Preflight blocked draft creation: "+validator.stdout[-1200:])
    title=(args.title or meta.get("title") or "").strip();author=args.author or meta.get("author",account.get("author",""));digest=args.digest or meta.get("digest","")
    if not title:raise WeChatError("Article title missing")
    if len(title)>64 or len(author)>16 or len(digest)>120:raise WeChatError("Article metadata length check failed (title 64, author 16, digest 120)")
    draft_key=hashlib.sha256((title+"\\n"+hashlib.sha256(html_file.read_bytes()).hexdigest()).encode("utf-8")).hexdigest()
    attempt_file=draft_attempt_path(account["key"],draft_key);ensure_draft_not_attempted(attempt_file)
    cover=meta.get("cover_image","")
    if not cover:raise WeChatError("metadata.json must set cover_image to a local image before creating a draft")
    cover_path=(html_file.parent/cover).resolve()
    if not cover_path.is_file() or cover_path.stat().st_size>10*1024*1024:raise WeChatError("Cover image missing or larger than 10 MiB")
    metadata_sha256=hashlib.sha256(metadata_path.read_bytes()).hexdigest()
    cover_image_sha256=hashlib.sha256(cover_path.read_bytes()).hexdigest()
    import re
    body_image_assets=[]
    for match in list(re.finditer(r'<img\b([^>]*)>',html_text,re.I)):
        tag=match.group(0);local=re.search(r'data-local-path=["\']([^"\']+)',tag)
        if not local:continue
        image=(html_file.parent/local.group(1)).resolve()
        if not image.is_file():raise WeChatError(f"Body image missing: {image}")
        if image.suffix.lower() not in {".jpg",".jpeg",".png"} or image.stat().st_size>=1024*1024:raise WeChatError(f"Body image must be jpg/png and <1 MiB: {image}")
        body_image_assets.append({"path":str(image),"sha256":hashlib.sha256(image.read_bytes()).hexdigest()})
        uploaded=client.upload("/cgi-bin/media/uploadimg",image)
        if not uploaded.get("url"):raise WeChatError("Body image upload response has no CDN URL")
        replacement=re.sub(r'\bsrc=["\'][^"\']*["\']',f'src="{uploaded["url"]}"',tag,count=1)
        replacement=re.sub(r'\s+data-local-path=["\'][^"\']+["\']',"",replacement,count=1);html_text=html_text.replace(tag,replacement,1)
    cover_result=client.upload("/cgi-bin/material/add_material",cover_path,{"type":"image"});thumb=cover_result.get("media_id")
    if not thumb:raise WeChatError("Cover upload response has no media_id")
    article={"title":title,"author":author,"digest":digest,"content":html_text,"thumb_media_id":thumb,
      "need_open_comment":int(bool(meta.get("need_open_comment",False))),"only_fans_can_comment":int(bool(meta.get("only_fans_can_comment",False)))}
    if meta.get("source_url"):article["content_source_url"]=meta["source_url"]
    article_sha256=hashlib.sha256(html_file.read_bytes()).hexdigest()
    attempt={"account":account["key"],"draft_key":draft_key,"title":title,"status":"submitting",
      "article_html":str(html_file),"article_sha256":article_sha256,"body_images":body_image_assets,
      "metadata_path":str(metadata_path),"metadata_sha256":metadata_sha256,
      "cover_image_path":str(cover_path),"cover_image_sha256":cover_image_sha256,
      "started_at":datetime.now(timezone.utc).isoformat()}
    write_json(attempt_file,attempt)
    try:
        result=client.call_json("/cgi-bin/draft/add",{"articles":[article]})
    except WeChatError as exc:
        attempt["status"]="outcome_unknown" if exc.ambiguous else "rejected"
        attempt["error"]=str(exc)[:500];attempt["updated_at"]=datetime.now(timezone.utc).isoformat()
        write_json(attempt_file,attempt);raise
    media_id=result.get("media_id")
    if not media_id:
        attempt["status"]="outcome_unknown";attempt["error"]="draft/add response did not contain media_id"
        write_json(attempt_file,attempt);raise WeChatError("draft/add returned no media_id; inspect draft box before retry")
    ledger={"account":account["key"],"app_id_sha256":hashlib.sha256(account["app_id"].encode("utf-8")).hexdigest(),
      "media_id":media_id,"title":title,"status":"draft_created","created_at":datetime.now(timezone.utc).isoformat(),
      "article_html":str(html_file),"article_sha256":article_sha256,"body_images":body_image_assets,
      "metadata_path":str(metadata_path),"metadata_sha256":metadata_sha256,
      "cover_image_path":str(cover_path),"cover_image_sha256":cover_image_sha256,
      "cover_media_id":thumb,"mode":account.get("publish_mode"),"publish_id":None,"msg_id":None}
    attempt.update({"status":"draft_created","media_id":media_id,"completed_at":datetime.now(timezone.utc).isoformat()})
    write_json(attempt_file,attempt)
    write_json(record_path(account["key"],media_id),ledger);write_json(html_file.parent/"publication.json",ledger)
    print(json.dumps({"status":"draft_created","account":account["key"],"title":title,"media_id":media_id,"mode":account.get("publish_mode")},ensure_ascii=False,indent=2));return 0
def command_publish(args)->int:
    account=load_account(args.account,Path(args.accounts_config) if args.accounts_config else None);ensure_explicit("publish",account,args.expected_account,args.confirm_publish,args.scheduled);ensure_not_submitted(account["key"],args.media_id)
    client=WeChatClient(account["app_id"],account["app_secret"],account["key"])
    try:result=client.call_json("/cgi-bin/freepublish/submit",{"media_id":args.media_id})
    except WeChatError as exc:
        if exc.ambiguous:write_json(record_path(account["key"],args.media_id),{"account":account["key"],"media_id":args.media_id,"status":"outcome_unknown","action":"publish","updated_at":datetime.now(timezone.utc).isoformat()})
        raise
    ledger={"account":account["key"],"media_id":args.media_id,"publish_id":result.get("publish_id"),"status":"submit_accepted","action":"publish","submitted_at":datetime.now(timezone.utc).isoformat()}
    write_json(record_path(account["key"],args.media_id),ledger);print(json.dumps(ledger,ensure_ascii=False,indent=2));return 0
def command_mass_send(args)->int:
    account=load_account(args.account,Path(args.accounts_config) if args.accounts_config else None);ensure_explicit("mass-send",account,args.expected_account,args.confirm_mass_send,args.scheduled)
    if args.target!="all":raise WeChatError("Phase 1 only supports an explicit all-followers target; tag targeting is reserved for later")
    ensure_not_submitted(account["key"],args.media_id);client=WeChatClient(account["app_id"],account["app_secret"],account["key"])
    payload={"filter":{"is_to_all":True},"mpnews":{"media_id":args.media_id},"msgtype":"mpnews","send_ignore_reprint":0}
    try:result=client.call_json("/cgi-bin/message/mass/sendall",payload)
    except WeChatError as exc:
        if exc.ambiguous:write_json(record_path(account["key"],args.media_id),{"account":account["key"],"media_id":args.media_id,"status":"outcome_unknown","action":"mass_send","updated_at":datetime.now(timezone.utc).isoformat()})
        raise
    ledger={"account":account["key"],"media_id":args.media_id,"msg_id":result.get("msg_id"),"msg_data_id":result.get("msg_data_id"),
      "status":"mass_send_accepted","action":"mass_send_all","submitted_at":datetime.now(timezone.utc).isoformat(),"target":"all"}
    write_json(record_path(account["key"],args.media_id),ledger);print(json.dumps(ledger,ensure_ascii=False,indent=2));return 0


def ensure_api_draft_allowed(account: dict[str, Any]) -> None:
    if not account.get("allow_api_draft", False):
        raise WeChatError("Draft creation disabled in account configuration (allow_api_draft is false)")

def upload_image_as_permanent_material(client: WeChatClient, image_path: Path) -> dict[str, Any]:
    if not image_path.is_file():
        raise WeChatError(f"Image missing: {image_path}")
    result = client.upload("/cgi-bin/material/add_material", image_path, {"type": "image"})
    media_id = result.get("media_id")
    url = result.get("url") or result.get("cdn_url")
    if not media_id:
        raise WeChatError(f"Permanent material upload returned no media_id for {image_path.name}")
    return {"media_id": str(media_id), "url": str(url or ""), "name": image_path.name}

def upload_body_image(client: WeChatClient, image_path: Path) -> str:
    if not image_path.is_file():
        raise WeChatError(f"Body image missing: {image_path}")
    result = client.upload("/cgi-bin/media/uploadimg", image_path)
    url = result.get("url")
    if not url:
        raise WeChatError(f"uploadimg returned no URL for {image_path.name}")
    return str(url)

def create_multi_article_draft_api(
    account_key: str,
    prepared_articles: list[dict[str, Any]],
    *,
    accounts_config: Path | None = None,
) -> dict[str, Any]:
    account = load_account(account_key, accounts_config)
    ensure_api_draft_allowed(account)
    client = WeChatClient(account["app_id"], account["app_secret"], account["key"])
    articles_payload = []
    for idx, art in enumerate(prepared_articles):
        title = str(art.get("title") or "").strip()
        if not title:
            raise WeChatError(f"Article {idx+1} title missing")
        author = str(art.get("author") or account.get("author") or "")[:16]
        digest = str(art.get("digest") or "")[:120]
        content = str(art.get("content") or art.get("html_body") or "")
        thumb_media_id = str(art.get("thumb_media_id") or art.get("file_id") or "").strip()
        if not thumb_media_id:
            raise WeChatError(f"Article {idx+1} is missing thumb_media_id")
        if not content:
            raise WeChatError(f"Article {idx+1} content is empty")
        payload = {
            "title": title[:64],
            "author": author,
            "digest": digest,
            "content": content,
            "thumb_media_id": thumb_media_id,
            "need_open_comment": int(bool(art.get("need_open_comment", False))),
            "only_fans_can_comment": int(bool(art.get("only_fans_can_comment", False))),
        }
        if art.get("source_url"):
            payload["content_source_url"] = str(art["source_url"])
        articles_payload.append(payload)
    result = client.call_json("/cgi-bin/draft/add", {"articles": articles_payload})
    media_id = result.get("media_id")
    if not media_id:
        raise WeChatError("draft/add returned no media_id; inspect draft box before retry", ambiguous=True)
    return {"media_id": str(media_id), "raw_response": result, "account": account_key, "articles_count": len(articles_payload)}

def get_draft_api(account_key: str, media_id: str, *, accounts_config: Path | None = None) -> dict[str, Any]:
    account = load_account(account_key, accounts_config)
    client = WeChatClient(account["app_id"], account["app_secret"], account["key"])
    return client.call_json("/cgi-bin/draft/get", {"media_id": str(media_id)})

def command_status(args)->int:
    account=load_account(args.account,Path(args.accounts_config) if args.accounts_config else None);client=WeChatClient(account["app_id"],account["app_secret"],account["key"])
    if args.kind=="publish":
        result=client.call_json("/cgi-bin/freepublish/get",{"publish_id":args.task_id});code=result.get("publish_status",result.get("publish_state"))
        status="published" if code==0 else "publishing" if code==1 else "failed" if code in (2,3,4,5,6) else "unknown";field="publish_id"
    else:
        result=client.call_json("/cgi-bin/message/mass/get",{"msg_id":args.task_id});raw=str(result.get("msg_status",result.get("msg_status_desc","unknown"))).upper()
        status="mass_send_complete" if raw in {"SEND_SUCCESS","SUCCESS","0"} else "mass_send_failed" if "FAIL" in raw else "mass_sending";field="msg_id"
    ledger_dir=ROOT/"data"/"publication-ledger"
    for f in ledger_dir.glob("*.json") if ledger_dir.exists() else []:
        ledger=read_json(f)
        if ledger.get(field)==args.task_id:
            ledger["status"]=status;ledger["last_status_check"]=datetime.now(timezone.utc).isoformat();ledger["last_status_response"]=result;write_json(f,ledger)
    print(json.dumps({"derived_status":status,"response":result},ensure_ascii=False,indent=2));return 0
def main()->int:
    p=argparse.ArgumentParser(description="Safe WeChat Official Account API adapter");p.add_argument("--accounts-config",help="Local accounts JSON path");sub=p.add_subparsers(dest="cmd",required=True)
    d=sub.add_parser("doctor");d.add_argument("--account",required=True);d.add_argument("--refresh-token",action="store_true");d.set_defaults(func=command_doctor)
    dr=sub.add_parser("draft");dr.add_argument("--account",required=True);dr.add_argument("--article",required=True);dr.add_argument("--metadata");dr.add_argument("--title");dr.add_argument("--author");dr.add_argument("--digest");dr.set_defaults(func=command_draft)
    pu=sub.add_parser("publish");pu.add_argument("--account",required=True);pu.add_argument("--media-id",required=True);pu.add_argument("--expected-account",required=True);pu.add_argument("--confirm-publish",action="store_true");pu.add_argument("--scheduled",action="store_true");pu.set_defaults(func=command_publish)
    ms=sub.add_parser("mass-send");ms.add_argument("--account",required=True);ms.add_argument("--media-id",required=True);ms.add_argument("--expected-account",required=True);ms.add_argument("--confirm-mass-send",action="store_true");ms.add_argument("--target",choices=["all"],default="all");ms.add_argument("--scheduled",action="store_true");ms.set_defaults(func=command_mass_send)
    st=sub.add_parser("status");st.add_argument("--account",required=True);st.add_argument("--kind",choices=["publish","mass-send"],required=True);st.add_argument("--task-id",required=True);st.set_defaults(func=command_status)
    a=p.parse_args()
    try:return a.func(a)
    except WeChatError as exc:print(json.dumps({"error":str(exc),"errcode":exc.errcode,"outcome_ambiguous":exc.ambiguous},ensure_ascii=False),file=sys.stderr);return 2
    except (FileNotFoundError,PermissionError,json.JSONDecodeError,OSError) as exc:print(f"Local error: {exc}",file=sys.stderr);return 2
if __name__=="__main__":raise SystemExit(main())
