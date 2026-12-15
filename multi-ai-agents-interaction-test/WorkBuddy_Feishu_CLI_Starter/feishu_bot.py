"""Private Feishu tenant app. Run under the paired account, separately from the worker."""
import argparse
import getpass
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

from pilot import receive, setting, transaction

BASE="https://open.feishu.cn/open-apis/"
RECOMMENDED_SCOPES={"im:message.p2p_msg:readonly","im:message:send_as_bot"}
DM_RECEIVE_SCOPES={"im:message.p2p_msg:readonly","im:message.p2p_msg"}
BOT_SEND_SCOPES={"im:message:send_as_bot","im:message","im:message:send"}
class PlatformError(Exception):
    pass
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def request(route, payload=None, token=None):
    headers={"Content-Type":"application/json; charset=utf-8"}
    if token:
        headers["Authorization"]="Bearer "+token
    body=json.dumps(payload,ensure_ascii=False).encode() if payload is not None else None
    req=urllib.request.Request(BASE+route,body,headers,method="POST" if payload is not None else "GET")
    with urllib.request.build_opener(NoRedirect()).open(req,timeout=15) as response:
        data=json.load(response)
    if data.get("code")!=0:
        raise PlatformError("Feishu API code "+str(data.get("code","missing")))
    return data

def post(route, payload, token=None):
    return request(route,payload,token)

class Bot:
    def __init__(self,app,secret):
        self.app,self.secret=app,secret
        self.token,self.until=None,0
    def tenant_token(self):
        if time.monotonic()>=self.until:
            d=post("auth/v3/tenant_access_token/internal",{"app_id":self.app,"app_secret":self.secret})
            self.token=d["tenant_access_token"]
            self.until=time.monotonic()+max(1,int(d["expire"])-120)
        return self.token
    def sent(self,row,token):
        data=post("im/v1/messages?receive_id_type=chat_id",{
            "receive_id":row["chat"],"msg_type":"text",
            "content":json.dumps({"text":row["body"]},ensure_ascii=False),
            "uuid":str(uuid.uuid5(uuid.NAMESPACE_URL,self.app+"/"+row["k"]))},token)
        return data["data"]["message_id"]

    def permission_report(self):
        data=request("application/v6/scopes",token=self.tenant_token())
        body=data.get("data") if isinstance(data,dict) else None
        scopes=body.get("scopes") if isinstance(body,dict) else None
        if not isinstance(scopes,list) or any(not isinstance(s,dict) or not isinstance(s.get("scope_name"),str) for s in scopes):
            raise PlatformError("Invalid Feishu tenant-scope response")
        granted={s["scope_name"] for s in scopes if s.get("scope_type")=="tenant" and s.get("grant_status")==1}
        missing=[]
        if not granted & DM_RECEIVE_SCOPES:missing.append("receive_private_messages")
        if not granted & BOT_SEND_SCOPES:missing.append("send_as_bot")
        return {"tenant_scope_count":len(granted),"messaging_ready":not missing,
                "missing_capabilities":missing,"missing_recommended_scopes":sorted(RECOMMENDED_SCOPES-granted),
                "extra_tenant_scopes":sorted(granted-RECOMMENDED_SCOPES)}

def deliver_once(bot):
    with transaction() as db:
        owner=setting(db,"owner")
        if not owner or owner["app"]!=bot.app:return False
        row=db.execute("SELECT * FROM outbox WHERE state='pending' AND chat=? ORDER BY rowid LIMIT 1",(owner["chat"],)).fetchone()
        if not row:return False
    token=bot.tenant_token()
    with transaction() as db:
        if db.execute("UPDATE outbox SET state='sending' WHERE k=? AND state='pending'",(row["k"],)).rowcount!=1:return False
    mid,detail=None,None
    try:
        mid=bot.sent(row,token)
        if not isinstance(mid,str) or not mid:raise ValueError("missing receipt")
        state="sent"
    except PlatformError as exc:
        state,detail="blocked",str(exc)
    except urllib.error.HTTPError as exc:
        state="blocked" if 400<=exc.code<500 else "uncertain"
        detail="HTTP "+str(exc.code)
    except (OSError,KeyError,ValueError):
        state,detail="uncertain","No conclusive send receipt"
    with transaction() as db:
        db.execute("UPDATE outbox SET state=?,detail=?,mid=? WHERE k=?",(state,detail,mid,row["k"]))
    return True

def delivery_loop(bot):
    while True:
        try:
            did_work=deliver_once(bot)
        except Exception as exc:
            print("Delivery paused:",type(exc).__name__,file=sys.stderr,flush=True)
            time.sleep(15)
            continue
        time.sleep(0.3 if did_work else 1.0)

def receive_message(data,app):
    event=data.event
    message=event.message
    sender=event.sender
    header=data.header
    tenant=getattr(header,"tenant_key",None) or getattr(sender,"tenant_key",None)
    print("Feishu message event: "+json.dumps({
        "app_matches":header.app_id==app,"is_private":message.chat_type=="p2p",
        "is_user":sender.sender_type=="user","is_text":message.message_type=="text",
        "has_tenant":bool(tenant),"has_sender":bool(sender.sender_id.open_id),
        "has_chat":bool(message.chat_id),"has_message_id":bool(message.message_id)}),flush=True)
    if message.message_type!="text":return
    try:body=json.loads(message.content).get("text")
    except (TypeError,ValueError,AttributeError):return
    if not isinstance(body,str) or len(body)>1024:return
    receive(header.app_id,app,tenant,message.chat_id,sender.sender_id.open_id,
            message.chat_type,sender.sender_type,message.message_id,getattr(message,"parent_id",None),body)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe",action="store_true",help="Verify credentials and effective tenant messaging permissions")
    args=parser.parse_args()
    app=os.environ.get("WB_FEISHU_APP_ID") or input("Feishu App ID: ").strip()
    secret=os.environ.pop("WB_FEISHU_APP_SECRET",None)
    if not secret:
        if not sys.stdin.isatty():raise SystemExit("Use a private interactive terminal or the Windows launcher.")
        secret=getpass.getpass("Feishu App Secret (hidden): ")
    if not app.startswith("cli_") or not secret:raise SystemExit("Missing or invalid Feishu configuration")
    bot=Bot(app,secret)
    try:bot.tenant_token()
    except Exception as exc:raise SystemExit("Credential check failed: "+type(exc).__name__) from None
    try:report=bot.permission_report()
    except Exception as exc:raise SystemExit("Permission check failed: "+type(exc).__name__+". Check application/tenant permissions and publication.") from None
    print("Feishu permission check: "+json.dumps(report,sort_keys=True),flush=True)
    if not report["messaging_ready"]:
        raise SystemExit("Missing Feishu messaging capabilities: "+", ".join(report["missing_capabilities"])+". Enable im:message.p2p_msg:readonly and im:message:send_as_bot as application/tenant permissions, publish and approve the version, then rerun Probe.")
    if report["extra_tenant_scopes"]:
        print("Warning: extra tenant permissions are granted, not required by this private-DM pilot. Review each capability before retaining broad access.",file=sys.stderr,flush=True)
    if args.probe:
        print("Credentials and messaging permissions verified; event subscription, pairing and delivery still need a live DM test.")
        return
    import lark_oapi as lark
    handler=lark.EventDispatcherHandler.builder("","").register_p2_im_message_receive_v1(lambda data:receive_message(data,app)).build()
    ws=lark.ws.Client(app,secret,event_handler=handler,log_level=lark.LogLevel.ERROR)
    with transaction() as db:
        owner=setting(db,"owner")
        if owner and owner["app"]!=app:raise SystemExit("This pilot is paired with another app. Select its original configuration.")
    threading.Thread(target=delivery_loop,args=(bot,),daemon=True).start()
    print("Starting the Feishu event connection. Verify it with the pairing DM.",flush=True)
    ws.start()

if __name__=="__main__":main()
