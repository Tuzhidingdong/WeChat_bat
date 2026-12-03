import tempfile,unittest
from pathlib import Path
from scripts.wechat_api import ensure_explicit,ensure_draft_not_attempted,WeChatError
class SafetyTests(unittest.TestCase):
    def test_publish_requires_expected_account_and_flags(self):
        account={"key":"lab","publish_mode":"publish","allow_api_publish":True,"allow_scheduled_publish":False}
        with self.assertRaises(WeChatError):ensure_explicit("publish",account,"other",True,False)
        with self.assertRaises(WeChatError):ensure_explicit("publish",account,"lab",False,False)
        with self.assertRaises(WeChatError):ensure_explicit("publish",account,"lab",True,True)
    def test_mass_send_requires_mode_and_permission(self):
        account={"key":"daily","publish_mode":"mass_send","allow_api_mass_send":False}
        with self.assertRaises(WeChatError):ensure_explicit("mass-send",account,"daily",True,False)
        account["allow_api_mass_send"]=True;ensure_explicit("mass-send",account,"daily",True,False)
    def test_scheduled_publish_stays_blocked_even_when_account_flag_is_enabled(self):
        account={"key":"lab","publish_mode":"publish","allow_api_publish":True,"allow_scheduled_publish":True}
        with self.assertRaises(WeChatError):ensure_explicit("publish",account,"lab",True,True)
    def test_ambiguous_draft_attempt_blocks_repeat(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger=Path(temp)/"attempt.json"
            ledger.write_text('{"status":"outcome_unknown"}',encoding="utf-8")
            with self.assertRaises(WeChatError):ensure_draft_not_attempted(ledger)
if __name__=="__main__":unittest.main()
