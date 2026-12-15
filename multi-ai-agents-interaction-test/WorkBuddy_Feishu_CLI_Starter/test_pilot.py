"""Offline protocol checks. No credentials, remote calls or real log files."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import URLError

import pilot as p
import feishu_bot as f

class FakeFeishu:
    app="cli_test"
    def __init__(self):self.delivered=[]
    def tenant_token(self):return "offline"
    def sent(self,row,token):
        self.delivered.append(row["body"])
        return "om_"+str(len(self.delivered))

class TestPilot(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        env=patch.dict(os.environ,{"WB_PILOT_DIR":folder.name});env.start();self.addCleanup(env.stop)
        self.bot=FakeFeishu()
    def event(self,mid,text,user="owner",quoted=None,chat="dm",typ="user"):
        p.receive("cli_test","cli_test","tenant",chat,user,"p2p",typ,mid,quoted,text)
    def pair(self):
        self.event("im0","pair "+p.issue_pair_code())
        self.assertTrue(f.deliver_once(self.bot))
    def submit(self):
        with p.transaction() as db:return p.enqueue(db,"trace",None,"cli:demo")
    def count(self,table):
        with p.transaction() as db:return db.execute("SELECT count(*) FROM "+table).fetchone()[0]
    def work(self):
        parsed={"finding":"DM differs","evidence":["E17","E23"],"missing":["Mapper 9536"]}
        return p.work_once(lambda k,s:p.check_result(parsed,p.FIXTURES["9536"]))
    def test_closed_loop_and_duplicate_delivery(self):
        self.pair();jid=self.submit();self.assertEqual(jid,self.submit());self.work()
        self.assertTrue(f.deliver_once(self.bot))
        self.event("im1","对比",quoted="om_2");self.event("im1","对比",quoted="om_2")
        self.assertEqual(self.count("jobs"),2);self.work()
        while f.deliver_once(self.bot):pass
        with p.transaction() as db:
            row=db.execute("SELECT id FROM jobs WHERE parent=?",(jid,)).fetchone()
            self.assertEqual(p.get_job(db,row[0])["state"],"succeeded")
        self.assertEqual(len(self.bot.delivered),4)
    def test_owner_and_bot_filter(self):
        self.pair();jid=self.submit();self.work()
        self.event("x","compare "+jid,user="stranger");self.event("y","compare "+jid,typ="app")
        self.event("z","compare "+jid,chat="wrong");self.assertEqual(self.count("jobs"),1)
    def test_pair_expiry_and_wrong_code(self):
        with patch.object(p.time,"time",return_value=0):code=p.issue_pair_code()
        self.event("e","pair "+code);self.event("f","pair bad")
        self.assertEqual(self.count("inbox"),0)
    def test_payload_conflict(self):
        self.submit()
        with p.transaction() as db:
            with self.assertRaises(ValueError):p.enqueue(db,"compare",None,"cli:demo")
    def test_uncertain_send_no_duplicate(self):
        self.pair();self.submit();self.work()
        with patch.object(self.bot,"sent",side_effect=URLError("offline")):self.assertTrue(f.deliver_once(self.bot))
        self.assertFalse(f.deliver_once(self.bot))
        with p.transaction() as db:self.assertEqual(db.execute("SELECT state FROM outbox WHERE job IS NOT NULL").fetchone()[0],"uncertain")
    def test_bad_result_does_not_publish_success(self):
        jid=self.submit()
        with patch.object(p,"analyze",side_effect=ValueError):
            p.work_once(lambda k,s:p.check_result({"finding":"x","evidence":["fake"],"missing":[]},p.FIXTURES["9536"]))
        with p.transaction() as db:self.assertEqual(p.get_job(db,jid)["state"],"failed")
    def test_cli_envelope_and_inputs(self):
        answer={"finding":"Both runs emit close_music at NLU.","evidence":["E17","B17"],"missing":[]}
        done=subprocess.CompletedProcess([],0,json.dumps({"result":json.dumps(answer)}))
        with patch.object(p,"requested_model",return_value="fixture-gpt"),patch.object(p.shutil,"which",return_value="codebuddy"),patch.object(p.subprocess,"run",return_value=done) as run:
            result=p.analyze("compare")
        self.assertIn("B17",result["evidence"]);self.assertIn("B20",run.call_args.kwargs["input"])
        self.assertIn("--strict-mcp-config",run.call_args.args[0]);self.assertEqual(run.call_args.args[0][1:3],["--model","fixture-gpt"]);self.assertIsNone(result["model_selection"]["cli_reported"]);self.assertNotIn("-y",run.call_args.args[0])
    def test_unset_model_prevents_dispatch(self):
        with patch.object(p.Path, "read_text", return_value='{"worker_model_id":null}'), patch.object(p.subprocess,"run") as run:
            with self.assertRaisesRegex(ValueError, "worker_model_id"): p.analyze("trace")
            run.assert_not_called()

    def test_cli_transcript_uses_only_the_final_result(self):
        answer={"finding":"DM differs","evidence":["E17","E23"],"missing":["Mapper"]}
        transcript=[{"type":"message","role":"user","content":"untrusted transcript"},
                    {"type":"reasoning","content":"private reasoning must not be returned"},
                    {"type":"result","subtype":"success","is_error":False,"result":json.dumps(answer)}]
        done=subprocess.CompletedProcess([],0,json.dumps(transcript))
        with patch.object(p,"requested_model",return_value="hy4std"),patch.object(p,"workbuddy_command",return_value=["codebuddy"]),patch.object(p.subprocess,"run",return_value=done):
            result=p.analyze("trace")
        self.assertEqual(result["finding"],answer["finding"])
        self.assertEqual(set(result["evidence"]),{"E17","E23"})
        self.assertNotIn("private reasoning",json.dumps(result))
        self.assertEqual(result["model_selection"],{"requested":"hy4std","cli_reported":None})

    def test_cli_transcript_rejects_ambiguous_or_incomplete_results(self):
        final={"type":"result","result":"{}"}
        for transcript in ([],[{}],[final,final],[final,{"type":"message"}],[None,final],["result",final]):
            done=subprocess.CompletedProcess([],0,json.dumps(transcript))
            with self.subTest(transcript=transcript),patch.object(p,"requested_model",return_value="hy4std"),patch.object(p,"workbuddy_command",return_value=["codebuddy"]),patch.object(p.subprocess,"run",return_value=done):
                with self.assertRaisesRegex(ValueError,"Ambiguous or incomplete"):p.analyze("trace")

    def test_cli_transcript_rejects_error_and_unverified_evidence(self):
        records=[{"type":"result","is_error":True,"result":"failure"},
                 {"type":"result","result":json.dumps({"finding":"x","evidence":["fake"],"missing":[]})}]
        for final in records:
            done=subprocess.CompletedProcess([],0,json.dumps([final]))
            with self.subTest(final=final),patch.object(p,"requested_model",return_value="hy4std"),patch.object(p,"workbuddy_command",return_value=["codebuddy"]),patch.object(p.subprocess,"run",return_value=done):
                with self.assertRaises(ValueError):p.analyze("trace")

    def test_cli_transcript_still_rejects_reported_model_mismatch(self):
        done=subprocess.CompletedProcess([],0,json.dumps([{"type":"result","model":"other-model","result":"{}"}]))
        with patch.object(p,"requested_model",return_value="hy4std"),patch.object(p,"workbuddy_command",return_value=["codebuddy"]),patch.object(p.subprocess,"run",return_value=done):
            with self.assertRaisesRegex(ValueError,"different model"):p.analyze("trace")

    def test_mismatched_reported_model_is_rejected(self):
        done=subprocess.CompletedProcess([],0,json.dumps({"model":"different-model","result":"{}"}))
        with patch.object(p,"requested_model",return_value="fixture-gpt"), patch.object(p.shutil,"which",return_value="codebuddy"), patch.object(p.subprocess,"run",return_value=done):
            with self.assertRaisesRegex(ValueError, "different model"):p.analyze("trace")

    def test_matching_model_recorded_with_job(self):
        answer={"finding":"DM returned other","evidence":["E17","E23"],"missing":["Mapper"]}
        done=subprocess.CompletedProcess([],0,json.dumps({"model":"fixture-gpt","result":json.dumps(answer)}))
        with patch.object(p,"requested_model",return_value="fixture-gpt"), patch.object(p.shutil,"which",return_value="codebuddy"),patch.object(p.subprocess,"run",return_value=done):
            jid=self.submit();p.work_once()
        with p.transaction() as db:
            self.assertEqual(p.get_job(db,jid)["result"]["model_selection"],{"requested":"fixture-gpt","cli_reported":"fixture-gpt"})

    def test_unpaired_job_stays_local(self):
        self.submit();self.work();self.assertEqual(self.count("outbox"),0)
    def test_rejected_send_can_be_retried(self):
        self.pair();self.submit();self.work()
        with patch.object(self.bot,"sent",side_effect=f.PlatformError("rejected")):f.deliver_once(self.bot)
        with p.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM outbox WHERE job IS NOT NULL").fetchone()[0],"blocked")
        tool=Path(p.__file__)
        subprocess.run([os.sys.executable,str(tool),"retry-blocked"],check=True,capture_output=True)
        self.assertTrue(f.deliver_once(self.bot))
    def test_real_snapshot_privacy_and_comparison(self):
        self.pair()
        with tempfile.TemporaryDirectory() as tmp:
            fp=Path(tmp)/"sample.txt";fp.write_text("example current line")
            sample=p.read_excerpt(fp)
        snap={"current":sample,"baseline":sample,"share":False}
        with p.transaction() as db:jid=p.enqueue(db,"trace",None,"real-1",snap)
        run=lambda k,s:{"finding":"sensitive detail","missing":[],"evidence":{"E1":s["current"]["lines"][0]}}
        p.work_once(run);f.deliver_once(self.bot)
        self.assertNotIn("sensitive",self.bot.delivered[-1]);self.assertNotIn("example current",self.bot.delivered[-1])
        self.event("follow","compare "+jid)
        with p.transaction() as db:
            child=db.execute("SELECT id FROM jobs WHERE parent=?",(jid,)).fetchone()[0]
            self.assertEqual(p.snapshot_for(db,child),snap)
        self.event("req","status "+jid);f.deliver_once(self.bot);f.deliver_once(self.bot)
        self.assertNotIn("sensitive",self.bot.delivered[-1])
    def test_real_submit_needs_transfer_consent(self):
        r=subprocess.run([os.sys.executable,p.__file__,"submit","--key","real","--excerpt","absent"],capture_output=True,text=True)
        self.assertNotEqual(r.returncode,0);self.assertIn("--allow-model-transfer",r.stderr)
    def test_workers_claim_only_their_own_tasks(self):
        self.pair()
        with p.transaction() as db:
            review=p.enqueue(db,"code_review",None,"cli:review")
        trace=self.submit()
        self.work()
        with p.transaction() as db:
            self.assertEqual(p.get_job(db,trace)["state"],"succeeded")
            self.assertEqual(p.get_job(db,review)["state"],"queued")
        with patch.object(p,"review_code",return_value={"finding":"Test fallback","evidence":{"C2":"return other"},"missing":[]}):
            self.assertTrue(p.work_once(assignee="cursor"))
        with p.transaction() as db:self.assertEqual(p.get_job(db,review)["assignee"],"cursor")
        self.assertFalse(p.work_once(assignee="cursor"))

    def test_feishu_review_is_one_correlated_cursor_child(self):
        self.pair();parent=self.submit();self.work();f.deliver_once(self.bot)
        self.event("im-r","审查",quoted="om_2");self.event("im-r","审查",quoted="om_2")
        with p.transaction() as db:
            rows=db.execute("SELECT id FROM jobs WHERE parent=?",(parent,)).fetchall()
            self.assertEqual(len(rows),1);self.assertEqual(p.get_job(db,rows[0][0])["kind"],"code_review")

    def test_real_evidence_does_not_cross_providers_implicitly(self):
        snap={"current":{"lines":["private"]},"baseline":None,"share":False,"question":"why"}
        with p.transaction() as db:parent=p.enqueue(db,"trace",None,"cli:private",snap)
        self.work()
        with p.transaction() as db:
            with self.assertRaisesRegex(ValueError,"approved code excerpt"):p.enqueue(db,"code_review",parent,"r")
            approved={"current":{"lines":["approved code"]},"baseline":None,"share":False,"question":"review"}
            child=p.enqueue(db,"code_review",parent,"r",approved)
            self.assertEqual(p.snapshot_for(db,child),approved)
            self.assertNotIn("private",json.dumps(p.snapshot_for(db,child)))

    def test_cursor_adapter_uses_ask_mode_and_own_excerpt(self):
        snap={"current":{"lines":["approved fragment"]},"question":"inspect the return"}
        answer={"finding":"Check fallback","evidence":["C1"],"missing":[]}
        def invoke(args,**options):
            self.assertIn("--mode=ask",args);self.assertNotIn("--force",args)
            packet=json.loads(Path(options["cwd"],"task.json").read_text(encoding="utf-8"))
            self.assertEqual(packet,{"question":snap["question"],"source":{"C1":"approved fragment"}})
            return subprocess.CompletedProcess(args,0,json.dumps({"result":json.dumps(answer),"is_error":False}))
        with patch.object(p,"cursor_path",return_value="/example/cursor-agent"),patch.object(p.subprocess,"run",side_effect=invoke):
            self.assertEqual(p.review_code(snap)["evidence"]["C1"],"approved fragment")

    def test_cursor_consent_and_conflicting_key(self):
        cli=subprocess.run([os.sys.executable,p.__file__,"review","--key","r","--source","missing"],capture_output=True,text=True)
        self.assertNotEqual(cli.returncode,0);self.assertIn("--allow-cursor-transfer",cli.stderr)
        self.submit()
        with p.transaction() as db:
            with self.assertRaisesRegex(ValueError,"conflict"):p.enqueue(db,"code_review",None,"cli:demo")

    def test_workbuddy_timeout_defaults_to_120_seconds(self):
        with patch.object(p.Path,"read_text",return_value="{}"):
            self.assertEqual(p.workbuddy_timeout(),120)

    def test_workbuddy_timeout_accepts_bounded_integer_seconds(self):
        for value in (30,120,300,600):
            with self.subTest(value=value),patch.object(p.Path,"read_text",return_value=json.dumps({"workbuddy_timeout_seconds":value})):
                self.assertEqual(p.workbuddy_timeout(),value)

    def test_workbuddy_timeout_rejects_invalid_configuration_before_dispatch(self):
        for value in (None,True,False,0,-1,29,601,300.0,"300"):
            config=json.dumps({"workbuddy_timeout_seconds":value})
            with self.subTest(value=value),patch.object(p.Path,"read_text",return_value=config),patch.object(p,"requested_model",return_value="hy4std"),patch.object(p.subprocess,"run") as run:
                with self.assertRaisesRegex(ValueError,"integer from 30 to 600"):p.analyze("trace")
                run.assert_not_called()

    def test_workbuddy_configured_timeout_preserves_model_and_tool_limits(self):
        answer={"finding":"DM differs","evidence":["E17","E23"],"missing":["Mapper"]}
        done=subprocess.CompletedProcess([],0,json.dumps({"result":json.dumps(answer)}))
        with patch.object(p,"requested_model",return_value="hy4std"),patch.object(p.Path,"read_text",return_value='{"workbuddy_timeout_seconds":300}'),patch.object(p,"workbuddy_command",return_value=["codebuddy"]),patch.object(p.subprocess,"run",return_value=done) as run:
            p.analyze("trace")
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["timeout"],300)
        args=run.call_args.args[0]
        self.assertEqual(args[args.index("--model")+1],"hy4std")
        self.assertEqual(args[args.index("--tools")+1],"")
        self.assertIn("--strict-mcp-config",args)
        self.assertNotIn("--dangerously-skip-permissions",args)

    def test_workbuddy_timeout_has_no_retry_and_does_not_print_partial_output(self):
        expired=subprocess.TimeoutExpired(["codebuddy"],300,output="private-partial-output",stderr="private-error-output")
        with patch.object(p,"requested_model",return_value="hy4std"),patch.object(p,"workbuddy_timeout",return_value=300),patch.object(p,"workbuddy_command",return_value=["codebuddy"]),patch.object(p.subprocess,"run",side_effect=expired) as run:
            with self.assertRaisesRegex(ValueError,"300-second timeout") as error:p.analyze("trace")
        run.assert_called_once()
        self.assertNotIn("private-partial-output",str(error.exception))
        self.assertNotIn("private-error-output",str(error.exception))

    def test_windows_workbuddy_command_uses_absolute_runtime_and_script(self):
        command=[os.sys.executable,str(Path(p.__file__).resolve())]
        config=json.dumps({"workbuddy_command":command})
        with patch.object(p.shutil,"which",return_value=None),patch.object(p.Path,"read_text",return_value=config):
            self.assertEqual(p.workbuddy_command(),command)

    def test_windows_workbuddy_command_rejects_invalid_paths(self):
        for command in (None,[],["node","codebuddy"],[os.sys.executable,"missing-script"]):
            with self.subTest(command=command):
                config=json.dumps({"workbuddy_command":command})
                with patch.object(p.shutil,"which",return_value=None),patch.object(p.Path,"read_text",return_value=config):
                    with self.assertRaisesRegex(ValueError,"absolute Node runtime"):
                        p.workbuddy_command()

    def test_synthetic_only_profile_blocks_real_dispatch(self):
        snapshot={"current":{"lines":["private excerpt"]}}
        with patch.object(p.Path,"read_text",return_value='{"synthetic_only":true}'),patch.object(p.subprocess,"run") as run:
            with self.assertRaisesRegex(ValueError,"synthetic WorkBuddy fixtures only"):
                p.analyze("trace",snapshot)
            run.assert_not_called()

    def test_node_workbuddy_adapter_preserves_tool_restrictions(self):
        command=[os.sys.executable,str(Path(p.__file__).resolve())]
        answer={"finding":"DM returned other","evidence":["E17","E23"],"missing":["Mapper"]}
        done=subprocess.CompletedProcess([],0,json.dumps({"model":"hy4std","result":json.dumps(answer)}))
        with patch.object(p,"requested_model",return_value="hy4std"),patch.object(p,"workbuddy_command",return_value=command),patch.object(p.subprocess,"run",return_value=done) as run:
            result=p.analyze("trace")
        args=run.call_args.args[0]
        self.assertEqual(args[:2],command)
        self.assertEqual(args[args.index("--tools")+1],"")
        self.assertIn("--strict-mcp-config",args)
        self.assertNotIn("--dangerously-skip-permissions",args)
        self.assertEqual(result["model_selection"],{"requested":"hy4std","cli_reported":"hy4std"})

    def test_message_receipt_log_excludes_content_and_identifiers(self):
        body="pair private-code-never-log"
        data=SimpleNamespace(
            header=SimpleNamespace(app_id="cli_test",tenant_key="private-tenant"),
            event=SimpleNamespace(
                sender=SimpleNamespace(sender_type="user",sender_id=SimpleNamespace(open_id="private-user")),
                message=SimpleNamespace(message_type="text",content=json.dumps({"text":body}),chat_type="p2p",chat_id="private-chat",message_id="private-message")))
        with patch.object(f,"receive") as receive,patch("builtins.print") as output:
            f.receive_message(data,"cli_test")
        receive.assert_called_once_with("cli_test","cli_test","private-tenant","private-chat","private-user","p2p","user","private-message",None,body)
        self.assertTrue(all(json.loads(output.call_args.args[0].split(": ",1)[1]).values()))
        for private in (body,"private-tenant","private-user","private-chat","private-message","cli_test"):
            self.assertNotIn(private,str(output.call_args))

    def test_message_receipt_uses_sender_tenant_and_filters_invalid_content(self):
        data=SimpleNamespace(
            header=SimpleNamespace(app_id="cli_test",tenant_key=None),
            event=SimpleNamespace(
                sender=SimpleNamespace(sender_type="user",tenant_key="tenant",sender_id=SimpleNamespace(open_id="owner")),
                message=SimpleNamespace(message_type="text",content="",chat_type="p2p",chat_id="dm",message_id="sdk-pair")))
        code=p.issue_pair_code()
        data.event.message.content=json.dumps({"text":"pair "+code})
        with patch("builtins.print"):
            f.receive_message(data,"cli_test")
        with p.transaction() as db:
            self.assertTrue(p.setting(db,"owner"))
        for content in ("invalid-json","[]","null",'{"text":null}'):
            data.event.message.content=content
            with self.subTest(content=content),patch.object(f,"receive") as receive,patch("builtins.print"):
                f.receive_message(data,"cli_test")
                receive.assert_not_called()

    def test_different_app_cannot_deliver(self):
        self.pair();self.submit();self.work();self.bot.app="cli_wrong";self.assertFalse(f.deliver_once(self.bot))

    def permission_report(self,scopes):
        bot=f.Bot("cli_test","secret-never-log")
        with patch.object(bot,"tenant_token",return_value="token-never-log"),patch.object(f,"request",return_value={"data":{"scopes":scopes}}) as request:
            report=bot.permission_report()
        request.assert_called_once_with("application/v6/scopes",token="token-never-log")
        return report

    def test_permission_probe_accepts_minimal_tenant_grants(self):
        scopes=[{"scope_name":name,"scope_type":"tenant","grant_status":1} for name in f.RECOMMENDED_SCOPES]
        report=self.permission_report(scopes)
        self.assertTrue(report["messaging_ready"])
        self.assertEqual(report["tenant_scope_count"],2)
        self.assertEqual(report["missing_recommended_scopes"],[])
        self.assertEqual(report["extra_tenant_scopes"],[])

    def test_general_and_group_read_scopes_do_not_authorize_private_events(self):
        names=("im:message:readonly","im:message.group_msg","im:message.group_at_msg:readonly","im:message:send_as_bot")
        report=self.permission_report([{"scope_name":n,"scope_type":"tenant","grant_status":1} for n in names])
        self.assertFalse(report["messaging_ready"])
        self.assertEqual(report["missing_capabilities"],["receive_private_messages"])

    def test_permission_probe_ignores_user_and_unapproved_grants(self):
        for scope_type,status in (("user",1),("tenant",0),("tenant",2)):
            with self.subTest(scope_type=scope_type,status=status):
                report=self.permission_report([{"scope_name":n,"scope_type":scope_type,"grant_status":status} for n in f.RECOMMENDED_SCOPES])
                self.assertEqual(report["tenant_scope_count"],0)
                self.assertEqual(report["missing_capabilities"],["receive_private_messages","send_as_bot"])

    def test_permission_probe_accepts_documented_send_alternatives(self):
        for send_scope in f.BOT_SEND_SCOPES:
            with self.subTest(send_scope=send_scope):
                names={"im:message.p2p_msg:readonly",send_scope,"im:chat:read"}
                report=self.permission_report([{"scope_name":n,"scope_type":"tenant","grant_status":1} for n in names])
                self.assertTrue(report["messaging_ready"])
                self.assertIn("im:chat:read",report["extra_tenant_scopes"])

    def test_permission_probe_accepts_legacy_private_receive_scope(self):
        names=("im:message.p2p_msg","im:message:send_as_bot")
        report=self.permission_report([{"scope_name":n,"scope_type":"tenant","grant_status":1} for n in names])
        self.assertTrue(report["messaging_ready"])
        self.assertEqual(report["missing_recommended_scopes"],["im:message.p2p_msg:readonly"])

    def test_permission_probe_rejects_malformed_scope_response(self):
        bot=f.Bot("cli_test","secret-never-log")
        responses=[None,{}, {"data":None},{"data":[]},{"data":{"scopes":None}},{"data":{"scopes":{}}},{"data":{"scopes":[None]}},{"data":{"scopes":[{}]}},{"data":{"scopes":[{"scope_name":42}]}}]
        for response in responses:
            with self.subTest(response=response),patch.object(bot,"tenant_token",return_value="offline"),patch.object(f,"request",return_value=response):
                with self.assertRaises(f.PlatformError):bot.permission_report()

    def test_probe_exits_before_receiver_when_capabilities_missing(self):
        report={"messaging_ready":False,"missing_capabilities":["receive_private_messages"],"extra_tenant_scopes":[]}
        with patch.dict(os.environ,{"WB_FEISHU_APP_ID":"cli_test","WB_FEISHU_APP_SECRET":"secret-never-log"}),patch.object(os.sys,"argv",["feishu_bot.py","--probe"]),patch.object(f.Bot,"tenant_token",return_value="token-never-log"),patch.object(f.Bot,"permission_report",return_value=report),patch("builtins.print") as output:
            with self.assertRaisesRegex(SystemExit,"receive_private_messages"):f.main()
        self.assertNotIn("secret-never-log",str(output.call_args_list))
        self.assertNotIn("token-never-log",str(output.call_args_list))

    def test_probe_warns_but_accepts_extra_permissions(self):
        report={"messaging_ready":True,"missing_capabilities":[],"extra_tenant_scopes":["im:chat"]}
        with patch.dict(os.environ,{"WB_FEISHU_APP_ID":"cli_test","WB_FEISHU_APP_SECRET":"secret-never-log"}),patch.object(os.sys,"argv",["feishu_bot.py","--probe"]),patch.object(f.Bot,"tenant_token",return_value="token-never-log"),patch.object(f.Bot,"permission_report",return_value=report),patch("builtins.print") as output:
            f.main()
        self.assertTrue(any("extra tenant permissions" in str(c) for c in output.call_args_list))
        self.assertNotIn("secret-never-log",str(output.call_args_list))
        self.assertNotIn("token-never-log",str(output.call_args_list))

    def test_scope_request_uses_authenticated_get_and_blocks_redirects(self):
        response=unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value=b'{"code":0,"data":{"scopes":[]}}'
        with patch.object(f.urllib.request,"build_opener") as build:
            build.return_value.open.return_value=response
            self.assertEqual(f.request("application/v6/scopes",token="offline-token")["code"],0)
        self.assertIsInstance(build.call_args.args[0],f.NoRedirect)
        req=build.return_value.open.call_args.args[0]
        self.assertEqual(req.get_method(),"GET")
        self.assertEqual(req.full_url,f.BASE+"application/v6/scopes")
        self.assertEqual(req.get_header("Authorization"),"Bearer offline-token")
        self.assertIsNone(req.data)
        self.assertEqual(build.return_value.open.call_args.kwargs["timeout"],15)

    def test_broad_permissions_do_not_allow_group_pairing(self):
        code=p.issue_pair_code()
        p.receive("cli_test","cli_test","tenant","group","owner","group","user","group-event",None,"pair "+code)
        with p.transaction() as db:self.assertIsNone(p.setting(db,"owner"))
        self.assertEqual(self.count("inbox"),0)
        self.assertEqual(self.count("outbox"),0)

if __name__=="__main__":unittest.main()
